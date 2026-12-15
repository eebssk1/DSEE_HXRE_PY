"""Desktop queue. The Tk thread owns all widgets and mutable display state."""

from __future__ import annotations

import os
import tkinter as tk
import traceback
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, SimpleQueue
from tkinter import filedialog, font, ttk

from . import win_drop
from .backend import (
    AUDIO_EXTENSIONS,
    FACTORS,
    Advanced,
    Analysis,
    Backend,
    BatchProgress,
    BatchReport,
    MediaTools,
    ProcessReport,
    Progress,
    Track,
    TrackProgress,
    export_extension,
    is_batch_source,
    process_batch,
)
from .desktop import Preferences, apply_style, combo, popup
from .settings import DebugLog, Settings, config_dir, initial_dir

LEVELS = (0, *range(16, 7, -1))  # Auto, Off, 15 ... 8


@dataclass
class Row:
    path: Path
    index: int
    up: int | None = None
    level: int = 0
    pending: Future | None = None
    plan: Analysis | None = None
    error: str = ""
    progress: TrackProgress | None = None
    result: ProcessReport | None = None

    def track(self) -> Track:
        return Track(self.path, self.up, self.level)

    def factors(self, advanced: bool) -> tuple[int, ...]:
        if advanced:
            return FACTORS
        a = self.plan
        if not a:
            return ()
        if a.info.facts.rate > 48000:
            return (1,)
        same = (1,) if a.same_rate_repair or a.up_factor == 1 else ()
        return (*same, *(a.allowed_ups or (2, 4)))


def analyze(backend: Backend, track: Track, options: Advanced | None, policy: bool) -> tuple[Track, Analysis]:
    plan = backend.analyze(track, options)
    # On queue membership / settings changes the original toolbar reapplies
    # the highest available upsampling factor to eligible active tracks.
    if policy and plan.active and plan.allowed_ups and (options or plan.info.facts.rate <= 48000):
        highest = max(plan.allowed_ups)
        if highest != plan.up_factor:
            track = Track(track.path, highest, track.level)
            plan = backend.analyze(track, options)
    return track, plan


def resolve_tools(app_dir: Path, paths: tuple[str, str] | None) -> tuple[MediaTools, dict[str, bool]]:
    tools = MediaTools.configured(*paths) if paths else MediaTools.detect(app_dir)
    return tools, {"ffmpeg": tools.ffmpeg_ok, "ffprobe": tools.ffprobe_ok}


class App:
    def __init__(self, root: tk.Tk, directory: Path | None = None, app_dir: Path | None = None):
        self.root = root
        self.directory = directory or config_dir()
        self.app_dir = app_dir.absolute() if app_dir else Path(__file__).resolve().parents[1]
        self.settings = Settings.load(self.directory)
        self.log = DebugLog(self.directory)
        self.log.write(
            "boot",
            pid=os.getpid(),
            lang=self.settings.language,
            theme=self.settings.theme,
            base=self.settings.color,
            advanced=self.settings.advanced,
            tk=root.tk.call("info", "patchlevel"),
        )
        self.save_error = ""
        self.tools = MediaTools()
        self.available = {"ffmpeg": False, "ffprobe": False}
        self.backend = Backend(self.tools)
        self.rows: dict[str, Row] = {}
        self.batch_rows: list[Row] = []
        self.report: BatchReport | None = None
        self.failure = ""
        self.dialog: Preferences | None = None
        self.busy = self.closing = self.detecting = False
        self.events: SimpleQueue[Future | Progress] = SimpleQueue()
        self.drops: SimpleQueue[tuple[str, ...]] = SimpleQueue()
        self.detach: Callable[[], None] | None = None
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="audio")
        self.jobs: dict[Future, Callable | None] = {}
        self.output = tk.StringVar(root)
        self.status = tk.StringVar(root)
        self.summary = tk.StringVar(root)
        self.batch = BatchProgress(0, 0, 0)
        self.global_up: int | None = None
        self.policy_pending = False
        self.line = font.nametofont("TkDefaultFont", root=root).metrics("linespace")
        self.pad = max(5, round(self.line * 0.42))
        self.bad = self.good = ""
        root.title("DSEE HX RE   ·   v1.1.3")
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.report_callback_exception = self.callback_error
        apply_style(self)
        self.build()
        root.update_idletasks()
        if os.name == "nt":
            try:
                self.detach = win_drop.install(root.winfo_id(), self.drops)
            except (OSError, AttributeError, ValueError) as exc:
                self.log.write("err", action="drop", err=exc)
        self.translate()
        self.size_window()
        previous = self.settings.detected_root
        self.detect(auto=not self.settings.detected or bool(previous and Path(previous) != self.app_dir))
        root.after(35, self.poll)

    def t(self, zh: str, en: str) -> str:
        return zh if self.settings.language == "zh" else en

    def build(self) -> None:
        p = self.pad
        page = ttk.Frame(self.root, padding=p * 2)
        page.pack(fill="both", expand=True)
        page.columnconfigure(0, weight=1)
        page.rowconfigure(2, weight=1)
        top = ttk.Frame(page)
        top.grid(sticky="ew")
        self.add = ttk.Button(top, command=self.pick_files)
        self.add.pack(side="left")
        self.folder_label = ttk.Label(top)
        self.folder_label.pack(side="left", padx=(p * 2, p))
        self.settings_btn = ttk.Button(top, text="Settings / 设置", command=self.preferences)
        self.settings_btn.pack(side="right")
        self.browse = ttk.Button(top, command=self.pick_output)
        self.browse.pack(side="right", padx=p)
        self.destination = ttk.Entry(top, width=8, state="readonly", textvariable=self.output)
        self.destination.pack(side="left", fill="x", expand=True)
        toolbar = ttk.Frame(page)
        toolbar.grid(row=1, column=0, sticky="ew", pady=p)
        self.all_label = ttk.Label(toolbar, style="Strong.TLabel")
        self.all_label.pack(side="left")
        self.all_level = combo(toolbar, 11, lambda i: self.edit(True, True, LEVELS[i]))
        self.all_level.pack(side="left", padx=p)
        self.all_up = combo(toolbar, 9, lambda i: self.edit(True, False, self.all_factors[i]))
        self.all_up.pack(side="left")
        self.clear = ttk.Button(toolbar, command=lambda: self.remove(True))
        self.clear.pack(side="right")
        self.retry = ttk.Button(toolbar, command=self.retry_analysis)
        self.retry.pack(side="right", padx=p)
        self.mode = ttk.Label(toolbar, style="Muted.TLabel")
        self.mode.pack(side="left", padx=p)

        area = ttk.Frame(page)
        area.grid(row=2, column=0, sticky="nsew")
        area.columnconfigure(0, weight=1)
        area.rowconfigure(0, weight=1)
        self.tree = tree = ttk.Treeview(
            area,
            show="headings",
            height=4,
            selectmode="extended",
            columns=("idx", "name", "rate", "level", "up", "state"),
        )
        tree.grid(sticky="nsew")
        vs = ttk.Scrollbar(area, orient="vertical", command=tree.yview)
        vs.grid(row=0, column=1, sticky="ns")
        hs = ttk.Scrollbar(area, orient="horizontal", command=tree.xview)
        hs.grid(row=1, column=0, sticky="ew")
        tree.configure(yscrollcommand=vs.set, xscrollcommand=hs.set)
        tree.tag_configure("bad", foreground=self.bad)
        tree.tag_configure("done", foreground=self.good)
        tree.bind("<<TreeviewSelect>>", lambda _: self.refresh())
        tree.bind("<Delete>", lambda _: self.remove())
        tree.bind("<Return>", lambda _: self.details())
        tree.bind("<Double-1>", lambda e: self.details() if tree.identify_row(e.y) else None)
        self.empty = ttk.Label(area, anchor="center", justify="center", padding=p * 2)
        self.empty.bind("<Button-1>", lambda _: self.pick_files())
        edit = ttk.Frame(page)
        edit.grid(row=3, column=0, sticky="ew", pady=p)
        self.selected_label = ttk.Label(edit, style="Strong.TLabel")
        self.selected_label.pack(side="left")
        self.level = combo(edit, 11, lambda i: self.edit(False, True, LEVELS[i]))
        self.level.pack(side="left", padx=p)
        self.up = combo(edit, 9, lambda i: self.edit(False, False, self.factors[i]))
        self.up.pack(side="left")
        self.delete = ttk.Button(edit, command=self.remove)
        self.delete.pack(side="right")
        self.detail = ttk.Button(edit, command=self.details)
        self.detail.pack(side="right", padx=p)
        self.summary_box = ttk.Entry(page, width=1, state="readonly", textvariable=self.summary)
        self.summary_box.grid(row=4, column=0, sticky="ew")
        bottom = ttk.Frame(page)
        bottom.grid(row=5, column=0, sticky="ew", pady=(p * 2, 0))
        bottom.columnconfigure(0, weight=1)
        self.status_label = ttk.Label(bottom, textvariable=self.status, width=1)
        self.status_label.bind(
            "<Configure>", lambda e: self.status_label.configure(wraplength=max(1, e.width - 4))
        )
        self.status_label.grid(row=0, column=0, sticky="ew")
        self.bar = ttk.Progressbar(bottom, length=1, maximum=100)
        self.bar.grid(row=1, column=0, sticky="ew", pady=(p // 2, 0))
        self.results = ttk.Button(bottom, command=self.show_results)
        self.results.grid(row=0, column=1, rowspan=2, padx=p)
        self.start = ttk.Button(bottom, style="Go.TButton", width=12, command=self.run)
        self.start.grid(row=0, column=2, rowspan=2, sticky="ns")
        self.root.bind("<Control-o>", lambda _: self.pick_files())
        self.root.bind("<F5>", lambda _: self.retry_analysis())
        self.root.bind("<FocusIn>", self.focus)

    def size_window(self) -> None:
        root = self.root
        root.update_idletasks()
        w, h = root.winfo_screenwidth() - 30, root.winfo_screenheight() - 85
        root.minsize(min(w, self.line * 41), min(h, self.line * 24))
        root.geometry(f"{min(w, self.line * 57)}x{min(h, self.line * 33)}")

    def focus(self, event) -> None:
        if event.widget is self.root and self.settings.color == "system":
            self.restyle()

    def restyle(self) -> None:
        apply_style(self)
        self.tree.tag_configure("bad", foreground=self.bad)
        self.tree.tag_configure("done", foreground=self.good)

    def translate(self) -> None:
        t = self.t
        self.add.configure(text=t("添加音频", "Add files"))
        self.folder_label.configure(text=t("输出文件夹", "Output folder"))
        self.browse.configure(text=t("浏览", "Browse"))
        self.all_label.configure(text=t("全部轨道", "All tracks"))
        self.clear.configure(text=t("清空", "Clear"))
        self.retry.configure(text=t("重新分析", "Reanalyze"))
        self.delete.configure(text=t("移除", "Remove"))
        self.detail.configure(text=t("详情", "Details"))
        self.results.configure(text=t("批次结果", "Results"))
        self.selected_label.configure(text=t("选中轨道", "Selected"))
        hint = t("将音频文件拖入此处\n", "Drop audio files here\n") if self.detach else ""
        self.empty.configure(text=hint + t("点击添加音频  ·  Ctrl+O", "Click to add audio  ·  Ctrl+O"))
        titles = (
            "#",
            t("文件名", "Name"),
            t("采样率", "Sample rate"),
            t("同率扩展", "Same-rate"),
            t("上采样扩展", "Upsample"),
            t("状态", "Status"),
        )
        heading = font.nametofont("TkHeadingFont", root=self.root)
        normal = font.nametofont("TkDefaultFont", root=self.root)
        for col, text, sample in zip(
            self.tree["columns"],
            titles,
            ("999", "filename.flac", "192000 Hz", self.level_name(16), "4×", "Processing 99%"),
            strict=True,
        ):
            width = max(heading.measure(text), normal.measure(sample)) + 3 * self.pad
            anchor = "w" if col == "name" else "center"
            self.tree.heading(col, text=text, anchor=anchor)
            self.tree.column(col, width=width, minwidth=width, stretch=col == "name", anchor=anchor)
        for box in (self.all_level, self.level):
            box.configure(values=[self.level_name(i) for i in LEVELS])
        for key in self.rows:
            self.draw(key)
        self.refresh()

    def level_name(self, value: int) -> str:
        if value == 0:
            return self.t("自动", "Auto")
        return self.t("16 · 关闭", "16 · Off") if value == 16 else f"Level {value}"

    def preferences(self) -> None:
        if not self.busy and not self.dialog and not self.closing:
            self.dialog = Preferences(self)

    def save(self) -> None:
        s = self.settings
        try:
            s.save(self.directory)
            self.save_error = ""
        except (OSError, ValueError) as exc:
            self.save_error = self.t("未保存：", "Not saved: ") + str(exc)
            self.log.write("err", action="save", err=exc)
        self.log.write(
            "settings",
            lang=s.language,
            base=s.color,
            advanced=s.advanced,
            heq=s.heq,
            force_aac_table=s.force_aac_table,
            rate=s.rate,
            bits=s.bits,
            codec=s.codec,
        )

    # Only plain data / backend callables cross into the executor. In particular,
    # even the last reference to a Tk variable must be released on the Tk thread.
    def submit(self, function, *args, then: Callable | None = None, **kwargs) -> Future:
        job = self.pool.submit(function, *args, **kwargs)
        self.jobs[job] = then
        job.add_done_callback(self.events.put)
        return job

    def poll(self) -> None:
        try:
            changed = False
            for _ in range(128):  # leave time for painting and user input
                try:
                    event = self.events.get_nowait()
                except Empty:
                    break
                if isinstance(event, Future):
                    handler = self.jobs.pop(event)
                    if not event.cancelled() and handler:
                        handler(event)
                else:
                    self.progress(event)
                changed = True
            while not self.drops.empty():
                self.ingest(self.drops.get_nowait())
            if changed:
                self.refresh()
        finally:
            if self.closing and not self.jobs:
                self.pool.shutdown(wait=True)
                self.backend.clear()
                self.root.destroy()
            else:
                self.root.after(35, self.poll)

    def detect(self, auto: bool = True) -> None:
        if self.busy or self.closing or self.detecting:
            return
        self.detecting = True
        self.reset_batch()
        for key, row in self.rows.items():
            self.invalidate(row)
            self.draw(key)
        if self.dialog:
            self.dialog.tools_changed()
        paths = None if auto else (self.settings.ffmpeg, self.settings.ffprobe)
        self.submit(resolve_tools, self.app_dir, paths, then=lambda f: self.tools_ready(f, auto))
        self.refresh()

    def tools_ready(self, job: Future, auto: bool) -> None:
        if self.closing:
            return
        self.detecting = False
        try:
            self.tools, self.available = job.result()
        except Exception as exc:  # noqa: BLE001 - surface worker failures even under pythonw
            self.tools = MediaTools()
            self.available = {"ffmpeg": False, "ffprobe": False}
            self.log.write("err", action="tools", err=exc)
        else:
            if auto:
                self.settings.ffmpeg = str(self.tools.ffmpeg or "")
                self.settings.ffprobe = str(self.tools.ffprobe or "")
                self.settings.detected = True
                self.settings.detected_root = str(self.app_dir)
                self.save()
        self.log.write("media", auto=auto, ffmpeg=self.tools.ffmpeg, ffprobe=self.tools.ffprobe, ok=self.available)
        self.backend = Backend(self.tools)
        if self.dialog:
            self.dialog.tools_changed()
            self.dialog.feedback()
        self.reanalyze()

    def pick_files(self) -> None:
        if self.busy or self.closing or self.dialog:
            return
        filters = tuple(f"*.{ext}" for ext in AUDIO_EXTENSIONS)
        files = filedialog.askopenfilenames(
            parent=self.root,
            initialdir=initial_dir(self.settings.add_dir),
            filetypes=[(self.t("音频", "Audio"), filters), ("All", "*")],
        )
        if files:
            self.settings.add_dir = str(Path(files[0]).parent)
            self.save()
            self.ingest(files)

    def pick_output(self) -> None:
        if self.busy or self.closing:
            return
        folder = filedialog.askdirectory(parent=self.root, initialdir=initial_dir(self.settings.out_dir))
        if folder:
            self.output.set(folder)
            self.settings.out_dir = folder
            self.save()
            self.log.write("ingest", out=folder)
            self.refresh()

    def ingest(self, paths: Iterable[str | Path]) -> None:
        if self.busy or self.closing or self.dialog:
            return
        seen = {r.path for r in self.rows.values()}
        added = []
        skipped = 0
        for raw in paths:
            path = Path(raw).absolute()
            if not is_batch_source(path) or path in seen:
                skipped += 1
                continue
            seen.add(path)
            key = self.tree.insert("", "end")
            self.rows[key] = Row(path, len(self.rows))
            added.append(key)
        self.log.write("ingest", n=len(added), skipped=skipped)
        if added:
            self.tree.selection_set(added[0])
            self.tree.focus(added[0])
            self.tree.see(added[0])
            self.reanalyze(policy=True)
        elif skipped:
            self.status.set(
                self.t("已跳过重复、非音频或历史输出文件", "Skipped duplicate, non-audio or previous output")
            )

    @staticmethod
    def invalidate(row: Row) -> None:
        if row.pending:
            row.pending.cancel()  # running probes may finish; their identity no longer matches
        row.pending = None
        row.plan = None
        row.error = ""

    def remove(self, clear: bool = False) -> None:
        if self.busy or self.closing:
            return
        keys = list(self.rows) if clear else list(self.tree.selection())
        if not keys:
            return
        index = self.rows[keys[0]].index
        for key in keys:
            row = self.rows.pop(key)
            self.invalidate(row)
            self.log.write("ingest", drop=row.path)
            if not clear:
                self.submit(self.backend.drop, row.path)
        if clear:
            self.submit(self.backend.clear)
        self.tree.delete(*keys)
        for i, row in enumerate(self.rows.values()):
            row.index = i
        if self.rows:
            self.tree.selection_set(list(self.rows)[min(index, len(self.rows) - 1)])
        self.reanalyze(policy=True)

    def edit(self, all_rows: bool, level: bool, value: int) -> None:
        if self.busy or self.closing or self.detecting or (level and not self.settings.advanced):
            return
        keys = list(self.rows) if all_rows else list(self.tree.selection())
        if not level:
            self.policy_pending = False
            self.global_up = value if all_rows else None
        for key in keys:
            row = self.rows[key]
            if level:
                row.level = value
            else:
                # As in App.tsx, a deliberate toolbar choice applies to every
                # row. Auto and the per-track menu still keep hi-res at 1×.
                if all_rows or value in row.factors(self.settings.advanced):
                    row.up = value
        self.log.write(
            "up_policy", n=len(keys), all=all_rows, level=value if level else None, up=None if level else value
        )
        self.reanalyze(keys)

    def retry_analysis(self) -> None:
        if not self.busy and not self.closing and not self.detecting and not self.dialog:
            self.detect(auto=False)  # recheck saved paths and discard even unchanged failed sessions

    def reanalyze(self, keys: list[str] | None = None, *, policy: bool = False) -> None:
        if self.busy or self.closing:
            return
        self.reset_batch()
        if policy:
            self.policy_pending = True
            self.global_up = None
        options = self.settings.options()
        for key in self.rows if keys is None else keys:
            row = self.rows[key]
            if not options:
                row.level = 0
                if policy:
                    row.up = None
            self.invalidate(row)
            if not self.detecting:
                self.log.write(
                    "analyze",
                    path=row.path,
                    up=row.up or "auto",
                    level=row.level,
                    bits=options.file_bits if options else 32,
                )
                row.pending = self.submit(
                    analyze,
                    self.backend,
                    row.track(),
                    options,
                    self.policy_pending,
                    then=lambda f, k=key: self.analyzed(k, f),
                )
            self.draw(key)
        self.refresh()

    def analyzed(self, key: str, job: Future) -> None:
        row = self.rows.get(key)
        if self.closing or not row or row.pending is not job:
            return
        row.pending = None
        try:
            track, plan = job.result()
        except Exception as exc:  # noqa: BLE001 - one failed future must not stall the queue
            row.error = str(exc) or type(exc).__name__
            self.log.write("err", action="analyze", path=row.path, err=row.error)
        else:
            row.up, row.plan = track.up_factor, plan
            row.error = plan.error or ""
            self.log.write(
                "analyze",
                path=row.path,
                active=plan.active,
                processable=plan.processable,
                in_fs=plan.info.facts.rate,
                out_fs=plan.dsp_rate,
                up=plan.up_factor,
                bits=plan.output_bits,
                level=plan.level,
                same=plan.same_rate_repair,
                allowed=plan.allowed_ups,
                slots=plan.slot_cost,
                vorbis_table=plan.vorbis_table,
                warning=plan.warning,
                err=plan.error,
            )
        self.draw(key)

    def reset_batch(self) -> None:
        if self.batch_rows:
            for key, row in self.rows.items():
                row.progress = row.result = None
                self.draw(key)
        self.batch_rows = []
        self.batch = BatchProgress(0, 0, 0)
        self.report = None
        self.failure = ""

    def can_run(self) -> bool:
        return bool(
            self.rows
            and self.output.get()
            and all(self.available.values())
            and not (self.busy or self.closing or self.detecting)
            and all(r.plan and r.plan.processable and not r.pending for r in self.rows.values())
        )

    def run(self) -> None:
        if not self.can_run() or self.dialog:
            return
        self.reset_batch()
        self.busy = True
        self.batch_keys = list(self.rows)
        self.batch_rows = list(self.rows.values())
        tracks = tuple(r.track() for r in self.batch_rows)
        self.log.write("run", n=len(tracks), out=self.output.get())
        self.submit(
            process_batch,
            self.backend,
            tracks,
            self.output.get(),
            advanced=self.settings.options(),
            on_progress=self.events.put,
            then=self.finished,
        )
        self.refresh()

    def progress(self, event: Progress) -> None:
        if isinstance(event, BatchProgress):
            self.batch = event
            self.log.write("run", done=event.finished, total=event.total, slots=event.slots, pct=event.percent)
        else:
            row = self.batch_rows[event.index]
            row.progress = event
            self.draw(self.batch_keys[event.index])
            if event.stage in ("failed", "done"):
                self.log.write(
                    "hop",
                    path=event.path,
                    done=event.hops_done,
                    total=event.hops_total,
                    stage=event.stage,
                    pct=event.percent,
                    err=event.error,
                )

    def finished(self, job: Future) -> None:
        self.busy = False
        try:
            report: BatchReport = job.result()
        except Exception as exc:  # noqa: BLE001 - always restore controls after a failed batch
            self.failure = str(exc) or type(exc).__name__
            self.log.write("err", action="run", err=self.failure)
            for row in self.batch_rows:
                if not row.progress or row.progress.stage not in ("done", "failed"):
                    row.progress = TrackProgress(row.index, row.path, "failed", error=self.failure)
        else:
            self.report = report
            self.log.write(
                "run",
                ok=report.ok,
                fail=report.fail,
                wall_s=report.wall_secs,
                slots=report.slots,
                peak=report.peak_tracks,
            )
            for item in report.items:
                row = self.batch_rows[item.index]
                row.result = item.report
                if item.report:
                    row.plan = item.report.plan
                    self.log.write(
                        "run",
                        path=row.path,
                        out=item.report.output,
                        rate=item.report.file_rate,
                        warning=item.report.warning,
                    )
                else:
                    self.log.write("err", action="run", path=row.path, err=item.error)
        for key in self.rows:
            self.draw(key)

    def draw(self, key: str) -> None:
        row = self.rows[key]
        a, progress, t = row.plan, row.progress, self.t
        tag = ""
        if progress:
            if progress.stage == "failed":
                state, tag = t("失败", "Failed"), "bad"
            elif progress.stage == "done":
                state, tag = t("已处理", "Done") + " 100%", "done"
            elif progress.stage == "running":
                state = t("处理中", "Processing") + f" {progress.percent}%"
            else:
                state = t("准备中", "Preparing")
        elif row.error:
            state, tag = t("不可用", "Unavailable"), "bad"
        elif not a:
            state = t("分析中…", "Analyzing…")
        elif a.heq_only:
            state = t("仅 HEQ", "HEQ only")
        else:
            state = t("待处理", "Pending")
        if a and a.warning and not row.error and (not progress or progress.stage == "done"):
            state += " !"
        self.tree.item(
            key,
            values=(
                row.index + 1,
                row.path.name,
                f"{a.info.facts.rate} Hz" if a else "—",
                self.level_name(a.display_level) if a else "—",
                f"{a.up_factor}×" if a else "—",
                state,
            ),
            tags=(tag,) if tag else (),
        )

    def refresh(self) -> None:
        rows = list(self.rows.values())
        selected = [self.rows[k] for k in self.tree.selection()]
        t, adv = self.t, self.settings.advanced
        locked = self.busy or self.closing
        pending = sum(r.pending is not None for r in rows)
        if self.policy_pending and not pending and not self.detecting:
            values = {
                max(r.plan.allowed_ups)
                for r in rows
                if r.plan and r.plan.active and r.plan.allowed_ups and (adv or r.plan.info.facts.rate <= 48000)
            }
            self.global_up = values.pop() if len(values) == 1 else None
            self.policy_pending = False
            self.log.write("up_policy", n=len(rows), common=self.global_up or "-")
        if rows:
            self.empty.place_forget()
        else:
            self.empty.place(relx=0.5, rely=0.5, anchor="center")
        self.mode.configure(text=t("高级", "Advanced") if adv else t("普通", "Normal"))
        self.start.configure(text=t("处理中…", "Working…") if self.busy else t("开始", "Start"))
        for button, enabled in (
            (self.add, not locked),
            (self.browse, not locked),
            (self.settings_btn, not locked),
            (self.clear, rows and not locked),
            (self.delete, selected and not locked),
            (self.retry, rows and not locked and not self.detecting),
            (self.detail, bool(selected)),
            (self.results, self.report or self.failure),
            (self.start, self.can_run()),
        ):
            button.configure(state="normal" if enabled else "disabled")
        self.all_factors = sorted({u for r in rows for u in r.factors(adv)})
        self.factors = sorted(set.intersection(*(set(r.factors(adv)) for r in selected))) if selected else []
        for group, level, up, factors in (
            (rows, self.all_level, self.all_up, self.all_factors),
            (selected, self.level, self.up, self.factors),
        ):
            ready = group and not locked and not self.detecting and not any(r.pending for r in group)
            level.configure(state="readonly" if ready and adv else "disabled")
            up.configure(values=[f"{i}×" for i in factors], state="readonly" if ready and factors else "disabled")
            levels = {r.plan.display_level for r in group if r.plan}
            ups = {r.plan.up_factor for r in group if r.plan}
            factor = self.global_up if group is rows else (ups.pop() if len(ups) == 1 else None)
            level.set(
                self.level_name(levels.pop()) if len(levels) == 1 and (adv or group is selected) else "Level"
            )
            up.set(f"{factor}×" if factor else t("倍率", "Factor"))
        if selected:
            self.summary.set(self.describe(selected[0], brief=True))
        else:
            self.summary.set(
                t(
                    "同目录加 _dsee，重名自动编号，不覆盖已有文件。",
                    "Same folder: add _dsee. Existing names are numbered, never overwritten.",
                )
            )
        self.bar.configure(value=self.batch.percent)
        self.update_status(pending)

    def update_status(self, pending: int) -> None:
        t, n = self.t, len(self.rows)
        bad = False
        if self.closing:
            message = t("等待后台任务完成后关闭…", "Closing after background work finishes…")
        elif self.detecting:
            message = t("正在检查媒体工具…", "Checking media tools…")
        elif not all(self.available.values()):
            missing = ", ".join(k for k, ok in self.available.items() if not ok)
            message, bad = missing + t(" 不可用，请打开 Settings", " unavailable — open Settings"), True
        elif self.busy:
            message = t("处理中", "Working") + f"  {self.batch.finished}/{n}  ·  {self.batch.percent}%"
        elif self.failure:
            message, bad = t("批次失败，请查看结果", "Batch failed — see Results"), True
        elif self.report:
            message = self.report_title()
            bad = bool(self.report.fail)
        elif pending:
            message = t("分析中", "Analyzing") + f"  {n - pending}/{n}"
        elif any(r.error for r in self.rows.values()):
            message, bad = (
                t(
                    "存在不可用轨道，请查看详情、调整或移除",
                    "Unavailable tracks — check Details, adjust or remove",
                ),
                True,
            )
        elif self.save_error or self.log.error:
            message, bad = t("设置或日志写入失败，详见设置", "Settings or log write failed — see Settings"), True
        elif not n:
            message = t("请添加音频文件", "Add audio files to begin")
        elif not self.output.get():
            message = t("请选择输出文件夹", "Choose an output folder")
        else:
            message = t(f"{n} 首 · 就绪", f"Ready · {n} track" + ("s" if n > 1 else ""))
        if not (bad or pending or self.busy or self.detecting or self.closing):
            count = sum(1 for r in self.rows.values() if r.plan and r.plan.warning)
            if count:
                message += t(f" · 警告：{count} 首 Vorbis 回退 AAC 码表（!）",
                             f" · Warning: {count} Vorbis AAC table fallback(s) (!)")
        self.status_label.configure(style="Bad.TLabel" if bad else "TLabel")
        self.status.set(message)

    def describe(self, row: Row, *, brief: bool = False) -> str:
        t, a, progress = self.t, row.plan, row.progress
        lines = []
        if progress and progress.error:
            lines.append(progress.error)
        if row.error:
            lines.append(row.error)
        if a and a.warning:
            lines.append(t("警告：Vorbis 码率或音频规格不在实测表内，已回退 AAC 码表", a.warning))
        if row.result:
            lines.append(t("输出：", "Output: ") + (row.result.output.name if brief else str(row.result.output)))
            if row.result.warning:
                warning = row.result.warning
                if a and a.warning:
                    warning = warning.removeprefix(a.warning).removeprefix("; ")
                if warning:
                    lines.append(warning)
        if progress:
            lines.append(f"{progress.percent}% · hops {progress.hops_done}/{progress.hops_total or '?'}")
        if brief and lines:
            return lines[0].splitlines()[0]
        if a:
            info = a.info
            f = info.facts
            options = self.settings.options()
            target = (options and options.file_rate) or a.dsp_rate
            ext = export_extension(row.path, target, options.file_codec if options else "")
            if a.heq_only and not brief:
                lines.append(t("DSEE 未激活，仅 HEQ（与 MC 一致）", "DSEE off, HEQ only (matches Music Center)"))
            if a.processable:
                if a.f80 and a.work_rate > 48000:
                    lines.append(t("高采样率强制 F80 可能失真，建议 1× 后指定输出采样率",
                                   "Forced hi-res F80 may distort; prefer 1× and set the file rate"))
                lines.append(
                    f"DSP {a.work_rate} → {a.dsp_rate} Hz · {ext.upper()} {target} Hz · "
                    + t("请求", "requested ")
                    + f"{a.output_bits}-bit"
                )
                if a.output_bits == 32 and ext in ("flac", "m4a", "mp4"):
                    codec = "FLAC" if ext == "flac" else "ALAC"
                    lines.append(
                        t(
                            f"{codec} 实测 24 位，保留 32 位请用 PCM WAV",
                            f"{codec} writes 24 bits here; use PCM WAV for 32 bits",
                        )
                    )
            if brief:
                return "  ·  ".join(lines)
            if a.vorbis_table and not a.warning:
                lines.append({
                    "vorbis": t("Vorbis 专用码表", "Vorbis level table"),
                    "aac-forced": t("Vorbis：强制 AAC 码表", "Vorbis: forced AAC level table"),
                    "manual": t("Vorbis：手动 Level 优先", "Vorbis: manual level override"),
                }[a.vorbis_table])
            lines.extend(
                [
                    str(row.path),
                    " · ".join(v for v in (info.title, info.artist, info.album) if v),
                    (
                        f"{f.codec_name} · {info.format_name} · {f.rate} Hz · {f.bits}-bit ({info.sample_fmt}) · "
                        f"{f.channels} ch · {f.bit_rate / 1000:g} kb/s · {info.duration:.2f} s"
                    ),
                    (
                        f"Mode {a.mode} · F76 {int(a.f76)} · Level {a.display_level} · F80 {int(a.f80)} · "
                        f"{a.up_factor}× · HEQ {int(a.heq_only or a.overrides.heq)} · {a.slot_cost} slot(s)"
                    ),
                ]
            )
        else:
            lines.append(str(row.path))
        return "\n".join(filter(None, lines))

    def details(self) -> None:
        keys = self.tree.selection()
        if keys:
            popup(
                self.root,
                self.t("轨道详情", "Track details"),
                "\n\n".join(self.describe(self.rows[k]) for k in keys),
            )

    def report_title(self) -> str:
        r = self.report
        if not r:
            return self.failure
        return self.t(f"成功 {r.ok} · 失败 {r.fail}", f"{r.ok} done · {r.fail} failed") + f" · {r.wall_secs:.2f} s"

    def show_results(self) -> None:
        lines = [self.report_title()]
        if self.report:
            lines.append(
                self.t("槽数", "Slots")
                + f": {self.report.slots}  ·  "
                + self.t("峰值并发", "Peak tracks")
                + f": {self.report.peak_tracks}"
            )
        lines.extend(self.describe(r) for r in self.batch_rows)
        popup(self.root, self.t("批次结果", "Batch results"), "\n\n".join(lines))

    def callback_error(self, exc, value, tb) -> None:
        self.log.write("err", action="tk", err="".join(traceback.format_exception(exc, value, tb)))
        self.status.set(self.t("界面错误，请查看日志", "Interface error — see log"))

    def close(self) -> None:
        if self.closing:
            return
        self.closing = True
        if self.detach:
            self.detach()
        if self.dialog:
            self.dialog.close()
        # Skip queued probes, but never terminate an active probe or audio batch.
        for row in self.rows.values():
            if row.pending:
                row.pending.cancel()
        self.refresh()


def main() -> None:
    if os.name == "nt" and tk.TkVersion < 9:
        import ctypes

        ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    App(root)
    root.mainloop()

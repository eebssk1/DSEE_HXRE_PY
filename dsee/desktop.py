"""Shared ttk presentation and the settings dialog."""

from __future__ import annotations

import os
import tkinter as tk
import webbrowser
from datetime import UTC, datetime
from pathlib import Path
from tkinter import filedialog, font, ttk
from typing import TYPE_CHECKING

from .backend import BITS
from .settings import CODECS, COLORS, RATES, initial_dir

if TYPE_CHECKING:
    from .gui import App


def apply_style(app: App) -> None:
    s = app.settings
    style = ttk.Style(app.root)
    if style.theme_use() != "clam":
        style.theme_use("clam")
    dark = s.theme == "dark"
    bg, field, fg, faint, edge, hover = (
        ("#1c1f24", "#262a31", "#f4f5f7", "#afb7c3", "#404650", "#363d47")
        if dark
        else ("#f1f3f6", "#ffffff", "#202632", "#546174", "#c3cbd6", "#e3e9f1")
    )
    accents = ("#2066a7", "#494f59", "#465163", "#af303d", "#b44c09", "#936300", "#19704a", "#185db7", "#7937a5")
    accent = accents[COLORS.index(s.color)]
    if s.color == "system" and os.name == "nt":
        try:
            import ctypes as c

            color, opaque = c.c_uint(), c.c_int()
            if c.windll.dwmapi.DwmGetColorizationColor(c.byref(color), c.byref(opaque)) == 0:
                accent = f"#{color.value & 0xFFFFFF:06x}"
        except (OSError, AttributeError):
            pass
    r, g, b = bytes.fromhex(accent[1:])
    ink = "#101010" if 299 * r + 587 * g + 114 * b > 140000 else "#ffffff"
    app.root.configure(bg=bg)
    style.configure(
        ".",
        background=bg,
        foreground=fg,
        fieldbackground=field,
        bordercolor=edge,
        lightcolor=edge,
        darkcolor=edge,
        troughcolor=hover,
        arrowcolor=fg,
        selectbackground=accent,
        selectforeground=ink,
        font="TkDefaultFont",
    )
    style.map(".", foreground=[("disabled", faint)], background=[("active", hover)])
    style.configure("TButton", padding=(app.pad, app.pad // 2), width=-5)
    style.map("TButton", background=[("pressed", edge), ("active", hover)])
    style.configure("Go.TButton", background=accent, foreground=ink, font="TkHeadingFont")
    style.map(
        "Go.TButton",
        background=[("disabled", hover), ("pressed", edge), ("!disabled", accent)],
        foreground=[("disabled", faint), ("pressed", fg), ("!disabled", ink)],
    )
    style.configure("Muted.TLabel", foreground=faint)
    style.configure("Strong.TLabel", font="TkHeadingFont")
    app.bad = "#ffabab" if dark else "#ad1d27"
    app.good = "#83dfaf" if dark else "#106140"
    style.configure("Bad.TLabel", foreground=app.bad)
    style.configure("Good.TLabel", foreground=app.good)
    style.configure("TNotebook.Tab", padding=(app.pad, app.pad // 2))
    style.map("TNotebook.Tab", background=[("selected", accent)], foreground=[("selected", ink)])
    style.configure("Horizontal.TProgressbar", background=accent, lightcolor=accent, darkcolor=accent)
    style.configure("Treeview", background=field, rowheight=app.line + app.pad * 2)
    style.configure("Treeview.Heading", padding=(2, app.pad // 2), font="TkHeadingFont")
    style.map("Treeview", background=[("selected", accent)], foreground=[("selected", ink)])
    for name in ("TEntry", "TCombobox"):
        style.configure(name, padding=app.pad // 2, insertcolor=fg)
        style.map(
            name,
            fieldbackground=[("disabled", bg), ("readonly", field)],
            foreground=[("disabled", faint), ("readonly", fg)],
            background=[("active", hover), ("readonly", field)],
            arrowcolor=[("disabled", faint), ("!disabled", fg)],
        )
    style.map(
        "TCheckbutton",
        indicatorbackground=[("selected", accent), ("!selected", field)],
        indicatorforeground=[("selected", ink)],
    )


def combo(parent: tk.Misc, width: int, command) -> ttk.Combobox:
    box = ttk.Combobox(parent, width=width, state="readonly", exportselection=False)
    box.bind("<<ComboboxSelected>>", lambda _: command(box.current()))
    # Scrolling a long queue should not inadvertently change a parameter.
    box.bind("<MouseWheel>", lambda _: "break")
    return box


def popup(parent: tk.Misc, title: str, text: str) -> tk.Toplevel:
    """An individually scrollable, selectable detail or log snapshot."""
    top = tk.Toplevel(parent)
    top.title(title)
    top.transient(parent.winfo_toplevel())
    top.columnconfigure(0, weight=1)
    top.rowconfigure(0, weight=1)
    style = ttk.Style(top)
    body = tk.Text(
        top,
        wrap="char",
        font="TkDefaultFont",
        padx=12,
        pady=10,
        relief="flat",
        bg=style.lookup(".", "fieldbackground"),
        fg=style.lookup(".", "foreground"),
        selectbackground=style.lookup(".", "selectbackground"),
        selectforeground=style.lookup(".", "selectforeground"),
    )
    bar = ttk.Scrollbar(top, command=body.yview)
    body.configure(yscrollcommand=bar.set)
    body.grid(sticky="nsew")
    bar.grid(row=0, column=1, sticky="ns")
    body.insert("1.0", text)
    body.configure(state="disabled")
    fit(top)
    top.bind("<Escape>", lambda _: top.destroy())
    top.grab_set()
    body.focus_set()
    return top


def fit(top: tk.Toplevel) -> None:
    top.update_idletasks()
    w = min(top.winfo_reqwidth(), top.winfo_screenwidth() - 32)
    h = min(top.winfo_reqheight(), top.winfo_screenheight() - 90)
    parent = top.master.winfo_toplevel()
    x = parent.winfo_rootx() + (parent.winfo_width() - w) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - h) // 2
    x = max(0, min(x, top.winfo_screenwidth() - w - 12))
    y = max(0, min(y, top.winfo_screenheight() - h - 65))
    top.geometry(f"{w}x{h}+{x}+{y}")


class Preferences(tk.Toplevel):
    def __init__(self, app: App):
        super().__init__(app.root)
        self.app = app
        self.s = app.settings
        self.t = app.t
        # On a short high-DPI display keep room for the wrapped audio notes and footer.
        self.p = min(app.pad, max(4, (self.winfo_screenheight() - 90 - 17 * app.line) // 16))
        self.transient(app.root)
        self.title("Settings · 设置")
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda _: self.close())
        self.paths = {name: tk.StringVar(self, getattr(self.s, name)) for name in ("ffmpeg", "ffprobe")}
        self.enabled = tk.BooleanVar(self, self.s.advanced)
        self.notice = tk.StringVar(self)
        self.build()
        fit(self)
        self.minsize(self.winfo_width(), self.winfo_height())
        self.grab_set()
        self.language.focus_set()

    def build(self) -> None:
        t, p = self.t, self.p
        frame = ttk.Frame(self, padding=p)
        frame.pack(fill="both", expand=True)
        self.frame = frame
        self.tabs = ttk.Notebook(frame)
        self.tabs.pack(fill="both", expand=True)
        general, audio, about = [ttk.Frame(self.tabs, padding=p * 2) for _ in range(3)]
        for tab, name in (
            (general, t("常规与工具", "General & tools")),
            (audio, t("音频", "Audio")),
            (about, t("关于", "About")),
        ):
            self.tabs.add(tab, text=name)
            tab.columnconfigure(1, weight=1)
        ttk.Label(general, text="Language / 语言").grid(row=0, column=0, sticky="w")
        self.language = combo(general, 12, self.change_language)
        self.language.configure(values=("中文", "English"))
        self.language.current(int(self.s.language == "en"))
        self.language.grid(row=0, column=1, sticky="w", padx=p)
        ttk.Label(general, text=t("主题", "Theme")).grid(row=1, column=0, sticky="w")
        self.color = combo(general, 16, self.change_color)
        self.color.configure(
            values=t(
                "跟随系统 黑 白 红 橙 黄 绿 蓝 紫", "System Black White Red Orange Yellow Green Blue Purple"
            ).split()
        )
        self.color.current(COLORS.index(self.s.color))
        self.color.grid(row=1, column=1, sticky="w", padx=p, pady=p)
        self.entries: dict[str, ttk.Entry] = {}
        self.resolved: dict[str, tk.StringVar] = {}
        self.indicators: dict[str, ttk.Label] = {}
        self.tool_buttons = []
        for i, name in enumerate(self.paths):
            row = 2 + i * 2
            ttk.Label(general, text="FF" + name[2:]).grid(row=row, column=0, sticky="w")
            entry = ttk.Entry(general, width=33, textvariable=self.paths[name])
            entry.grid(row=row, column=1, sticky="ew", padx=p)
            entry.bind("<Return>", self.apply_paths)
            entry.bind("<FocusOut>", self.apply_paths)
            self.entries[name] = entry
            pick = ttk.Button(general, text=t("浏览", "Browse"), command=lambda n=name: self.pick(n))
            pick.grid(row=row, column=2, sticky="ew")
            self.tool_buttons.append(pick)
            status = ttk.Label(general)
            status.grid(row=row + 1, column=0, sticky="w", pady=p)
            self.indicators[name] = status
            value = tk.StringVar(self)
            self.resolved[name] = value
            ttk.Entry(general, width=1, state="readonly", textvariable=value).grid(
                row=row + 1, column=1, columnspan=2, sticky="ew", padx=(p, 0), pady=p
            )
        self.detect = ttk.Button(general, text=t("自动检测", "Auto-detect"), command=self.app.detect)
        self.detect.grid(row=6, column=0, sticky="w")
        self.tool_buttons.append(self.detect)
        ttk.Label(
            general, style="Muted.TLabel", text=t("程序目录 → 环境变量 → PATH", "App folder → environment → PATH")
        ).grid(row=6, column=1, columnspan=2, sticky="w", padx=p)
        self.tools_changed()
        self.audio_tab(audio)
        ttk.Label(about, text="DSEE HX RE   v1.1.3   ·   Python", style="Strong.TLabel").pack(anchor="w", pady=p)
        for label, url in (
            (t("项目仓库", "Repository"), "https://github.com/x1aoqv/DSEE_HX_RE"),
            (t("作者", "By") + "  @难产房", "mailto:Le_Fan_Qv@outlook.com"),
            (t("感谢", "Thanks") + "  @音乐料理房", "mailto:1250335352@qq.com"),
        ):
            ttk.Button(about, text=label, command=lambda u=url: self.open_link(u)).pack(anchor="w", pady=p // 2)
        ttk.Label(
            about,
            text=t("日志可能含完整文件路径，分享前请检查。", "Check logs for personal file paths before sharing."),
            style="Muted.TLabel",
        ).pack(anchor="w", pady=p)
        footer = ttk.Frame(frame)
        footer.pack(fill="x", pady=(p, 0))
        self.view = ttk.Button(footer, text=t("查看日志", "View log"), command=self.view_log)
        self.view.pack(side="left")
        self.export = ttk.Button(footer, text=t("导出日志", "Export log"), command=self.export_log)
        self.export.pack(side="left", padx=p)
        self.done = ttk.Button(footer, text=t("返回", "Back"), command=self.close)
        self.done.pack(side="right")
        ttk.Entry(frame, textvariable=self.notice, state="readonly", width=1).pack(fill="x", pady=(p, 0))
        self.feedback()

    def audio_tab(self, tab: ttk.Frame) -> None:
        t, p = self.t, self.p
        self.switch = ttk.Checkbutton(
            tab, variable=self.enabled, text=t("高级设置", "Advanced"), command=self.change_audio
        )
        self.switch.grid(row=0, column=0, columnspan=2, sticky="w")
        wrap = font.nametofont("TkDefaultFont", root=self).measure("0" * 55)

        def note(row: int, text: str) -> None:
            ttk.Label(tab, style="Muted.TLabel", text=text, wraplength=wrap).grid(
                row=row, column=0, columnspan=2, sticky="w", pady=p // 2
            )

        note(
            1,
            t(
                "普通模式跟随源格式。强制 Level 或 1× / 2× / 4× 可能与 Music Center 效果不同。",
                "Normal follows the source format. Forcing Level or 1× / 2× / 4× may differ from Music Center.",
            ),
        )
        self.controls: dict[str, ttk.Combobox] = {}
        options = (
            (
                "heq",
                t("HEQ 前置整形", "HEQ pre-shaping"),
                (True, False),
                (t("开启", "On"), t("关闭（绕过）", "Off (bypass)")),
            ),
            (
                "rate",
                t("输出采样率", "File sample rate"),
                RATES,
                [t("跟随 DSEE", "Match DSEE") if not n else f"{n} Hz" for n in RATES],
            ),
            ("bits", t("输出位深", "Bit depth"), BITS, [f"{b}-bit" for b in BITS]),
            ("codec", t("输出编码", "Codec"), CODECS, ("PCM WAV", "FLAC", "ALAC (M4A)")),
            (
                "force_aac_table",
                t("Vorbis 自动等级码表", "Vorbis auto level"),
                (False, True),
                (t("自动（优先专用表）", "Auto (Vorbis)"), t("强制 AAC 码表", "Force AAC table")),
            ),
        )
        for row, (key, label, values, labels) in enumerate(options, 2):
            ttk.Label(tab, text=label).grid(row=row, column=0, sticky="w")
            box = combo(tab, 18, lambda i, k=key, v=values: self.change_audio(k, v[i]))
            box.configure(values=labels)
            box.current(values.index(getattr(self.s, key)))
            box.grid(row=row, column=1, sticky="w", padx=p, pady=p // 3)
            self.controls[key] = box
        self.audio_state()
        note(
            2 + len(options),
            t(
                "指定采样率时，DSEE 完成后再用 soxr 重采样。仅 HEQ 的轨道不受 HEQ 旁路影响。",
                "soxr resamples after DSEE. HEQ bypass does not apply to HEQ-only tracks.",
            ),
        )
        note(
            3 + len(options),
            t(
                "32 位 FLAC / ALAC 实测为 24 位。保留 32 位整数请用 PCM WAV。",
                "FLAC / ALAC write 24 bits here. Choose PCM WAV for 32-bit integers.",
            ),
        )

    def feedback(self) -> None:
        self.notice.set(
            self.app.save_error
            or self.app.log.error
            or self.t("更改会立即保存并生效", "Changes are saved immediately")
        )

    def change_language(self, idx: int) -> None:
        self.apply_paths()
        self.s.language = ("zh", "en")[idx]
        self.app.save()
        self.app.translate()
        self.frame.destroy()
        self.build()
        self.minsize(1, 1)
        fit(self)
        self.minsize(self.winfo_width(), self.winfo_height())
        self.language.focus_set()

    def change_color(self, idx: int) -> None:
        self.s.set_color(COLORS[idx])
        self.app.save()
        self.app.restyle()
        self.feedback()

    def audio_state(self) -> None:
        for box in self.controls.values():
            box.configure(state="readonly" if self.s.advanced else "disabled")

    def change_audio(self, key="", value=None) -> None:
        self.s.advanced = self.enabled.get()
        if key:
            setattr(self.s, key, value)
        self.audio_state()
        self.app.save()
        # Only mode switches reapply the default factor policy. Changing
        # codec, file rate, depth or HEQ must not undo a manual 1×/2× choice.
        self.app.reanalyze(policy=not key)
        self.feedback()

    def tools_changed(self) -> None:
        pending = self.app.detecting
        for widget in [*self.tool_buttons, *self.entries.values()]:
            widget.configure(state="disabled" if pending else "normal")
        for name in self.paths:
            if not pending:
                self.paths[name].set(getattr(self.s, name))
            ok = self.app.available[name]
            text = self.t("可用", "OK") if ok else self.t("未找到", "Missing")
            self.indicators[name].configure(
                text="…" if pending else text, style="Good.TLabel" if ok else "Bad.TLabel"
            )
            resolved = self.t("当前解析：", "Resolved: ") + str(getattr(self.app.tools, name) or "—")
            self.resolved[name].set("" if pending else resolved)

    def apply_paths(self, _event=None) -> None:
        if self.app.detecting:
            return
        paths = [v.get().strip().strip('"') for v in self.paths.values()]
        if paths != [self.s.ffmpeg, self.s.ffprobe]:
            self.s.ffmpeg, self.s.ffprobe = (str(Path(p).absolute()) if p else "" for p in paths)
            self.s.detected = True
            self.s.detected_root = ""
            self.app.save()
            self.app.detect(auto=False)
            self.feedback()

    def pick(self, name: str) -> None:
        remembered = "last_" + name
        folder = initial_dir(getattr(self.s, remembered), str(getattr(self.app.tools, name) or ""))
        path = filedialog.askopenfilename(
            parent=self,
            title=name,
            initialdir=folder,
            filetypes=[(name, "*.exe"), ("All", "*")] if os.name == "nt" else [],
        )
        if path:
            setattr(self.s, remembered, path)
            self.paths[name].set(path)
            if path == getattr(self.s, name):
                self.app.save()
            else:
                self.apply_paths()

    def open_link(self, url: str) -> None:
        try:
            if not webbrowser.open(url):
                raise OSError(self.t("无法打开 ", "Cannot open ") + url)
        except OSError as exc:
            self.notice.set(str(exc))
            self.app.log.write("err", action="link", err=exc)

    def view_log(self) -> None:
        try:
            top = popup(self, str(self.app.log.path), self.app.log.read())
            top.bind("<Destroy>", lambda e: self.grab_set() if e.widget is top else None)
        except OSError as exc:
            self.notice.set(str(exc))

    def export_log(self) -> None:
        name = datetime.now(UTC).strftime("dsee-hx-debug-%Y-%m-%dT%H-%M-%S.log")
        dest = filedialog.asksaveasfilename(
            parent=self,
            initialfile=name,
            initialdir=initial_dir(),
            defaultextension=".log",
            filetypes=[("Log", "*.log *.txt"), ("All", "*")],
        )
        if dest:
            try:
                self.app.log.export(Path(dest))
                self.notice.set(self.t("已导出：", "Exported: ") + dest)
            except (ValueError, OSError) as exc:
                self.app.log.write("err", action="export", err=exc)
                self.notice.set(str(exc))

    def close(self) -> None:
        self.apply_paths()
        self.app.dialog = None
        self.destroy()

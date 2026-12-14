"""Synchronous queue coordinator. Only immutable jobs cross the spawn boundary."""

from __future__ import annotations

import multiprocessing as mp
import os
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from contextlib import ExitStack
from dataclasses import dataclass
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Event
from pathlib import Path
from queue import Empty, Full
from time import perf_counter

from .prepare import Advanced, Backend, Track
from .process import Job, ProcessReport, make_job, run_job

AUDIO_EXTENSIONS = ("wav", "wave", "flac", "mp3", "m4a", "aac", "ogg", "wma", "aiff", "aif", "ape", "alac", "opus", "mp4")


def is_batch_source(path: Path) -> bool:
    name = path.name.lower()
    return (not name.startswith(".") and "_dsee." not in name and "_dsee_" not in name
            and path.suffix[1:].lower() in AUDIO_EXTENSIONS)


def list_audio_files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.iterdir() if is_batch_source(p) and p.is_file())


def default_slots() -> int:
    count = getattr(os, "process_cpu_count", os.cpu_count)
    return max(1, count() or 2)


@dataclass(frozen=True)
class TrackProgress:
    index: int  # zero-based queue index, including duplicate paths
    path: Path
    stage: str
    hops_done: int = 0
    hops_total: int = 0
    error: str | None = None

    @property
    def percent(self) -> int:
        if self.stage == "done":
            return 100
        return min(99, self.hops_done * 100 // self.hops_total) if self.hops_total else 0


@dataclass(frozen=True)
class BatchProgress:
    finished: int
    total: int
    slots: int
    complete: bool = False

    @property
    def percent(self) -> int:
        return 100 if self.complete else min(99, self.finished * 100 // max(self.total, 1))


@dataclass(frozen=True)
class ItemResult:
    index: int
    path: Path
    report: ProcessReport | None
    error: str | None


@dataclass(frozen=True)
class BatchReport:
    items: tuple[ItemResult, ...]
    slots: int
    peak_tracks: int
    wall_secs: float

    @property
    def jobs(self) -> int:
        return self.peak_tracks

    @property
    def ok(self) -> int:
        return sum(item.report is not None for item in self.items)

    @property
    def fail(self) -> int:
        return len(self.items) - self.ok

    @property
    def outputs(self) -> list[Path]:
        return [item.report.output for item in self.items if item.report]

    @property
    def errors(self) -> list[str]:
        return [f"{item.path}: {item.error}" for item in self.items if item.error]


Progress = TrackProgress | BatchProgress
Callback = Callable[[Progress], None]

# These belong to a worker, not the application process. A small queue bounds
# backpressure from a slow UI. Reliable completion travels via the Future.
_updates: Queue[tuple[int, int, int]]
_stop: Event


def _initialize(updates: Queue[tuple[int, int, int]], stop: Event) -> None:
    global _updates, _stop
    _updates, _stop = updates, stop


def _work(index: int, job: Job) -> ProcessReport:
    def progress(done: int, total: int) -> None:
        if _stop.is_set():
            raise RuntimeError("batch interrupted")
        try:
            _updates.put_nowait((index, done, total))
        except Full:
            pass

    return run_job(job, progress)


def _parallel(pending: dict[int, Job], slots: int, emit: Callback,
              finish: Callable[[int, ProcessReport | None, Exception | None], None]) -> int:
    context = mp.get_context("spawn")
    workers = min(16, slots, len(pending))
    active: dict[int, tuple[Job, Future[ProcessReport]]] = {}
    free = slots
    peak = 0
    with ExitStack() as stack:
        # Unwind in reverse: request stop, reap workers, close the progress pipe.
        updates = context.Queue(maxsize=32)
        stack.callback(updates.join_thread)
        stack.callback(updates.close)
        stop = context.Event()
        pool = stack.enter_context(ProcessPoolExecutor(
            workers, mp_context=context, initializer=_initialize, initargs=(updates, stop)))
        stack.callback(stop.set)
        while pending or active:
            while free and len(active) < workers:
                # Bypass a 2-slot head if a later 1-slot track fits.
                index = next((i for i, j in pending.items() if j.plan.slot_cost <= free), None)
                if index is None:
                    break
                job = pending.pop(index)
                emit(TrackProgress(index, job.plan.path, "running"))
                try:
                    future = pool.submit(_work, index, job)
                except (OSError, RuntimeError) as exc:
                    finish(index, None, exc)
                    continue
                active[index] = job, future
                free -= job.plan.slot_cost
                peak = max(peak, len(active))
            if not active:
                break
            wait([f for _, f in active.values()], timeout=0.04, return_when=FIRST_COMPLETED)
            for _ in range(32):
                try:
                    index, done, total = updates.get_nowait()
                except Empty:
                    break
                if index in active:
                    emit(TrackProgress(index, active[index][0].plan.path, "running", done, total))
            for index, (job, future) in list(active.items()):
                if not future.done():
                    continue
                del active[index]
                free += job.plan.slot_cost
                try:
                    report = future.result()
                except Exception as exc:  # noqa: BLE001 - isolate any exception returned by a worker
                    finish(index, None, exc)
                else:
                    finish(index, report, None)
    return peak


def process_batch(backend: Backend, tracks: Iterable[Track], directory: Path | str, *,
                  advanced: Advanced | None = None, slots: int | None = None,
                  on_progress: Callback | None = None) -> BatchReport:
    """Block until workers exit. Callbacks run on this thread, never on a worker.

    Explicit rows are not filtered, deduplicated or reordered. Use is_batch_source
    during ingestion. Guard executable entry points for multiprocessing spawn.
    """
    start = perf_counter()
    rows = list(tracks)
    paths = [Path(t.path).absolute() for t in rows]
    total = len(rows)
    budget = (default_slots() if slots is None else max(1, slots)) if total else 0
    emit = on_progress or (lambda event: None)
    results: list[ItemResult] = []

    def finish(index: int, report: ProcessReport | None, exc: Exception | None) -> None:
        message = (str(exc) or type(exc).__name__) if exc is not None else None
        path = paths[index]
        results.append(ItemResult(index, path, report, message))
        if report:
            emit(TrackProgress(index, path, "done", report.hops, report.hops))
        else:
            emit(TrackProgress(index, path, "failed", error=message))
        emit(BatchProgress(len(results), total, budget))

    emit(BatchProgress(0, total, budget))
    # lexists covers real files and dangling links; reserve absent inputs too,
    # even when the output directory is reached through a different alias.
    reserved = set(paths)
    for path in paths:
        try:
            reserved.add(path.parent.resolve() / path.name)
        except (OSError, RuntimeError, ValueError):
            continue  # report inaccessible paths per track, not as a batch failure
    pending: dict[int, Job] = {}
    for index, track in enumerate(rows):
        emit(TrackProgress(index, paths[index], "analyzing"))
        try:
            plan = backend.analyze(track, advanced)
            job = make_job(plan, directory, backend.tools, advanced, reserved)
            reserved.add(job.output)
            pending[index] = job
        except (OSError, RuntimeError, ValueError) as exc:
            finish(index, None, exc)

    peak = 0
    if len(pending) > 1 and budget > 1:
        peak = _parallel(pending, budget, emit, finish)
    else:
        for index, job in pending.items():
            notifying = False

            def progress(done: int, total: int, i: int = index) -> None:
                nonlocal notifying
                notifying = True
                emit(TrackProgress(i, paths[i], "running", done, total))
                notifying = False

            peak = 1
            try:
                prepared = backend.take(rows[index], advanced)
                report = run_job(job, progress, prepared)
            except (OSError, RuntimeError, ValueError) as exc:
                if notifying:
                    raise
                finish(index, None, exc)
            else:
                finish(index, report, None)
    emit(BatchProgress(total, total, budget, complete=True))
    results.sort(key=lambda item: item.index)
    return BatchReport(tuple(results), budget, peak, perf_counter() - start)

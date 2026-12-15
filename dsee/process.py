"""Streaming stereo PCM pipeline. Paths used for intermediates are private to a job."""

import math
import os
import tempfile
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from .dsp import DspError, Overrides, Session
from .export import default_output_path, encode, export_extension, publish
from .media import MediaInfo, MediaTools, decode, probe
from .prepare import Advanced, Analysis, Backend, Prepared, Track, file_stamp

HopCallback = Callable[[int, int], None]
_DEFAULT_OVERRIDES = Overrides()


@dataclass
class StageTiming:
    probe_s: float = 0.0
    open_s: float = 0.0
    decode_s: float = 0.0
    dsp_s: float = 0.0
    write_s: float = 0.0
    export_s: float = 0.0
    total_s: float = 0.0


def render_wav(source: Path, temporary: Path, info: MediaInfo, session: Session,
               tools: MediaTools, timing: StageTiming, on_hop: HopCallback | None = None) -> None:
    """Write a private intermediate. Its owner handles deletion even on failure."""
    cfg = session.cfg
    width = session.source.output_bits // 8
    estimate = math.ceil(info.duration * cfg.src / cfg.rs_in)
    chunk = session.hop_chunk * session.n_in * 4
    if on_hop:
        on_hop(0, estimate)
    last = perf_counter()
    with wave.open(str(temporary), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(width)
        wav.setframerate(cfg.dst)
        start = perf_counter()
        with decode(source, tools, session.decode_rate) as reader:
            while data := reader.read(chunk):
                now = perf_counter()
                timing.decode_s += now - start
                pcm = session.feed(data)
                start = perf_counter()
                timing.dsp_s += start - now
                if session.samples_out * width > 0xFFFFFFFF - 36:
                    raise ValueError("WAV data exceeds RIFF size limit")
                wav.writeframesraw(pcm)
                now = perf_counter()
                timing.write_s += now - start
                if on_hop and now - last >= 0.04:
                    on_hop(session.hops, max(estimate, session.hops + 1) if estimate else 0)
                    last = now
                start = perf_counter()
        now = perf_counter()
        timing.decode_s += now - start
        tail = session.finish()
        start = perf_counter()
        timing.dsp_s += start - now
        if session.samples_out * width > 0xFFFFFFFF - 36:
            raise ValueError("WAV data exceeds RIFF size limit")
        wav.writeframesraw(tail)
    timing.write_s += perf_counter() - start


@dataclass(frozen=True)
class Job:
    plan: Analysis
    output: Path
    file_rate: int
    tools: MediaTools


@dataclass(frozen=True)
class ProcessReport:
    plan: Analysis
    output: Path
    file_rate: int
    hops: int
    samples_out: int
    discarded_bytes: int
    stages: StageTiming
    warning: str | None


def make_job(plan: Analysis, directory: Path | str, tools: MediaTools, advanced: Advanced | None,
             reserved: set[Path] | None = None) -> Job:
    if plan.error:
        raise DspError(plan.error)
    rate = (advanced and advanced.file_rate) or plan.dsp_rate
    codec = advanced.file_codec if advanced else ""
    output = default_output_path(plan.path, Path(directory), rate, codec, reserved)
    return Job(plan, output, rate, tools)


def run_job(job: Job, on_hop: HopCallback | None = None, prepared: Prepared | None = None) -> ProcessReport:
    start = perf_counter()
    plan = job.plan
    if file_stamp(plan.path) != plan.stamp:
        raise RuntimeError(f"source changed after analysis: {plan.path}")
    timing = StageTiming()
    session = None
    if prepared:
        timing.probe_s, timing.open_s = prepared.probe_s, prepared.open_s
        session = prepared.session
    preparation = timing.probe_s + timing.open_s
    if session is None:
        before = perf_counter()
        session = plan.open_session()
        timing.open_s += perf_counter() - before
    job.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".dsee-", dir=job.output.parent) as folder:
        pcm = Path(folder) / "pcm.wav"
        staged = Path(folder) / ("export" + job.output.suffix)
        render_wav(plan.path, pcm, plan.info, session, job.tools, timing, on_hop)
        before = perf_counter()
        warning = encode(job.tools, plan.path, pcm, staged, plan.output_bits, plan.info.has_video,
                         job.file_rate if job.file_rate != plan.dsp_rate else 0)
        if plan.f80 and plan.work_rate > 48000:
            note = "Forced hi-res F80 may introduce artifacts; prefer 1× and a post-DSP file rate"
            warning = f"{note}; {warning}" if warning else note
        if plan.warning:
            warning = f"{plan.warning}; {warning}" if warning else plan.warning
        if file_stamp(plan.path) != plan.stamp:
            raise RuntimeError(f"source changed during processing: {plan.path}")
        publish(staged, job.output)
    timing.export_s = perf_counter() - before
    timing.total_s = perf_counter() - start + preparation
    return ProcessReport(plan, job.output, job.file_rate, session.hops, session.samples_out,
                         session.discarded_bytes, timing, warning)


def process_file(backend: Backend, track: Track, directory: Path | str, *,
                 advanced: Advanced | None = None, on_hop: HopCallback | None = None) -> ProcessReport:
    """Process synchronously on this thread. Only the last callback confirms publication."""
    prepared = backend.take(track, advanced)
    job = make_job(prepared.plan, directory, backend.tools, advanced)
    report = run_job(job, on_hop, prepared)
    if on_hop:
        on_hop(report.hops, report.hops)
    return report


def process_at_rate(tools: MediaTools, source: Path | str, output: Path | str, output_rate: int,
                    output_bits: int = 24, enable: bool = True, *, overrides: Overrides = _DEFAULT_OVERRIDES,
                    on_hop: HopCallback | None = None) -> ProcessReport:
    """Raw process_one request: device rate, not a post-DSP resample or an F80 hint.

    No queue policy or cache. The explicit destination must be new and have a
    supported suffix. Prefer process_file for safe automatic rate/name selection.
    """
    path = Path(source).absolute()
    dest = Path(output).absolute()
    if os.path.lexists(dest):
        raise FileExistsError(f"output already exists: {dest}")
    start = perf_counter()
    stamp = file_stamp(path)
    info = probe(path, tools)
    opened = perf_counter()
    session = Session(info.facts, output_rate, output_bits, enable, overrides=overrides)
    cfg = session.cfg
    if dest.suffix.lower() != "." + export_extension(dest, cfg.dst):
        raise ValueError(f"unsupported destination for {cfg.dst} Hz: {dest}")
    factor = cfg.dst // cfg.src if cfg.f80 else 1
    plan = Analysis(path, stamp, info, output_rate, output_bits, factor, (), overrides, enable).with_session(session)
    prepared = Prepared(plan, session, opened - start, perf_counter() - opened)
    report = run_job(Job(plan, dest, cfg.dst, tools), on_hop, prepared)
    if on_hop:
        on_hop(report.hops, report.hops)
    return report

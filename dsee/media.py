"""Local FFmpeg tools, first audio stream facts and bounded PCM reads."""

import json
import math
import os
import subprocess
import tempfile
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from .dsp import MediaFacts

_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


class MediaError(RuntimeError):
    """A missing tool, malformed probe result or failed external command."""


def _names(tool: str) -> tuple[str, ...]:
    return (tool + ".exe", tool) if os.name == "nt" else (tool,)


def _usable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _in_dir(directory: Path, tool: str) -> Path | None:
    return next((directory / n for n in _names(tool) if _usable(directory / n)), None)


def _search(root: Path, tool: str) -> Path | None:
    names = _names(tool)
    pending = deque([root])
    while pending:
        directory = pending.popleft()
        try:
            for entry in directory.iterdir():
                if entry.name.lower() in names and _usable(entry):
                    return entry
                if not entry.is_symlink() and not entry.is_junction() and entry.is_dir():
                    pending.append(entry)
        except OSError:
            continue
    for key in ("DSEE_" + tool.upper(), tool.upper()):
        path = Path(os.environ.get(key, "").strip())
        if _usable(path):
            return path.absolute()
    for folder in os.get_exec_path() if "PATH" in os.environ else ():
        found = _in_dir(Path(folder), tool)
        if found:
            return found.absolute()
    return None


@dataclass(frozen=True)
class MediaTools:
    ffmpeg: Path | None = None
    ffprobe: Path | None = None

    @classmethod
    def detect(cls, app_dir: Path | str | None = None) -> "MediaTools":
        """Explicit scan: portable root (breadth first), environment, PATH, sibling."""
        root = Path(app_dir).absolute() if app_dir else Path(__file__).resolve().parents[1]
        return cls.configured(_search(root, "ffmpeg"), _search(root, "ffprobe"))

    @classmethod
    def configured(cls, ffmpeg: Path | str | None, ffprobe: Path | str | None = None) -> "MediaTools":
        """Saved paths never silently fall back to an unrelated executable."""
        def path(value: Path | str | None) -> Path | None:
            return Path(str(value).strip()).absolute() if value and str(value).strip() else None

        encoder, probe = path(ffmpeg), path(ffprobe)
        if probe is None and encoder and _usable(encoder):
            probe = _in_dir(encoder.parent, "ffprobe")
        return cls(encoder, probe)

    @property
    def ffmpeg_ok(self) -> bool:
        return self.ffmpeg is not None and _usable(self.ffmpeg)

    @property
    def ffprobe_ok(self) -> bool:
        return self.ffprobe is not None and _usable(self.ffprobe)

    def encoder(self) -> Path:
        if self.ffmpeg is None or not self.ffmpeg_ok:
            raise MediaError(f"ffmpeg not executable: {self.ffmpeg or 'not configured'}")
        return self.ffmpeg


@dataclass(frozen=True)
class MediaInfo:
    facts: MediaFacts
    duration: float
    sample_fmt: str
    format_name: str
    title: str
    artist: str
    album: str
    has_video: bool


def _failure(stage: str, code: int, stderr: bytes) -> MediaError:
    detail = stderr[-8192:].decode("utf-8", "replace").strip()
    return MediaError(f"{stage} (exit {code}): {detail or 'no diagnostic'}")


def run_tool(stage: str, args: list[str | Path]) -> bytes:
    result = subprocess.run(args, check=False, stdin=subprocess.DEVNULL, capture_output=True,
                            creationflags=_FLAGS)
    if result.returncode:
        raise _failure(stage, result.returncode, result.stderr)
    return result.stdout


def _integer(value: object, default: int = 0) -> int:
    try:
        return int(str(value))
    except ValueError:
        return default


def probe(path: Path | str, tools: MediaTools) -> MediaInfo:
    if tools.ffprobe is None or not tools.ffprobe_ok:
        raise MediaError(f"ffprobe not executable: {tools.ffprobe or 'not configured'}")
    source = Path(path).absolute()
    if not source.is_file():
        raise MediaError(f"not a file: {source}")
    raw = run_tool("ffprobe", [tools.ffprobe, "-v", "error", "-show_streams", "-show_format",
                               "-of", "json", source])
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise MediaError(f"invalid ffprobe JSON: {exc}") from exc
    streams = data.get("streams") if isinstance(data, dict) else None
    if not isinstance(streams, list) or not all(isinstance(s, dict) for s in streams):
        raise MediaError("no streams")
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not audio:
        raise MediaError(f"no audio stream: {source}")
    container = data.get("format", {})
    if not isinstance(container, dict):
        raise MediaError("invalid ffprobe format")
    fmt = str(audio.get("sample_fmt") or "").lower()
    bits = _integer(audio.get("bits_per_raw_sample"), _integer(audio.get("bits_per_sample")))
    if bits <= 0:
        bits = 32 if "s32" in fmt or "flt" in fmt else 8 if "u8" in fmt else 16
    stream_rate = _integer(audio.get("bit_rate"), -1)
    facts = MediaFacts(
        _integer(audio.get("sample_rate")), _integer(audio.get("channels")), bits,
        stream_rate if stream_rate >= 0 else _integer(container.get("bit_rate")),
        str(audio.get("codec_name") or "").lower(), "cbr" in source.name.lower(),
        bit_rate_from_container=stream_rate < 0,
    )
    if facts.rate <= 0:
        raise MediaError("invalid input sample rate")
    try:
        duration = float(container.get("duration", 0))
    except (TypeError, ValueError):
        duration = 0.0
    tags = {k.lower(): str(v) for obj in (container, audio) if isinstance(obj.get("tags"), dict)
            for k, v in obj["tags"].items()}
    return MediaInfo(facts, duration if math.isfinite(duration) and duration > 0 else 0.0,
                     fmt, container.get("format_name", ""), tags.get("title", ""),
                     tags.get("artist", ""), tags.get("album", ""),
                     any(s.get("codec_type") == "video" for s in streams))


def soxr(rate: int) -> list[str]:
    return ["-af", f"aresample=resampler=soxr:precision=33:osr={rate}", "-ar", str(rate)]


@contextmanager
def decode(path: Path, tools: MediaTools, rate: int | None) -> Iterator[IO[bytes]]:
    """Read stereo S32LE to EOF. Kill and reap on premature exit, including callback errors."""
    # Without -xerror FFmpeg may return success after skipping damaged audio
    # frames, leaving an apparently successful but incomplete export.
    args: list[str | Path] = [tools.encoder(), "-v", "error", "-xerror", "-threads", "1", "-filter_threads", "1",
                              "-i", path.absolute(), "-map", "0:a:0"]
    if rate:
        args.extend(soxr(rate))
    args.extend(["-f", "s32le", "-acodec", "pcm_s32le", "-ac", "2", "-"])
    # stderr must keep draining even while DSP/writes block the stdout reader.
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
        creationflags=_FLAGS, bufsize=256 * 1024,
    ) as proc:
        assert proc.stdout is not None
        try:
            yield proc.stdout
            proc.stdout.close()
            code = proc.wait()
            if code:
                errors.seek(max(0, errors.tell() - 8192))
                raise _failure("ffmpeg decode", code, errors.read())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

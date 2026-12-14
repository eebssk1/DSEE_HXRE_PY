"""Choose a safe destination, encode privately, then publish without replacing files."""

import os
from pathlib import Path

from .media import MediaError, MediaTools, run_tool, soxr

_LOSSY = {"mp3", "aac", "ogg", "opus", "wma"}
_FORCED = {"pcm": "wav", "wav": "wav", "flac": "flac", "alac": "m4a", "m4a": "m4a"}


def export_extension(source: Path, rate: int, codec: str = "") -> str:
    if codec:
        return _FORCED[codec.strip().lower()]
    ext = source.suffix[1:].lower()
    if ext in _LOSSY:
        return "wav" if rate > 48000 else ext
    if ext in ("flac", "m4a", "mp4", "aiff"):
        return ext
    # No FFmpeg APE encoder; never put PCM behind a misleading suffix.
    return {"aif": "aiff", "alac": "m4a"}.get(ext, "wav")


def default_output_path(source: Path, directory: Path, rate: int, codec: str = "",
                        reserved: set[Path] | None = None) -> Path:
    """Use canonical parent paths, but preserve the user's input basename."""
    folder = directory.resolve()
    stem = source.stem + ("_dsee" if source.parent.resolve() == folder else "")
    ext = export_extension(source, rate, codec)
    dest = folder / f"{stem}.{ext}"
    index = 1
    while os.path.lexists(dest) or (reserved and dest in reserved):
        index += 1
        dest = folder / f"{stem}_{index}.{ext}"
    return dest


def _audio_args(ext: str, bits: int) -> list[str]:
    if ext in ("wav", "wave", "aiff", "aif"):
        endian = "be" if ext in ("aiff", "aif") else "le"
        return ["-c:a", f"pcm_s{bits}{endian}"]
    if ext in ("flac", "m4a", "mp4", "alac"):
        fmt = "s16" if bits == 16 else "s32"
        args = ["-c:a", "flac", "-sample_fmt", fmt] if ext == "flac" else [
            "-c:a", "alac", "-sample_fmt", fmt + "p"]
        if bits == 24:
            args.extend(["-bits_per_raw_sample", "24"])
        return args
    return {
        "mp3": ["-c:a", "libmp3lame", "-b:a", "320k", "-write_id3v2", "1", "-id3v2_version", "3"],
        "opus": ["-c:a", "libopus"],
        "ogg": ["-c:a", "libvorbis"],
        "aac": ["-c:a", "aac", "-b:a", "256k"],
        "wma": ["-c:a", "wmav2", "-b:a", "192k"],
    }[ext]


def encode(tools: MediaTools, source: Path, pcm: Path, staged: Path, bits: int,
           has_video: bool, resample: int = 0) -> str | None:
    """Encode into the private job directory; return a warning on cover fallback."""
    ffmpeg = tools.encoder()
    if resample:
        converted = pcm.with_name("converted.wav")
        run_tool("ffmpeg resample", [ffmpeg, "-v", "error", "-filter_threads", "1", "-i", pcm, *soxr(resample),
                                     "-c:a", "pcm_s32le", converted])
        pcm.unlink()
        pcm = converted
    ext = staged.suffix[1:].lower()
    audio = _audio_args(ext, bits)
    warning = None
    if has_video and ext == "wav":
        # The WAV muxer accepts no video streams (including attached pictures).
        has_video = False
        warning = "WAV: exported without video/cover"
    for video in ((True, False) if has_video else (False,)):
        args: list[str | Path] = [ffmpeg, "-y", "-v", "error", "-filter_threads", "1", "-i", pcm, "-i", source,
                                  "-map", "0:a:0", "-map_metadata", "1", "-map_chapters", "1", *audio]
        if video:
            args.extend(["-map", "1:v?", "-c:v", "copy"])
            if ext in ("flac", "m4a", "mp4", "alac", "mp3"):
                args.extend(["-disposition:v", "attached_pic"])
        else:
            args.append("-vn")
        try:
            run_tool("ffmpeg export", [*args, staged])
            if not staged.stat().st_size:
                raise MediaError("ffmpeg produced an empty file")
            break
        except MediaError as exc:
            if not video:
                raise
            warning = f"exported without video/cover: {exc}"
    return warning


def publish(staged: Path, destination: Path) -> None:
    # Both operations fail atomically if another job took the name meanwhile.
    # The containing temporary directory removes the extra link on POSIX.
    if os.name == "nt":
        os.rename(staged, destination)
    else:
        os.link(staged, destination)

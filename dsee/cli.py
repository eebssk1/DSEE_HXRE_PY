"""Command-line frontend for the DSEE audio backend. No GUI startup side effects."""

import argparse
import io
import json
import sys
from dataclasses import asdict
from multiprocessing import freeze_support
from pathlib import Path

from .backend import (
    BITS,
    FACTORS,
    FILE_RATES,
    Advanced,
    Analysis,
    Backend,
    BatchProgress,
    MediaTools,
    Progress,
    Track,
    list_audio_files,
    process_batch,
)


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m dsee.cli", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, description in (("tools", "show resolved tools"), ("analyze", "probe without writing"),
                              ("process", "export one or more tracks")):
        cmd = commands.add_parser(name, help=description)
        cmd.add_argument("--app-dir", type=Path, help="portable root for automatic detection")
        cmd.add_argument("--ffmpeg", type=Path)
        cmd.add_argument("--ffprobe", type=Path)
        if name == "tools":
            continue
        cmd.add_argument("inputs", nargs="+", type=Path, help="files or non-recursive directories")
        cmd.add_argument("--up", type=int, choices=FACTORS, help="explicit factor (default: auto)")
        cmd.add_argument("--bits", type=int, choices=BITS, default=32)
        group = cmd.add_argument_group("advanced", "Any advanced option enables this mode (default codec: flac).")
        group.add_argument("--advanced", action="store_true")
        group.add_argument("--level", type=int, choices=range(8, 17), help="16 disables F76")
        group.add_argument("--no-heq", action="store_true", help="bypass HEQ on DSX paths")
        group.add_argument("--force-aac-table", action="store_true",
                           help="use the AAC level table for Vorbis instead of automatic selection; "
                                "--level still takes priority (no transcoding)")
        group.add_argument("--force-f80", type=int, choices=FACTORS, help="override --up; 1 disables F80")
        group.add_argument("--rate", type=int, choices=FILE_RATES, help="post-DSP file rate")
        group.add_argument("--codec", choices=("source", "pcm", "wav", "flac", "alac", "m4a"))
        if name == "process":
            cmd.add_argument("-o", "--output-dir", type=Path, required=True)
            cmd.add_argument("--slots", type=int, help="logical slot budget (1 runs in-process)")
            cmd.add_argument("--progress", action="store_true", help="write progress to stderr")
    args = parser.parse_args()
    if getattr(args, "slots", None) is not None and args.slots < 1:
        parser.error("--slots must be positive")
    return args


def _show(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, default=str, indent=2))


def _progress(event: Progress) -> None:
    if isinstance(event, BatchProgress):
        line = f"batch {event.finished}/{event.total} ({event.slots} slots)"
    else:
        line = f"[{event.index + 1}] {event.stage} {event.path.name} {event.error or ''}"
    print(f"{event.percent:3d}% {line}", file=sys.stderr, flush=True)


def _analysis(plan: Analysis) -> dict[str, object]:
    fields = asdict(plan)
    fields.pop("stamp")
    fields.update(processable=plan.processable, heq_only=plan.heq_only, slot_cost=plan.slot_cost,
                  display_level=plan.display_level, same_rate_repair=plan.same_rate_repair)
    return fields


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    args = _arguments()
    if args.ffmpeg:
        tools = MediaTools.configured(args.ffmpeg, args.ffprobe)
    else:
        tools = MediaTools.detect(args.app_dir)
        if args.ffprobe:
            tools = MediaTools.configured(tools.ffmpeg, args.ffprobe)
    if args.command == "tools":
        _show({**asdict(tools), "ffmpeg_ok": tools.ffmpeg_ok, "ffprobe_ok": tools.ffprobe_ok})
        return int(not (tools.ffmpeg_ok and tools.ffprobe_ok))
    backend = Backend(tools)
    advanced = None
    if args.advanced or args.level or args.force_f80 or args.no_heq or args.rate or args.codec or args.force_aac_table:
        advanced = Advanced(heq=not args.no_heq, f80=args.force_f80 or 0, level=args.level or 0,
                            force_aac_table=args.force_aac_table,
                            file_rate=args.rate or 0, file_bits=args.bits,
                            file_codec="" if args.codec == "source" else args.codec or "flac")
    paths = [p for item in args.inputs for p in (list_audio_files(item) if item.is_dir() else [item])]
    if not paths:
        raise ValueError("no audio inputs")
    tracks = [Track(path, args.up, output_bits=args.bits) for path in paths]
    if args.command == "analyze":
        rows = []
        for track in tracks:
            try:
                rows.append(_analysis(backend.analyze(track, advanced)))
            except (OSError, RuntimeError, ValueError) as exc:
                rows.append({"path": track.path, "processable": False, "error": str(exc)})
        _show(rows)
        return int(any(not row["processable"] for row in rows))
    result = process_batch(backend, tracks, args.output_dir, advanced=advanced, slots=args.slots,
                           on_progress=_progress if args.progress else None)
    _show({"ok": result.ok, "fail": result.fail, "slots": result.slots, "jobs": result.jobs,
           "peak_tracks": result.peak_tracks, "wall_secs": result.wall_secs, "outputs": result.outputs,
           "errors": result.errors,
           "warnings": [f"{item.report.plan.path}: {item.report.warning}" if item.report.plan.warning
                        else item.report.warning for item in result.items if item.report and item.report.warning],
           "vorbis": [{"path": item.report.plan.path, "table": item.report.plan.vorbis_table,
                       "level": item.report.plan.display_level} for item in result.items
                      if item.report and item.report.plan.vorbis_table]})
    return int(result.fail > 0)


if __name__ == "__main__":
    freeze_support()
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(str(error))

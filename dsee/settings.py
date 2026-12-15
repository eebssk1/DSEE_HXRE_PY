"""Desktop preferences and bounded, human-readable diagnostics. No Tk dependency."""

import json
import locale
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .backend import BITS, FILE_RATES, Advanced

COLORS = ("system", "black", "white", "red", "orange", "yellow", "green", "blue", "purple")
CODECS = ("pcm", "flac", "alac")
RATES = (0, *FILE_RATES)


def config_dir() -> Path:
    base = os.environ.get("APPDATA" if os.name == "nt" else "XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "DSEE_HX_RE"


def system_language() -> str:
    try:
        if os.name == "nt":
            import ctypes

            return "zh" if ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF == 4 else "en"
        return "zh" if (locale.getlocale()[0] or "").lower().startswith("zh") else "en"
    except (OSError, ValueError, AttributeError):
        return "en"


def initial_dir(*paths: str) -> str:
    for name in (*paths, str(Path.home() / "Desktop")):
        if name:
            path = Path(name)
            if path.is_dir():
                return str(path)
            if path.is_absolute() and path.parent.is_dir():
                return str(path.parent)
    return str(Path.home())


@dataclass
class Settings:
    language: str = field(default_factory=system_language)
    theme: str = "dark"
    color: str = "black"
    ffmpeg: str = ""
    ffprobe: str = ""
    detected: bool = False
    detected_root: str = ""  # Only automatic choices follow a relocated app.
    advanced: bool = False
    heq: bool = True
    rate: int = 0
    bits: int = 32
    codec: str = "flac"
    add_dir: str = ""
    out_dir: str = ""
    last_ffmpeg: str = ""
    last_ffprobe: str = ""
    force_aac_table: bool = False

    def options(self) -> Advanced | None:
        if not self.advanced:
            return None
        return Advanced(heq=self.heq, file_rate=self.rate, file_bits=self.bits, file_codec=self.codec,
                        force_aac_table=self.force_aac_table)

    def set_color(self, color: str) -> None:
        self.color = color
        if color in ("black", "white"):
            self.theme = "dark" if color == "black" else "light"

    @classmethod
    def load(cls, directory: Path) -> "Settings":
        settings = cls()
        try:
            data = json.loads((directory / "settings.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return settings
        if not isinstance(data, dict):
            return settings
        choices = {
            "language": ("zh", "en"),
            "theme": ("light", "dark"),
            "color": COLORS,
            "rate": RATES,
            "bits": BITS,
            "codec": CODECS,
        }
        for key, default in asdict(settings).items():
            value = data.get(key)
            if type(value) is not type(default) or (key in choices and value not in choices[key]):
                continue
            if isinstance(value, str) and ("\0" in value or not value.isprintable()):
                continue
            setattr(settings, key, value)
        settings.set_color(settings.color)
        settings.detected |= bool(settings.ffmpeg.strip() or settings.ffprobe.strip())
        return settings

    def save(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory, mode="w", encoding="utf-8", delete_on_close=False) as f:
            json.dump(asdict(self), f, ensure_ascii=False, indent=2)
            f.close()  # Windows needs a closed file before replacement.
            Path(f.name).replace(directory / "settings.json")


class DebugLog:
    """Single writer (Tk thread). Only export on explicit user request."""

    limit = 8 * 1024 * 1024

    def __init__(self, directory: Path):
        self.path = directory / "dsee-hx-debug.log"
        self.error = ""

    def write(self, event: str, **fields: object) -> None:
        stamp = datetime.now(UTC).isoformat(timespec="milliseconds")
        detail = " ".join(
            f"{k}={json.dumps(v, ensure_ascii=False, default=str)}" for k, v in fields.items() if v is not None
        )
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size > self.limit:
                # Discard the first partial line, even if the split was inside a UTF-8 character.
                with self.path.open("rb") as f:
                    f.seek(-(self.limit // 2), os.SEEK_END)
                    f.readline()
                    tail = f.read()
                self.path.write_bytes(b"==== log rotated ====\n" + tail)
            with self.path.open("a", encoding="utf-8", errors="backslashreplace") as f:
                f.write(f"{stamp}|ui|{event}|{detail}\n")
            self.error = ""
        except OSError as exc:
            self.error = str(exc)

    def read(self) -> str:
        return self.path.read_text(encoding="utf-8", errors="replace")

    def export(self, dest: Path) -> None:
        content = self.read()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        self.write("export", path=dest)

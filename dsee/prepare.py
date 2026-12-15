"""Queue policy and per-backend, single-consumer session cache."""

from collections import OrderedDict
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from time import perf_counter

from .dsp import DspError, Overrides, Session
from .media import MediaInfo, MediaTools, probe

FILE_RATES = (44100, 48000, 88200, 96000, 176400, 192000)
BITS = (16, 24, 32)
FACTORS = (1, 2, 4)


@dataclass(frozen=True)
class Track:
    path: Path | str
    up_factor: int | None = None  # None = automatic, 1 = same work rate
    level: int = 0  # disabled unless advanced mode is active
    output_bits: int = 32


@dataclass(frozen=True)
class Advanced:
    """Omit this object for normal mode. Nonzero level/F80 override the whole queue."""

    heq: bool = True
    f80: int = 0
    level: int = 0
    file_rate: int = 0
    file_bits: int = 32  # 0 follows Track.output_bits
    file_codec: str = "flac"  # empty follows the source
    force_aac_table: bool = False

    def __post_init__(self) -> None:
        if self.file_rate and self.file_rate not in FILE_RATES:
            raise ValueError(f"unsupported file rate: {self.file_rate}")
        if self.file_bits and self.file_bits not in BITS:
            raise ValueError(f"unsupported file bits: {self.file_bits}")
        if self.file_codec not in ("", "pcm", "wav", "flac", "alac", "m4a"):
            raise ValueError(f"unsupported file codec: {self.file_codec}")
        if self.f80 and self.f80 not in FACTORS:
            raise ValueError(f"unsupported F80 factor: {self.f80}")


def output_rate_for_up(rate: int, factor: int) -> int:
    base = 44100 if rate % 4000 else 48000
    if factor == 1:
        return base if rate <= 48000 else rate
    if rate in (base * 2, base * 4):
        return base * 4
    return base * factor


def file_stamp(path: Path) -> tuple[int, ...]:
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@dataclass(frozen=True)
class Analysis:
    path: Path
    stamp: tuple[int, ...]
    info: MediaInfo
    output_rate: int  # device rate requested from open_source
    output_bits: int
    up_factor: int
    allowed_ups: tuple[int, ...]
    overrides: Overrides
    enable: bool = True
    level: int = 16
    mode: int = 0
    f76: bool = False
    f80: bool = False
    active: bool = False
    work_rate: int = 0  # cfg.src, after InputFsconv
    dsp_rate: int = 0  # cfg.dst, before optional file resampling
    error: str | None = None
    vorbis_table: str | None = None
    warning: str | None = None

    @property
    def processable(self) -> bool:
        return self.error is None

    @property
    def heq_only(self) -> bool:
        return self.processable and not self.active

    @property
    def same_rate_repair(self) -> bool:
        return self.processable and (self.up_factor == 1 or (self.f76 and not self.f80))

    @property
    def slot_cost(self) -> int:
        return 2 if self.f80 else 1

    @property
    def display_level(self) -> int:
        return self.overrides.level or (self.level if self.f76 else 16)

    def open_session(self) -> Session:
        if self.error:
            raise DspError(self.error)
        return Session(self.info.facts, self.output_rate, self.output_bits, self.enable, overrides=self.overrides)

    def with_session(self, session: Session) -> "Analysis":
        cfg = session.cfg
        warning = None
        if session.vorbis_table == "aac-fallback":
            f = self.info.facts
            rate = f"{f.bit_rate} bit/s" if f.bit_rate and not f.bit_rate_from_container else "unknown bitrate"
            warning = (f"Vorbis: {rate}, {f.rate} Hz, {f.channels} ch outside tested table; "
                       "using AAC level table")
        return replace(self, level=session.level, mode=session.source.mode, f76=bool(cfg.f76),
                       f80=bool(cfg.f80), active=bool(cfg.active), work_rate=cfg.src, dsp_rate=cfg.dst,
                       vorbis_table=session.vorbis_table, warning=warning)


def _analyze(track: Track, advanced: Advanced | None, info: MediaInfo,
             stamp: tuple[int, ...]) -> tuple[Analysis, Session | None]:
    rate = info.facts.rate
    bits = (advanced and advanced.file_bits) or track.output_bits
    force = advanced.f80 if advanced else 0
    level = (advanced.level or track.level) if advanced else 0
    if level and level not in range(8, 17):
        raise ValueError(f"unsupported level: {level}")
    if bits not in BITS:
        raise ValueError(f"unsupported output bits: {bits}")
    if track.up_factor is not None and track.up_factor not in FACTORS:
        raise ValueError(f"unsupported factor: {track.up_factor}")
    options = Overrides(level, force, advanced.heq if advanced else True,
                        force_aac_table=bool(advanced and advanced.force_aac_table))
    # Different factors can resolve to the same device rate on hi-res content.
    probed: dict[int, tuple[bool, bool]] = {}
    allowed = []
    reason = "DSEE HX inactive for these parameters"
    for factor in (4, 2, 1):
        out = output_rate_for_up(rate, factor)
        if out not in probed:
            try:
                cfg = Session(info.facts, out, bits, overrides=options).cfg
                probed[out] = bool(cfg.active and cfg.f80), bool(cfg.active and cfg.f76 and not cfg.f80)
            except DspError as exc:
                reason = str(exc)
                probed[out] = False, False
        if factor > 1 and probed[out][0]:
            allowed.append(factor)
    same = output_rate_for_up(rate, 1)
    chosen = force or track.up_factor
    inactive = False
    if not chosen:
        chosen = 1 if rate > 48000 else max(allowed, default=1)
        inactive = rate <= 48000 and not allowed and not probed[same][1]
    if force:
        allowed = [] if force == 1 else [force]
    plan = Analysis(Path(track.path).absolute(), stamp, info, output_rate_for_up(rate, chosen),
                    bits, chosen, tuple(sorted(allowed)), replace(options, f80=chosen))
    if inactive:
        return replace(plan, error=reason), None
    try:
        session = plan.open_session()
    except DspError as exc:
        return replace(plan, error=str(exc)), None
    return plan.with_session(session), session


@dataclass
class Prepared:
    plan: Analysis
    session: Session | None = None
    probe_s: float = 0.0
    open_s: float = 0.0


class Backend:
    """One tool snapshot per queue. Replace the backend when tool paths change."""

    def __init__(self, tools: MediaTools | None = None):
        self._tools = tools or MediaTools.detect()
        self._cache: OrderedDict[Path, tuple[Track, Advanced | None, Prepared]] = OrderedDict()
        self._lock = Lock()

    @property
    def tools(self) -> MediaTools:
        return self._tools

    def drop(self, path: Path | str) -> None:
        with self._lock:
            self._cache.pop(Path(path).absolute(), None)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    def analyze(self, track: Track, advanced: Advanced | None = None) -> Analysis:
        return self._prepare(track, advanced, take=False).plan

    def take(self, track: Track, advanced: Advanced | None = None) -> Prepared:
        """Transfer sole session ownership; a repeat may need to reopen from the plan."""
        return self._prepare(track, advanced, take=True)

    def _prepare(self, track: Track, advanced: Advanced | None, *, take: bool) -> Prepared:
        path = Path(track.path).absolute()
        # Serialize cache mutation with probe/open, never with decode or DSP.
        with self._lock:
            stamp = file_stamp(path)
            cached = self._cache.get(path)
            probe_s = open_s = 0.0
            if cached and cached[2].plan.stamp == stamp:
                info = cached[2].plan.info
            else:
                cached = None
                start = perf_counter()
                info = probe(path, self.tools)
                probe_s = perf_counter() - start
            if cached and cached[:2] == (track, advanced):
                prepared = cached[2]
            else:
                start = perf_counter()
                prepared = Prepared(*_analyze(track, advanced, info, stamp))
                open_s = perf_counter() - start
                self._cache[path] = track, advanced, prepared
            self._cache.move_to_end(path)
            if len(self._cache) > 128:
                self._cache.popitem(last=False)
            session = None
            if take:
                session, prepared.session = prepared.session, None
            return Prepared(prepared.plan, session, probe_s, open_s)

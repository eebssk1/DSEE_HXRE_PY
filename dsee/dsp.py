"""Stateful stereo S32LE -> packed integer PCM. No decoding or file I/O."""

import ctypes as ct
import struct
from dataclasses import dataclass
from threading import Lock

from ._ffi import Config, Facts, NativeUnavailable, Source, library

__all__ = ["DspError", "MediaFacts", "NativeUnavailable", "Overrides", "Session", "available"]

# The C setters are process globals, not fields in the state block. Opening
# consumes level/F80; processing reads HEQ on every hop. CDLL releases the GIL.
_open_lock = Lock()
_dsx_lock = Lock()


def available() -> bool:
    """Check loading, symbols and ABI, not whether the CPU supports the build ISA."""
    try:
        library()
    except NativeUnavailable:
        return False
    return True


class DspError(RuntimeError):
    def __init__(self, stage: str, rc: int | None = None):
        self.stage = stage
        self.rc = rc
        super().__init__(stage if rc is None else f"{stage} rc={rc}")


def _check(stage: str, rc: int) -> None:
    if rc:
        raise DspError(stage, rc)


@dataclass(frozen=True)
class MediaFacts:
    rate: int
    channels: int
    bits: int
    bit_rate: int  # bit/s, not kb/s; 0 when unknown
    codec_name: str
    path_has_cbr: bool = False
    bit_rate_from_container: bool = False


@dataclass(frozen=True)
class Overrides:
    level: int = 0  # auto, 8..15 force F76, 16 disables F76
    f80: int = 0  # auto, 1 disables, 2/4 are hints, not output rates
    heq: bool = True  # only consulted on the DSX path, as in process_file
    force_aac_table: bool = False  # Vorbis auto-level only


_DEFAULTS = Overrides()


def _vorbis_level(facts: MediaFacts, overrides: Overrides) -> tuple[str, int]:
    if overrides.level:
        return "manual", 0
    if overrides.force_aac_table:
        return "aac-forced", 0
    # Bound interpolation by the observed q0..10 stream hints (bit/s), not the
    # file average. Fractional quality settings need not report a standard rate.
    bps = facts.bit_rate
    if (facts.channels != 2 or facts.rate not in (44100, 48000)
            or facts.bit_rate_from_container or not 64_000 <= bps <= 499_821):
        return "aac-fallback", 0
    # Fractional-quality 2x tests favoured switching one 4 kb/s step before
    # the nearest-neighbour midpoints (152 and 248), retaining all 21 anchors.
    level = 14 if bps >= 244_000 else 13 if bps >= 148_000 else 11
    # Source.sb is an explicit level, so pick_level skips its automatic 48 kHz adjustment.
    return "vorbis", level - int(facts.rate == 48000)


class Session:
    """Single-use, single-consumer stream. Open a fresh session for each track.

    Decode at cfg.src, always two interleaved channels, even for mono sources.
    Write at cfg.dst, not necessarily the requested output rate. Counts n_in,
    n_out and samples_out include both channels; rs_in/rs_out count frames.
    """

    def __init__(self, facts: MediaFacts, output_rate: int, output_bits: int | str,
                 enable: bool = True, *, overrides: Overrides = _DEFAULTS):
        bits = str(output_bits).strip()
        if bits not in ("16", "24", "32"):
            raise ValueError(f"unsupported output bits: {output_bits}")
        for value in (facts.rate, facts.channels, facts.bits, facts.bit_rate, output_rate):
            if not isinstance(value, int) or not 0 <= value <= 0x7fffffff:
                raise ValueError(f"invalid media integer: {value!r}")
        if overrides.level not in (0, *range(8, 17)) or overrides.f80 not in (0, 1, 2, 4):
            raise ValueError("invalid DSP override")
        # open_source applies forced flags *after* choosing its work layout.
        # At the family's maximum rate that is a 512 -> 512 HEQ layout,
        # not a DSX upsampler or F76 work block. Do not enter native DSX.
        if facts.rate in (176400, 192000) and (overrides.f80 > 1 or 8 <= overrides.level < 16):
            raise DspError(f"{facts.rate} Hz: use 1× and Auto/16 (HEQ only); forced DSX unsupported")
        self._bits = int(bits)
        self._overrides = overrides
        self._lib = lib = library()
        codec = facts.codec_name.lower()
        self.vorbis_table: str | None = None
        # Reuse the native AAC filter slot only. The decoder and MediaFacts keep
        # the original codec; no transcoding, global table edits or ABI changes.
        media = Facts(facts.rate, facts.channels, facts.bits, facts.bit_rate,
                      b"aac" if codec == "vorbis" else codec.encode()[:63], int(facts.path_has_cbr))
        self._source = Source()
        _check("fill_source", lib.dsee_fill_source(media, output_rate, self._bits,
                                                    int(enable), self._source))
        if codec == "vorbis" and enable:
            self.vorbis_table, self._source.sb = _vorbis_level(facts, overrides)
        size = lib.dsee_mem_size()
        self._mem = (ct.c_uint8 * size)()
        self._cfg = cfg = Config()
        with _open_lock:
            try:
                lib.dsee_set_level_override(overrides.level)
                lib.dsee_set_f80_override(overrides.f80)
                _check("open_source", lib.dsee_open_source(self._mem, size, self._source, cfg))
            finally:
                lib.dsee_set_level_override(0)
                lib.dsee_set_f80_override(0)
        self.level = struct.unpack_from("<i", self._mem, 4 + 15 * 4)[0]
        self._delay = (ct.c_int * 7)()
        _check("heq_delays", lib.dsee_heq_delays(cfg.src, self._delay))
        gain = ct.c_float()
        heq_bits = facts.bits if facts.bits in (8, 16, 20, 24, 32) else 16
        _check("heq_gain", lib.dsee_heq_gain(heq_bits, gain))
        self._gain = gain.value
        ring = ct.c_float * (1589 * 2)
        history = ct.c_float * 42
        self._ring0, self._ring1 = ring(), ring()
        self._hist0, self._hist1 = history(), history()
        self._lag, self._hidx = ct.c_int(), ct.c_int()
        if not 0 < cfg.rs_in <= cfg.rs_out <= 512:
            raise DspError("invalid hop dimensions")
        if cfg.f80 and cfg.rs_in == cfg.rs_out:
            raise DspError("F80 requires a higher DSP output rate")
        self.decode_rate = cfg.src if cfg.src != facts.rate else None
        self.slot_cost = 2 if cfg.f80 else 1
        self._pending = bytearray()
        # Forcing F80 off while requesting upsampling violates the Rust debug
        # assertion n_in == n_out for HEQ-only. Release builds still emit n_out
        # samples, reusing an initially zeroed Q31 chunk (including stale data
        # on the final short chunk). Preserve that behavior only for this case.
        self._wide_heq = None
        if self.heq_only and self.n_in != self.n_out:
            self._wide_heq = (ct.c_int32 * (self.hop_chunk * self.n_out))()
        self.hops = 0
        self.discarded_bytes = 0
        self.finished = False
        self.error: DspError | None = None

    # Return snapshots: changing an exposed structure must never change buffer
    # dimensions passed to C while it still holds the original configuration.
    @property
    def cfg(self) -> Config:
        return Config.from_buffer_copy(self._cfg)

    @property
    def source(self) -> Source:
        return Source.from_buffer_copy(self._source)

    @property
    def heq_only(self) -> bool:
        return not (self._cfg.f76 or self._cfg.f80)

    @property
    def n_in(self) -> int:
        return self._cfg.rs_in * 2

    @property
    def n_out(self) -> int:
        return self._cfg.rs_out * 2

    @property
    def hop_chunk(self) -> int:
        return max(256, self._cfg.src // self._cfg.rs_in // 2)

    @property
    def samples_out(self) -> int:
        return self.hops * self.n_out

    def _ensure_open(self) -> None:
        if self.error:
            raise self.error
        if self.finished:
            raise DspError("session already finished")

    def feed(self, data: bytes | bytearray | memoryview) -> bytes:
        """Accept arbitrary byte splits. Always append finish() at EOF.

        Prefer reads of hop_chunk * n_in * 4 bytes to amortize FFI overhead.
        The returned bytes are owned by the caller and contain no WAV header.
        """
        self._ensure_open()
        self._pending.extend(memoryview(data).cast("B"))
        return self._drain(final=False)

    def _drain(self, *, final: bool) -> bytes:
        stride = self.n_in * 4
        count = len(self._pending) // stride
        if self._wide_heq is not None and not final:
            count -= count % self.hop_chunk
        result = bytearray()
        offset = 0
        try:
            while count:
                take = min(self.hop_chunk, count)
                result.extend(self._block(offset, take))
                offset += take * stride
                self.hops += take
                count -= take
        except DspError as exc:
            self.error = exc
            raise
        del self._pending[:offset]
        return bytes(result)

    def _block(self, offset: int, hops: int) -> bytes:
        lib = self._lib
        pcm = (ct.c_int32 * (hops * self.n_in)).from_buffer_copy(self._pending, offset)
        state = (self._ring0, self._ring1, self._hist0, self._hist1,
                 self._lag, self._hidx, self._delay, self._gain, pcm)
        count = hops * self.n_out
        floats = q31 = None
        if self.heq_only:
            # dsee_heq is a continuous frame loop; lag/hidx do not reset at
            # hop boundaries. One call for the whole chunk preserves all bits.
            q31 = self._wide_heq if self._wide_heq is not None else (ct.c_int32 * count)()
            lib.dsee_heq(*state, q31, hops * self._cfg.rs_in)
            if self._bits == 32:
                return bytes(q31)[:count * 4]
        else:
            floats = (ct.c_float * count)()
            with _dsx_lock:
                try:
                    lib.dsee_set_heq_enabled(int(self._overrides.heq))
                    _check("process_i32", lib.dsee_process_i32(
                        self._mem, *state, hops, self.n_in, self.n_out,
                        self._cfg.rs_in, self._cfg.rs_out, floats))
                finally:
                    lib.dsee_set_heq_enabled(1)
        packed = (ct.c_uint8 * (count * (self._bits // 8)))()
        _check("pack_pcm", lib.dsee_pack_pcm(floats, q31, count, self._bits, packed))
        return bytes(packed)

    def finish(self) -> bytes:
        """Return remaining output PCM. Discard a partial input hop without padding."""
        self._ensure_open()
        output = self._drain(final=True)
        self.discarded_bytes = len(self._pending)
        self._pending.clear()
        self.finished = True
        if not self.hops:
            self.error = DspError("input too short for one hop")
            raise self.error
        return output

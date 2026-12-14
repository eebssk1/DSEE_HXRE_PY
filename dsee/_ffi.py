"""Private C ABI. Only bind the kernel functions used by the Python port."""

import ctypes as ct
import os
import sys
from functools import cache
from pathlib import Path


class Facts(ct.Structure):
    _fields_ = [
        ("rate", ct.c_int), ("channels", ct.c_int), ("bits", ct.c_int),
        ("bit_rate", ct.c_int), ("codec_name", ct.c_char * 64), ("path_has_cbr", ct.c_int),
    ]


class Source(ct.Structure):
    _fields_ = [(name, ct.c_int) for name in (
        "mode", "channels", "codec", "input_fs", "output_fs", "input_bits", "output_bits",
        "vbr", "abr", "sb", "head", "dcr", "gain", "offset",
    )]


class Config(ct.Structure):
    _fields_ = [(name, ct.c_int) for name in (
        "f76", "f80", "upmode", "src", "dst", "step_src", "step_dst", "n12", "f18992",
        "nblk", "off_up", "off_low", "channels", "nch_gate", "st1", "active", "rs_in",
        "rs_out", "rate",
    )] + [(name, ct.c_float) for name in ("gain_a", "gain_b", "gain_c", "gain_e")]


class NativeUnavailable(RuntimeError):
    """Missing, unsupported or incompatible DSP library."""


@cache
def library() -> ct.CDLL:
    if sys.platform not in ("win32", "linux") or ct.sizeof(ct.c_void_p) != 8:
        raise NativeUnavailable("DSEE requires Windows/Linux x64")
    if (ct.sizeof(Facts), ct.sizeof(Source), ct.sizeof(Config)) != (84, 56, 92):
        raise NativeUnavailable("incompatible ctypes structure sizes")
    name = "dsee_kern.dll" if sys.platform == "win32" else "libdsee_kern.so"
    path = Path(__file__).resolve().parent / "_native" / name
    integer = ct.c_int
    ip = ct.POINTER(integer)
    fp = ct.POINTER(ct.c_float)
    bp = ct.POINTER(ct.c_uint8)
    pcm = ct.POINTER(ct.c_int32)
    state = [fp, fp, fp, fp, ip, ip, ip, ct.c_double, pcm]
    signatures = {
        "dsee_mem_size": (integer, []),
        "dsee_mode": (integer, [integer] * 3),
        "dsee_fill_source": (integer, [ct.POINTER(Facts), integer, integer, integer, ct.POINTER(Source)]),
        "dsee_open_source": (integer, [bp, integer, ct.POINTER(Source), ct.POINTER(Config)]),
        "dsee_heq_delays": (integer, [integer, ip]),
        "dsee_heq_gain": (integer, [integer, fp]),
        "dsee_heq": (None, [*state, pcm, integer]),
        "dsee_process_i32": (integer, [bp, *state, integer, integer, integer, integer, integer, fp]),
        "dsee_set_level_override": (None, [integer]),
        "dsee_set_f80_override": (None, [integer]),
        "dsee_set_heq_enabled": (None, [integer]),
        "dsee_pack_pcm": (integer, [fp, pcm, ct.c_size_t, integer, bp]),
    }
    try:
        # libgomp reads its environment when the library is loaded, not when
        # the first batch starts. Respect explicit host settings.
        os.environ.setdefault("OMP_NUM_THREADS", "2")
        dll = ct.CDLL(str(path))
        for symbol, (result, arguments) in signatures.items():
            function = getattr(dll, symbol)
            function.restype = result
            function.argtypes = arguments
    except (OSError, AttributeError) as exc:
        raise NativeUnavailable(f"cannot load {path}: {exc}") from exc
    # The level offset and HEQ buffer sizes are specific to this vendored ABI.
    if dll.dsee_mem_size() != 144768:
        raise NativeUnavailable(f"unexpected DSP state size: {path}")
    return dll

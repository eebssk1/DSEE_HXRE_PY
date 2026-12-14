"""Build only the vendored DSP kernel and PCM packer, without Python headers."""

import argparse
import shlex
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "dsee" / "_native"
INCLUDES = (
    "kern/include", "kern/common", "kern/common/ext80", "kern/open/codebook",
    "kern/dsx", "kern/dsx/band", "kern/dsx/upsample", "config/include", "config/probe",
)


def build(target: str, compiler: str | None = None) -> None:
    windows = target == "windows"
    cc = compiler or ("x86_64-w64-mingw32-gcc" if windows else "gcc")
    name = "dsee_kern.dll" if windows else "libdsee_kern.so"
    # Match crates/dsee-kern/build.rs. Do not enable fast-math or C LTO.
    flags = ["-std=c11", "-O3", "-ffp-contract=off", "-fopenmp", "-mavx", "-mfma",
             "-DDSEE_BUILDING=1", "-shared"]
    if windows:
        # MinGW auto-selects a preferred base from the (random) output path.
        # Fix the PE header only; keep relocations and runtime ASLR enabled.
        flags += ["-static", "-static-libgcc", "-s", "-Wl,--no-insert-timestamp",
                  "-Wl,--image-base,0x180000000,--dynamicbase"]
    else:
        # The upstream C files also use __declspec directly, outside the public header.
        flags += ["-fPIC", "-fvisibility=hidden", '-D__declspec(x)=__attribute__((visibility("default")))']
    flags.extend(f"-Inative/{path}" for path in INCLUDES)
    sources = sorted(str(p.relative_to(ROOT)) for tree in ("kern", "config")
                     for p in (ROOT / "native" / tree).rglob("*.c"))
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=OUTPUT) as scratch:
        artifact = Path(scratch) / name
        command = [cc, *flags, *sources, "native/pcm_pack.c", "-o", str(artifact)]
        if not windows:
            # Some GCC distributions ship only a non-PIC libgomp.a. Resolve
            # OpenMP from the Linux runtime before GCC's implicit -lgomp.
            command.extend(["-Wl,-z,defs", "-l:libgomp.so.1", "-lm"])
        print(shlex.join(command), flush=True)
        subprocess.run(command, cwd=ROOT, check=True)
        artifact.replace(OUTPUT / name)
    print(OUTPUT / name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=("windows", "linux"))
    parser.add_argument("--cc", help="GCC driver for this target (Windows requires UCRT)")
    args = parser.parse_args()
    build(args.target, args.cc)

#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
# Copyright (C) 2026 Drew Robinson
"""Build CLEANSWEEP: build/cleansweep.bin (the app), build/loader/ota.bin (felucca-bsp's update loader) and
build/cleansweep.fwsc (the package any FM-1 installer takes).

  uv run tools/build.py [--release X.Y.Z]

--release X.Y.Z gives the package the identity FM-1_257NNN, NNN being X.Y.Z's number in RELEASES (dev builds
FM-1_257000).

Every tool runs in the build image (build-image in tools/toolchain.lock, github.com/ocean/fm1-firmware-build-image's
:llvm, pinned by its multi-architecture digest): Julius Vitkauskas's pi32v2-llvm (clang, ld.lld, llvm-objcopy,
llvm-objdump), natively on x86-64 and arm64, as you, with no network. The image also carries the three files of JieLi's
AC79 SDK (Apache-2.0) that fm1pkg.py puts in the package, so nothing is fetched from JieLi or Gitee. Docker must be
running. CLEANSWEEP_BUILD_IMAGE names another image (a local build of it, or the old pin, for
tools/build_image_update.sh). The loader build and its wrapping follow fm1-base's tools/build.py (Charles Vestal,
MPL-2.0).
"""
import argparse
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BSP = ROOT / "bsp"
OUT = ROOT / "build"
GEN = OUT / "gen"
LDR = OUT / "loader"
sys.path.insert(0, str(ROOT / "tools"))
import lz4blk  # noqa: E402

APP_XIP = 0x02000120                # app.bin offset 0 in the XIP map; the SPL jumps here
APP_SLOT = 0x8DFBC                  # the app area, 0x4000..0x93000, less the package's own parts (fm1pkg.py)
LOADER_LOAD = 0x01C0A800
LOADER_NAME = b"usb_hid_ota.bin"    # the file name the SPL looks for
CFLAGS = ["-Os", "-ffunction-sections", "-fno-builtin", "-Wall", "-Werror", "-Wno-unused-function"]
INC = ["-Ibuild/bsp/chip", "-Ibsp/chip", "-Ibsp/boards/fm1", "-Ibuild/gen"]   # the patched copies first
PATCHES = ROOT / "patches"          # CLEANSWEEP's changes to felucca-bsp, applied to copies (patch_bsp)
NAME = "cleansweep"
# Each release's number, the NNN of its identity FM-1_257NNN: a new version gets the next one, in the commit that's
# tagged (tools/release.sh). Never reuse or change a published one: installers tell builds apart by it.
RELEASES = {"1.0.0": 1}


def lock(name):
    for line in (ROOT / "tools" / "toolchain.lock").read_text().splitlines():
        f = line.split()
        if f and f[0] == name:
            return f
    raise SystemExit(f"build: no {name} in tools/toolchain.lock")


# Every container runs as you, with no network, no capabilities, a read-only root and a scratch /tmp.
HARDEN = ["--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "64",
          "--read-only", "--tmpfs", "/tmp", "--user", f"{os.getuid()}:{os.getgid()}"]


def image():
    """the build image, by its multi-architecture index digest (so each machine runs its own architecture)"""
    if os.environ.get("CLEANSWEEP_BUILD_IMAGE"):
        return os.environ["CLEANSWEEP_BUILD_IMAGE"]
    f = lock("build-image")
    return f"{f[4]}@sha256:{f[3]}"


def image_sdk():
    """the SDK's three package files, copied out of the build image into build/ac79-sdk (it has no shell to cat them)"""
    sdk = OUT / "ac79-sdk"
    shutil.rmtree(sdk, ignore_errors=True)
    name = f"cleansweep-sdk-{os.getpid()}"
    subprocess.run(["docker", "create", "--name", name, *HARDEN, image(), "/opt/pi32v2-llvm/bin/clang"],
                   check=True, capture_output=True)
    try:
        subprocess.run(["docker", "cp", f"{name}:/opt/ac79-sdk", sdk], check=True, capture_output=True)
    finally:
        subprocess.run(["docker", "rm", name], check=True, capture_output=True)
    return sdk


def tc(tool, *args):
    """run one of the image's tools (/opt/pi32v2-llvm/bin) with cwd ROOT, read-only but for build/; Path arguments
    relative to ROOT. "cc" is clang for pi32v2"""
    rel = [str(Path(a).resolve().relative_to(ROOT)) if isinstance(a, Path) else a for a in args]
    if tool == "cc":
        tool, rel = "clang", ["-target", "pi32v2", *rel]
    cmd = ["docker", "run", "--rm", *HARDEN, "-v", f"{ROOT}:/work:ro", "-v", f"{OUT}:/work/build", "-w", "/work",
           image(), f"/opt/pi32v2-llvm/bin/{tool}", *rel]
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    if r.returncode:
        sys.stderr.write(r.stdout + r.stderr)
        raise SystemExit(f"build: {tool} failed")
    if r.stderr.strip():
        sys.stderr.write(r.stderr)
    return r.stdout


def crc16(d, c=0):
    for b in d:
        c ^= b << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) if c & 0x8000 else c << 1
        c &= 0xFFFF
    return c


def ldr_head(dcrc, a, b, attr, name):
    body = struct.pack("<HIIBBH16s", dcrc, a, b, attr, 0, 0, name)
    return struct.pack("<H", crc16(body)) + body


def ldr_wrap(image):
    """ota.bin = outer JLFS head (32 B) + inner head (32 B, load address) +
    blocks [clen u32][dlen u32][LZ4 block], dlen 4096 except the last"""
    blocks = bytearray()
    for i in range(0, len(image), 4096):
        raw = image[i:i + 4096]
        c = lz4blk.compress(raw)
        if len(c) > 4096 or lz4blk.decompress(c) != raw:
            raise SystemExit(f"loader: block {i // 4096} does not compress below 4096 B")
        blocks += struct.pack("<II", len(c), len(raw)) + c
    inner = ldr_head(crc16(image), len(image), LOADER_LOAD, 0, LOADER_NAME)
    body = inner + bytes(blocks)
    return ldr_head(crc16(body), 0x20, len(body), 0x41, LOADER_NAME) + body


def build_loader():
    LDR.mkdir(parents=True, exist_ok=True)
    src = BSP / "loader"
    tc("cc", "-c", src / "crt0_ldr.S", "-o", LDR / "crt0_ldr.o")
    shutil.copy(src / "loader.c", OUT / "bsp" / "loader")   # beside the patched ldr_screen.c, which it includes
    tc("cc", *CFLAGS, "-Ibsp/loader", "-Ifirmware", *INC, "-c", OUT / "bsp" / "loader" / "loader.c", "-o", LDR / "loader.o")
    elf = LDR / "loader.elf"
    tc("ld.lld", "--gc-sections", "-e", "_start", "-T", src / "loader.ld",
       LDR / "crt0_ldr.o", LDR / "loader.o", "-o", elf)
    tc("llvm-objcopy", "-O", "binary", "-j", ".text", elf, LDR / "loader.bin")
    for ln in tc("llvm-objdump", "-h", elf).splitlines():   # the loader rewrites the flash: all of it in RAM
        p = ln.split()
        if len(p) > 4 and p[1].startswith(".") and int(p[3], 16) >= 0x02000000 and int(p[2], 16):
            raise SystemExit(f"loader: section {p[1]} at {p[3]} is outside RAM")
    image = (LDR / "loader.bin").read_bytes()
    if not image or len(image) > 0x14000:
        raise SystemExit("loader: image empty or too big")
    ota = ldr_wrap(image)
    (LDR / "ota.bin").write_bytes(ota)
    return ota


def patch_bsp():
    """felucca-bsp's files with patches/*.patch applied, as copies in build/bsp/ (the submodule stays as published)"""
    out = OUT / "bsp"
    for patch in sorted(PATCHES.glob("*.patch")):
        for f in re.findall(r"^\+\+\+ b/(\S+)$", patch.read_text(), re.M):
            (out / f).parent.mkdir(parents=True, exist_ok=True)
            (out / f).write_bytes((BSP / f).read_bytes())
        subprocess.run(["git", "apply", f"--directory={out.relative_to(ROOT)}", patch], cwd=ROOT, check=True)


def build_app(product):
    o = OUT / "app"
    o.mkdir(parents=True, exist_ok=True)
    objs = []
    for s in ("crt0.S", "fm1_vec.S", "fm1_isr.S"):
        tc("cc", "-c", BSP / "chip" / s, "-o", o / (s[:-2] + ".o"))
        objs.append(o / (s[:-2] + ".o"))
    tc("cc", *CFLAGS, *INC, f'-DFELUCCA_ID="{product}"', "-c", ROOT / "firmware" / "cleansweep.c",
       "-o", o / "cleansweep.o")
    elf = o / f"{NAME}.elf"
    tc("ld.lld", "-T", ROOT / "firmware" / "app.ld", *objs, o / "cleansweep.o", "-o", elf)
    for sec, f in ((".text", "text.bin"), (".data", "data.bin"), (".ram_text", "rt.bin")):
        tc("llvm-objcopy", "-O", "binary", "-j", sec, elf, o / f)
    syms = tc("llvm-objdump", "-t", elf)

    def sym(name):
        return int(re.search(rf"^([0-9a-f]+) .*\s{name}$", syms, re.M).group(1), 16)

    if sym("_start") != APP_XIP:
        raise SystemExit(f"app: _start at {sym('_start'):#x}, not {APP_XIP:#x}")
    img = bytearray((o / "text.bin").read_bytes())
    for at, part in sorted([(sym("_rt_load"), (o / "rt.bin").read_bytes()),
                            (sym("_data_load"), (o / "data.bin").read_bytes())]):
        if part:
            if at - APP_XIP < len(img):
                raise SystemExit("app: sections overlap")
            img += b"\xff" * (at - APP_XIP - len(img)) + part
    img += b"\xff" * (-len(img) % 4)
    if len(img) > APP_SLOT:
        raise SystemExit(f"app: {len(img)} B, more than the app area's {APP_SLOT} B")
    return bytes(img)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--release", metavar="X.Y.Z", help="a release: identity FM-1_257NNN from RELEASES (default: a "
                    "dev build, FM-1_257000)")
    a = ap.parse_args()
    if a.release and a.release not in RELEASES:
        raise SystemExit(f"build: {a.release} has no number in RELEASES (tools/build.py); the next is "
                         f"{max(RELEASES.values(), default=0) + 1}")
    product = f"FM-1_257{RELEASES[a.release] if a.release else 0:03d}"
    sdk = image_sdk()
    if not (sdk / "cpu" / "wl82" / "tools" / "uboot.boot").exists():
        raise SystemExit(f"build: the build image has no AC79 SDK files ({image()}: /opt/ac79-sdk)")
    GEN.mkdir(parents=True, exist_ok=True)
    py = [sys.executable, "-I"]
    subprocess.run([*py, ROOT / "tools" / "usr_data.py", "--header", GEN / "usr_data.h"], check=True)
    subprocess.run([sys.executable, ROOT / "tools" / "gen_screens.py", "--out", GEN], check=True)
    patch_bsp()
    ota = build_loader()
    img = build_app(product)
    (OUT / f"{NAME}.bin").write_bytes(img)
    pkg = OUT / f"{NAME}.fwsc"
    subprocess.run([*py, BSP / "tools" / "fm1pkg.py", OUT / f"{NAME}.bin", LDR / "ota.bin", pkg,
                    "--product", product, "--sdk", sdk], check=True)
    print(f"app      {OUT / f'{NAME}.bin'}  {len(img)} B ({APP_SLOT - len(img)} B spare)")
    print(f"loader   {LDR / 'ota.bin'}  {len(ota)} B")
    print(f"package  {pkg}  {pkg.stat().st_size} B, identity {product}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

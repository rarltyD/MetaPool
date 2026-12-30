"""MetaPool.exe, MetaCleaner.exe and MetaGenus.exe: native/launcher/launcher.cs compiled with the C# compiler of Windows itself.

`csc.exe` of the .NET Framework 4 is part of every Windows 10/11, so nothing is downloaded. It writes the time and a
random identifier into each file it makes; both are replaced here, so the same source and compiler give the same bytes,
and a release whose launcher did not change carries the same file (Windows and antivirus programs know a file by its hash).

usage (Windows): python scripts/windows_launchers.py --out <new folder>
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "native/launcher/launcher.cs"
MANIFEST = "native/launcher/launcher.manifest"
APPS = {"MetaPool": [], "MetaCleaner": ["/define:METACLEANER"], "MetaGenus": ["/define:METAGENUS"]}


def compiler() -> Path:
    return Path(os.environ.get("WINDIR", r"C:\Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"


def _icon(app: str, root: Path) -> bytes:
    spec = importlib.util.spec_from_file_location("metapool_icon", root / "src/metapool/gui/icon.py")
    icon = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(icon)
    return icon.ico(color={"MetaCleaner": icon.cleaner_color, "MetaGenus": icon.genus_color}.get(app))


def _sections(image: bytes, header: int) -> list[tuple[int, int, int]]:
    count, optional = struct.unpack_from("<H", image, header + 6)[0], struct.unpack_from("<H", image, header + 20)[0]
    first = header + 24 + optional
    return [struct.unpack_from("<III", image, first + 40 * k + 12) for k in range(count)]  # RVA, size, offset in the file


def without_build_identity(image: bytes) -> bytes:
    """The compiled file with a fixed time and an identifier (MVID) made from its own contents."""
    data = bytearray(image)
    header = struct.unpack_from("<I", data, 0x3C)[0]
    if data[:2] != b"MZ" or data[header:header + 4] != b"PE\0\0":
        raise ValueError("The compiler did not make a Windows program")
    sections = _sections(data, header)

    def offset(rva: int) -> int:
        for start, size, where in sections:
            if start <= rva < start + size:
                return rva - start + where
        raise ValueError("The compiled file points outside its sections")

    struct.pack_into("<I", data, header + 8, 0)  # TimeDateStamp
    directories = header + 24 + (112 if struct.unpack_from("<H", data, header + 24)[0] == 0x20B else 96)
    clr = offset(struct.unpack_from("<I", data, directories + 8 * 14)[0])
    metadata = offset(struct.unpack_from("<I", data, clr + 8)[0])
    if data[metadata:metadata + 4] != b"BSJB":
        raise ValueError("The compiled file has no .NET metadata")
    at = metadata + 16 + struct.unpack_from("<I", data, metadata + 12)[0]
    streams = struct.unpack_from("<H", data, at + 2)[0]
    at += 4
    for _ in range(streams):
        where, size = struct.unpack_from("<II", data, at)
        end = data.index(b"\0", at + 8)
        name = bytes(data[at + 8:end])
        at += 8 + (len(name) // 4 + 1) * 4
        if name == b"#GUID":
            if size != 16:
                raise ValueError("The compiled file holds more identifiers than its own")
            start = metadata + where
            data[start:start + 16] = bytes(16)
            data[start:start + 16] = hashlib.sha256(data).digest()[:16]
            return bytes(data)
    raise ValueError("The compiled file has no identifier")


def compile_launcher(app: str, root: Path = ROOT) -> bytes:
    """The bytes of <app>.exe."""
    csc = compiler()
    if not csc.is_file():
        raise FileNotFoundError(f"The C# compiler of Windows is missing: {csc}")
    with tempfile.TemporaryDirectory(prefix="metapool-launcher-") as folder:
        folder = Path(folder)
        (folder / "app.ico").write_bytes(_icon(app, root))
        for name in (SOURCE, MANIFEST):
            # LF whatever the checkout has: the line ends of the embedded manifest are bytes of the program
            (folder / Path(name).name).write_bytes((root / name).read_bytes().replace(b"\r\n", b"\n"))
        done = subprocess.run([str(csc), "/nologo", "/target:winexe", "/platform:anycpu", "/optimize+", "/warnaserror+",
                               "/codepage:65001", "/utf8output", *APPS[app], "/win32icon:app.ico",
                               "/win32manifest:launcher.manifest", f"/out:{app}.exe", "launcher.cs"],
                              cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        if done.returncode != 0:
            raise RuntimeError(f"{app}.exe was not compiled:\n" + done.stdout.decode("utf-8", "replace"))
        return without_build_identity((folder / f"{app}.exe").read_bytes())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "win32":
        raise SystemExit("The launchers are compiled on Windows")
    args.out.mkdir(parents=True, exist_ok=False)
    sys.dont_write_bytecode = True      # in a release folder its check takes a new file under src for damage
    for app in APPS:
        data = compile_launcher(app)
        (args.out / f"{app}.exe").write_bytes(data)
        print(f"{app}.exe {len(data):,} bytes, SHA-256 {hashlib.sha256(data).hexdigest()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

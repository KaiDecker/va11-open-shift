"""Build offline and interpreter-free portable packages from a prepared delta."""

from __future__ import annotations

import argparse
import hashlib
import io
import re
import tempfile
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
# Official CPython 3.13.12 Windows amd64 embeddable distribution.
# https://www.python.org/downloads/release/python-31312/
RUNTIME_SHA256 = "76f238f606250c87c6beac75dccd35ee99070a13490555936abb6cb64ecce3d0"


def application() -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as app:
        app.writestr("__main__.py", "from open_shift.portable import main\nraise SystemExit(main())\n")
        for path in sorted((ROOT / "src/open_shift").glob("*.py")):
            app.write(path, "open_shift/" + path.name)
    return stream.getvalue()


def build(output: Path, version: str, delta: Path, runtime: Path | None) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", version):
        raise ValueError("Invalid portable version")
    if runtime and hashlib.sha256(runtime.read_bytes()).hexdigest() != RUNTIME_SHA256:
        raise ValueError("Expected the official CPython 3.13.12 Windows amd64 embedded ZIP")
    with delta.open("rb") as stream:
        if stream.read(8) != b"OSDELTA3":
            raise ValueError("Rebuild data-win.delta with the layout-aware delta builder")
    output.mkdir(parents=True, exist_ok=True)
    flavor = "offline" if runtime else "lite"
    target = output / f"open-shift-{version}-{flavor}.zip"
    with tempfile.TemporaryDirectory(dir=output) as staging:
        package = Path(staging) / target.name
        with zipfile.ZipFile(package, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            start = (ROOT / "packaging/Start.cmd").read_text(encoding="ascii")
            archive.writestr("Start.cmd", start.replace("\n", "\r\n"))
            archive.write(ROOT / "packaging/PORTABLE.txt", "快速开始.txt")
            for action in ("Agent", "Check"):
                script = f'@echo off\r\ncall "%~dp0..\\Start.cmd" --{action.lower()} %*\r\n'
                if action == "Check":
                    script += 'if not errorlevel 1 pause\r\n'
                archive.writestr(f"extras/{action}.cmd", script)
            archive.writestr("runtime/open-shift.pyz", application())
            archive.writestr("runtime/version.txt", version)
            archive.write(ROOT / "game-patch/manifest.json", "runtime/manifest.json")
            archive.write(delta, "runtime/data-win.delta")
            config = (ROOT / "packaging/open-shift.toml.example").read_text(encoding="utf-8")
            archive.writestr("runtime/agent.toml", config.replace('experience_mode = "local"', 'experience_mode = "agent"'))
            if runtime:
                with zipfile.ZipFile(runtime) as python:
                    for name in python.namelist():
                        if name not in {"pythonw.exe", "python.cat", "python313._pth"}:
                            archive.writestr("runtime/" + name, python.read(name))
                    archive.writestr("runtime/python313._pth", "python313.zip\n.\nopen-shift.pyz\n")
        with zipfile.ZipFile(package) as check:
            if check.testzip() is not None:
                raise ValueError("Portable archive failed CRC verification")
        package.replace(target)
    print(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--delta", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--runtime", type=Path, help="Official embedded Python ZIP for an offline build")
    args = parser.parse_args()
    build(args.output, args.version, args.delta, args.runtime)

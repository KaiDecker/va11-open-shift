"""Direct Windows startup for the portable, installer-free package."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

from . import cli
from .byok import BYOKError, BYOKProvider
from .provider_profiles import agent_session
from .data_delta import DataDeltaError, apply_delta
from .game_data import inspect_game_data
from .launcher import LauncherError, check_runtime_available
from .patch_contract import PatchContractError, load_patch_manifest, validate_patch_target


GAME = "VA-11 Hall A.exe"
FILES = (GAME, "D3DX9_43.dll", "GMFile.dll", "GMIni.dll", "GMResource.dll",
         "GMXML.dll", "steam_api.dll")
FOLDERS = ("answer", "scripts", "sounds")


def steam_roots() -> list[Path]:
    import winreg

    roots = []
    for hive, subkey, name in (
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
    ):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                roots.append(Path(winreg.QueryValueEx(key, name)[0]))
        except OSError:
            pass
    roots.extend(Path(os.environ[var]) / "Steam" for var in ("ProgramFiles(x86)", "ProgramFiles") if var in os.environ)
    roots.append(Path(r"C:\Steam"))
    return list(dict.fromkeys(roots))


def find_game(roots: list[Path], hint: Path | None = None) -> Path:
    if hint is not None:
        folder = hint.parent if hint.is_file() else hint
        if (folder / "data.win").is_file() and (folder / GAME).is_file():
            return folder.resolve()
        raise ValueError("请选择同时含有 VA-11 Hall A.exe 和 data.win 的游戏目录。")
    libraries = roots.copy()
    for root in roots:
        try:
            vdf = (root / "steamapps/libraryfolders.vdf").read_text(encoding="utf-8")
        except OSError:
            continue
        for value in re.findall(r'"(?:path|\d+)"\s+"([^"]+)"', vdf):
            path = Path(value.replace("\\\\", "\\"))
            if path.is_absolute():
                libraries.append(path)
    for library in dict.fromkeys(libraries):
        folder = library / "steamapps/common/VA-11 HALL-A"
        if (folder / "data.win").is_file() and (folder / GAME).is_file():
            return folder.resolve()
    raise ValueError("未找到 VA-11 HALL-A。请把游戏目录或 data.win 拖到 Start.cmd 上。")


def _stamp(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns]


def _asset_stamps(source: Path) -> dict[str, list[int]]:
    """Inventory read-only dependencies. Player settings may change in place."""
    files = {name: _stamp(source / name) for name in FILES}
    for folder in FOLDERS:
        for path in (source / folder).rglob("*"):
            if path.is_file():
                files[path.relative_to(source).as_posix()] = _stamp(path)
    return files


def _copy_stamps(game: Path, assets: dict[str, list[int]]) -> dict[str, list[int]]:
    return {name: _stamp(game / name) for name in ("data.win", *assets)}


def prepare_game(source: Path, runtime: Path, home: Path) -> Path:
    """Publish only a complete private game copy. Never clear an existing folder."""
    source = source.resolve()
    home = home.resolve()
    if home.is_relative_to(source) or source.is_relative_to(home):
        raise ValueError("游戏目录和 OPEN SHIFT 数据目录必须分开。")
    original = source / "data.win"
    delta = runtime / "data-win.delta"
    manifest_file = runtime / "manifest.json"
    for name in (*FILES, "data.win"):
        if not (source / name).is_file():
            raise ValueError(f"游戏目录缺少 {name}，请在 Steam 检查游戏文件。")
    for name in FOLDERS:
        if not (source / name).is_dir():
            raise ValueError(f"游戏目录缺少 {name} 文件夹。")
    # Size and modification times only decide whether to refresh the local
    # cache. They do not decide which Steam releases are accepted.
    assets = _asset_stamps(source)
    stamp = {
        "source": str(source), "data": _stamp(original), "delta": _stamp(delta),
        "manifest": _stamp(manifest_file),
        "files": assets,
    }
    home.mkdir(parents=True, exist_ok=True)
    receipt = home / "instance.json"
    try:
        prior = json.loads(receipt.read_text(encoding="utf-8"))
        game = (home / prior["instance"]).resolve()
        if (game.parent == home and game.name.startswith("game-")
                and prior["input"] == stamp and prior["output"] == _copy_stamps(game, assets)
                and all((game / name).is_dir() for name in FOLDERS)):
            return game
    except (KeyError, OSError, ValueError, TypeError):
        pass

    manifest = load_patch_manifest(manifest_file)
    validate_patch_target(manifest, inspect_game_data(original))
    print("正在准备独立游戏副本，首次运行请稍候。", flush=True)
    with tempfile.TemporaryDirectory(prefix="prepare-", dir=home) as temp:
        stage = Path(temp) / "game"
        stage.mkdir()
        patched = stage / "data.win"
        apply_delta(original, delta, patched)
        names = set(inspect_game_data(patched).resource_names)
        if not names.issuperset((*manifest.required_resources, *manifest.new_resources)):
            raise PatchContractError("required resources missing from reconstructed game")
        for name in (*FILES, "options.ini"):
            if (source / name).is_file():
                shutil.copyfile(source / name, stage / name)
        for name in (*FOLDERS, "config"):
            if (source / name).is_dir():
                shutil.copytree(source / name, stage / name)
        game = home / ("game-" + Path(temp).name.removeprefix("prepare-"))
        record = {"instance": game.name, "input": stamp, "output": _copy_stamps(stage, assets)}
        stage.rename(game)
        pending = Path(temp) / "instance.json"
        pending.write_text(json.dumps(record), encoding="utf-8")
        pending.replace(receipt)
    return game


def run(argv: list[str]) -> int:
    os.environ.setdefault("OPEN_SHIFT_TIMING_STDERR", "0")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors="replace")
    if argv[:1] == ["serve-bridge"]:
        return cli.main(argv)
    if argv == ["check-ready"]:
        print("自检通过，补丁和本地服务已就绪。可双击 Start.cmd 进入游戏。")
        return 0
    parser = argparse.ArgumentParser()
    parser.add_argument("game_dir", nargs="?", type=Path)
    parser.add_argument("--agent", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--test-provider", action="store_true")
    args = parser.parse_args(argv)
    app = Path(sys.argv[0]).resolve()
    runtime = app.parent
    version = (runtime / "version.txt").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", version):
        raise ValueError("包版本信息无效，请重新解压。")
    local = Path(os.environ["LOCALAPPDATA"])
    home = local / ("OpenShift-Portable-" + version)
    profiles = local / "OpenShift" / "providers"
    if args.test_provider:
        with agent_session(runtime / "agent.toml", profiles) as config:
            print("正在发送一条测试请求，不读取存档。")
            BYOKProvider.from_env(config.to_byok_config()).decide(cli.probe_context())
            print("连接成功，模型返回的行动通过了游戏规则校验。")
            return 0
    roots = steam_roots()
    hint = args.game_dir
    if hint is None:
        try:
            saved = Path(json.loads((home / "instance.json").read_text(encoding="utf-8"))["input"]["source"])
            if (saved / GAME).is_file() and (saved / "data.win").is_file():
                hint = saved
        except (KeyError, OSError, TypeError, ValueError):
            pass
    source = find_game(roots, hint)
    if runtime.is_relative_to(source):
        raise ValueError("请把压缩包解压到游戏目录之外，再双击 Start.cmd。")
    game = prepare_game(source, runtime, home)
    os.environ["OPEN_SHIFT_TIMING_LOG"] = str(home / "timing.log")
    os.environ["OPEN_SHIFT_DIALOGUE_LOG"] = str(home / "dialogue.log")
    options = []
    steam = next((root for root in roots if (root / "Steam2.dll").is_file()), None)
    if steam:
        options.extend(["--steam-root", str(steam)])
    runtime_file = local / "VA_11_Hall_A/open-shift-runtime.ini"
    if not args.check:
        print("OPEN SHIFT 运行期间请保留此窗口。", flush=True)
    if args.agent and not args.check:
        with agent_session(runtime / "agent.toml", profiles) as config:
            return _launch(home, runtime_file, game, app, [GAME], options + cli.runtime_options(config))
    os.environ.pop("OPEN_SHIFT_API_KEY", None)
    options.extend(["--experience-mode", "local"])
    if args.check:
        check_runtime_available(runtime_file)
        with tempfile.TemporaryDirectory(prefix="check-", dir=home) as temp:
            return _launch(Path(temp), Path(temp) / "check.ini", game, app,
                           [sys.executable, str(app), "check-ready"], options)
    return _launch(home, runtime_file, game, app, [GAME], options)


def _launch(home: Path, runtime_file: Path, game: Path, app: Path,
            command: list[str], options: list[str]) -> int:
    return cli.main([
        "launch", "--db", str(home / "open-shift.sqlite3"),
        "--runtime-file", str(runtime_file),
        "--paired-save-dir", str(home / "paired-saves"),
        "--game-cwd", str(game), "--game-command", *command,
        "--steam-app-id", "447530", "--prepare-before-game", *options,
        "--bridge-command", sys.executable, str(app), "serve-bridge",
    ])


def main() -> int:
    try:
        return run(sys.argv[1:])
    except (DataDeltaError, PatchContractError) as exc:
        print(f"当前游戏与补丁布局不兼容或补丁已损坏。请确认使用未打其他补丁的 Steam 版。\n{exc}", file=sys.stderr)
    except (EOFError, KeyboardInterrupt):
        print("已取消。", file=sys.stderr)
    except (ValueError, OSError, LauncherError, BYOKError) as exc:
        print(f"OPEN SHIFT 启动失败：{exc}", file=sys.stderr)
    return 1

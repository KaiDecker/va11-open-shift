"""Interactive portable profiles. Only non-secret settings are persisted."""

from __future__ import annotations

import getpass
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .provider_api import APIProtocol, BYOKError, ResponseFormat, endpoint_protocol, is_deepseek
from .runtime_config import ExperienceMode, RuntimeConfig, RuntimeConfigError, load_runtime_config


_PRESETS = {
    "OpenAI": ("https://api.openai.com/v1", APIProtocol.RESPONSES),
    "Claude": ("https://api.anthropic.com/v1", APIProtocol.ANTHROPIC_MESSAGES),
    "Gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", APIProtocol.CHAT_COMPLETIONS),
    "自定义 / 中转站": ("", None),
}
_KEY = "OPEN_SHIFT_API_KEY"


def _new_profile(preset: str, directory: Path) -> RuntimeConfig:
    url, protocol = _PRESETS[preset]
    custom = not url
    if custom:
        url = input("API 地址（基础地址或完整接口地址）> ").strip()
        protocol = endpoint_protocol(url)
        if protocol is None:
            choice = input("协议  1 Chat Completions（默认）  2 Responses  3 Claude Messages > ").strip()
            protocol = {"1": APIProtocol.CHAT_COMPLETIONS, "2": APIProtocol.RESPONSES,
                        "3": APIProtocol.ANTHROPIC_MESSAGES}.get(choice or "1")
            if protocol is None:
                raise ValueError("请选择 1、2 或 3。")
    model = input("模型 ID > ").strip()
    fmt = ResponseFormat.JSON_OBJECT
    if protocol is APIProtocol.ANTHROPIC_MESSAGES:
        fmt = ResponseFormat.PROMPT_ONLY
    elif custom:
        choice = input("JSON 输出  1 标准（默认）  2 兼容模式（不传 response_format）> ").strip()
        if choice not in ("", "1", "2"):
            raise ValueError("请选择 1 或 2。")
        if choice == "2":
            fmt = ResponseFormat.PROMPT_ONLY
    config = RuntimeConfig(provider_base_url=url, provider_model=model, provider_protocol=protocol,
                           provider_response_format=fmt)
    name = input("配置名称（直接回车仅本次使用，勿填密钥）> ").strip()
    if name:
        if not re.fullmatch(r"[\w-]{1,40}", name):
            raise ValueError("名称限 1 至 40 个汉字、字母、数字、下划线或短横线。")
        directory.mkdir(parents=True, exist_ok=True)
        fields = {"base_url": url, "model": model, "protocol": protocol.value, "response_format": fmt.value}
        try:
            with (directory / f"profile-{name}.toml").open("x", encoding="utf-8") as file:
                file.write("[provider]\n")
                for field, value in fields.items():
                    file.write(f"{field} = {json.dumps(value, ensure_ascii=False)}\n")
        except FileExistsError:
            raise ValueError("配置名称已存在，请选择已有配置或使用新名称。") from None
    return config


def select_profile(default: Path, directory: Path) -> RuntimeConfig:
    print("\nOPEN SHIFT  |  在线对白\n请只向信任的服务发送密钥和游戏上下文。")
    choices: list[tuple[str, str | RuntimeConfig]] = [(name, name) for name in _PRESETS]
    for path in (default, *sorted(directory.glob("profile-*.toml"))):
        try:
            config = load_runtime_config(path)
            provider = config.to_byok_config()
            if config.experience_mode is not ExperienceMode.AGENT or provider.api_key_env != _KEY:
                raise RuntimeConfigError("unsupported portable profile")
        except RuntimeConfigError:
            print(f"已跳过无效配置 {path.name}")
            continue
        name = "默认" if path == default else path.stem.removeprefix("profile-")
        label = f"{name}  {provider.model}  {provider.endpoint}"
        choices.insert(0 if path == default else len(choices), (label, config))
    for number, (label, item) in enumerate(choices, 1):
        prefix = "新增 · " if isinstance(item, str) else ""
        print(f"  {number}. {prefix}{label}")
    choice = input("选择服务编号（回车选 1）> ").strip() or "1"
    if not choice.isdecimal() or not 1 <= int(choice) <= len(choices):
        raise ValueError("请选择列表中的编号。")
    _, item = choices[int(choice) - 1]
    try:
        return _new_profile(item, directory) if isinstance(item, str) else item
    except BYOKError as exc:
        raise ValueError("请检查 API 地址及协议。") from exc


@contextmanager
def agent_session(default: Path, directory: Path) -> Iterator[RuntimeConfig]:
    config = select_profile(default, directory)
    provider = config.to_byok_config()
    print(f"请求地址  {provider.endpoint}\n模型  {provider.model}  /  {provider.protocol.value}")
    original = os.environ.get(_KEY)
    key = original if is_deepseek(provider.base_url) else None
    if not key:
        key = getpass.getpass("API Key（隐藏输入，仅本次使用）> ").strip()
    if not key or not key.isascii() or not key.isprintable():
        raise ValueError("请检查 API Key。使用本地模式请双击 Start.cmd。")
    os.environ[_KEY] = key
    try:
        yield config
    finally:
        if original is None:
            os.environ.pop(_KEY, None)
        else:
            os.environ[_KEY] = original

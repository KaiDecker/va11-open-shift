"""Provider HTTP protocols, independent of prompts, world state and game rules."""

from __future__ import annotations

import json
import re
from http.client import HTTPException
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Mapping, Protocol
from urllib.parse import urlparse


MAX_RESPONSE_BYTES = 1_000_000
DEEPSEEK_MODEL = "deepseek-v4-flash"
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")


class APIProtocol(str, Enum):
    RESPONSES = "responses"
    ANTHROPIC_MESSAGES = "anthropic_messages"
    CHAT_COMPLETIONS = "chat_completions"


_PATHS = {
    APIProtocol.CHAT_COMPLETIONS: "/chat/completions",
    APIProtocol.RESPONSES: "/responses",
    APIProtocol.ANTHROPIC_MESSAGES: "/messages",
}


def endpoint_protocol(url: str) -> APIProtocol | None:
    if not isinstance(url, str):
        raise BYOKConfigurationError("invalid provider address")
    try:
        path = urlparse(url).path.rstrip("/")
    except ValueError:
        raise BYOKConfigurationError("invalid provider address") from None
    return next((key for key, suffix in _PATHS.items() if path.endswith(suffix)), None)


def resolve_protocol(url: str, explicit: str | None) -> APIProtocol:
    if explicit is not None:
        return APIProtocol(explicit)
    return endpoint_protocol(url) or APIProtocol.CHAT_COMPLETIONS


def is_deepseek(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return parsed.scheme == "https" and parsed.hostname == "api.deepseek.com" and parsed.port in (None, 443)
    except ValueError:
        return False


class ResponseFormat(str, Enum):
    JSON_SCHEMA = "json_schema"
    JSON_OBJECT = "json_object"
    PROMPT_ONLY = "prompt_only"


class ThinkingMode(str, Enum):
    DEFAULT = "default"
    DISABLED = "disabled"
    BALANCED = "balanced"
    ENABLED = "enabled"


class BYOKError(RuntimeError):
    """Base exception safe to report without exposing credentials."""


class BYOKConfigurationError(BYOKError):
    pass


class BYOKTransportError(BYOKError):
    pass


class BYOKResponseError(BYOKError):
    pass


class BYOKValidationError(BYOKError):
    pass


class BYOKBudgetExceeded(BYOKError):
    pass


@dataclass(frozen=True, slots=True)
class BYOKConfig:
    base_url: str
    model: str
    protocol: APIProtocol = APIProtocol.CHAT_COMPLETIONS
    response_format: ResponseFormat = ResponseFormat.JSON_OBJECT
    timeout_seconds: float = 30.0
    api_key_env: str = "OPEN_SHIFT_API_KEY"
    max_calls: int = 1
    thinking_mode: ThinkingMode = ThinkingMode.DEFAULT

    def __post_init__(self) -> None:
        if (not isinstance(self.base_url, str) or not self.base_url.isascii() or "\\" in self.base_url
                or any(char.isspace() or not char.isprintable() for char in self.base_url)):
            raise BYOKConfigurationError("base_url contains invalid characters")
        try:
            parsed = urlparse(self.base_url)
            port = parsed.port
        except ValueError:
            raise BYOKConfigurationError("invalid provider address or port") from None
        if port == 0:
            raise BYOKConfigurationError("invalid provider port")
        actual = endpoint_protocol(self.base_url)
        if actual is not None and actual is not self.protocol:
            raise BYOKConfigurationError("endpoint path does not match the selected protocol")
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise BYOKConfigurationError("base_url must be an absolute HTTP URL")
        loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if parsed.scheme != "https" and not loopback:
            raise BYOKConfigurationError(
                "remote BYOK endpoints must use HTTPS; HTTP is loopback-only"
            )
        if "@" in parsed.netloc or "?" in self.base_url or "#" in self.base_url or parsed.params:
            raise BYOKConfigurationError(
                "base_url cannot contain credentials, query parameters, or fragments"
            )
        if (not isinstance(self.model, str) or not self.model.strip() or self.model.startswith("-")
                or not self.model.isprintable() or len(self.model) > 200):
            raise BYOKConfigurationError("model must be a non-empty identifier")
        if not 1.0 <= self.timeout_seconds <= 120.0:
            raise BYOKConfigurationError("timeout_seconds must be between 1 and 120")
        if not _ENV_NAME.fullmatch(self.api_key_env):
            raise BYOKConfigurationError("api_key_env is not a safe environment name")
        if not 1 <= self.max_calls <= 100_000:
            raise BYOKConfigurationError("max_calls must be between 1 and 100000")
        if (
            self.protocol is not APIProtocol.CHAT_COMPLETIONS
            and self.thinking_mode is not ThinkingMode.DEFAULT
        ):
            raise BYOKConfigurationError(
                "thinking_mode is supported only with chat_completions"
            )

        if (self.protocol is APIProtocol.CHAT_COMPLETIONS and self.model == DEEPSEEK_MODEL
                and self.thinking_mode is ThinkingMode.DEFAULT and is_deepseek(self.base_url)):
            object.__setattr__(self, "thinking_mode", ThinkingMode.DISABLED)

    @property
    def endpoint(self) -> str:
        url = self.base_url.rstrip("/")
        if endpoint_protocol(url) is not None:
            return url
        if self.protocol is APIProtocol.ANTHROPIC_MESSAGES and not urlparse(url).path.endswith("/v1"):
            url += "/v1"
        return url + _PATHS[self.protocol]

    def headers(self, key: str) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.protocol is APIProtocol.ANTHROPIC_MESSAGES:
            headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
        else:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def for_operation(self, operation: str) -> "BYOKConfig":
        """Return the effective thinking setting for one provider operation.

        ``balanced`` reserves reasoning for structured world decisions.  The
        player-facing dialogue path stays fast so a normal bar exchange does
        not acquire the latency and token cost of full Thinking.
        """

        if self.thinking_mode is not ThinkingMode.BALANCED:
            return self
        effective = (
            ThinkingMode.ENABLED
            if operation in {"action", "story_graph", "world_events", "world_event_candidates"}
            else ThinkingMode.DISABLED
        )
        return replace(self, thinking_mode=effective)


class JsonTransport(Protocol):
    def post_json(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout_seconds: float,
    ) -> dict[str, Any]:
        ...


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise urllib.error.HTTPError(req.full_url, code, "redirect rejected", headers, fp)


class UrllibJsonTransport:
    """Small standard-library transport that never logs request headers."""

    def __init__(self) -> None:
        self._opener = urllib.request.build_opener(_RejectRedirects())

    def post_json(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout_seconds: float,
    ) -> dict[str, Any]:
        data = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            headers=dict(headers),
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=timeout_seconds) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise BYOKTransportError(f"provider returned HTTP {exc.code}") from None
        except (OSError, HTTPException, ValueError) as exc:
            raise BYOKTransportError(
                f"provider request failed: {type(exc).__name__}"
            ) from None
        if len(body) > MAX_RESPONSE_BYTES:
            raise BYOKResponseError("provider response exceeded size limit")
        try:
            decoded = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise BYOKResponseError("provider returned invalid JSON") from None
        if not isinstance(decoded, dict):
            raise BYOKResponseError("provider response must be a JSON object")
        return decoded


def build_payload(
    config: BYOKConfig, instructions: str, content: str,
    name: str, schema: Mapping[str, Any], max_tokens: int | None = None,
) -> dict[str, Any]:
    """Translate one JSON task into the selected provider's wire format."""
    payload: dict[str, Any] = {"model": config.model}
    user = {"role": "user", "content": content}
    strict = {"name": name, "strict": True, "schema": schema}
    if config.protocol is APIProtocol.ANTHROPIC_MESSAGES:
        payload.update(system=instructions, messages=[user], max_tokens=max_tokens or 1024)
        if config.response_format is ResponseFormat.JSON_SCHEMA:
            payload["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
    elif config.protocol is APIProtocol.RESPONSES:
        payload.update(instructions=instructions, input=content, store=False)
        if config.response_format is not ResponseFormat.PROMPT_ONLY:
            fmt = {"type": config.response_format.value}
            if config.response_format is ResponseFormat.JSON_SCHEMA:
                fmt.update(strict)
            payload["text"] = {"format": fmt}
    else:
        payload["messages"] = [{"role": "system", "content": instructions}, user]
        if max_tokens:
            field = "max_completion_tokens" if urlparse(config.base_url).hostname == "api.openai.com" else "max_tokens"
            payload[field] = max_tokens
        if config.thinking_mode is not ThinkingMode.DEFAULT:
            payload["thinking"] = {"type": config.thinking_mode.value}
        if config.response_format is not ResponseFormat.PROMPT_ONLY:
            payload["response_format"] = {"type": config.response_format.value}
            if config.response_format is ResponseFormat.JSON_SCHEMA:
                payload["response_format"]["json_schema"] = strict
    return payload


def extract_output(protocol: APIProtocol, response: Mapping[str, Any]) -> str | dict[str, Any]:
    if protocol is APIProtocol.RESPONSES:
        return _extract_responses_output(response)
    if protocol is APIProtocol.ANTHROPIC_MESSAGES:
        parts = response.get("content")
        if isinstance(parts, list):
            text = "".join(
                part["text"] for part in parts if isinstance(part, dict)
                and part.get("type") == "text" and isinstance(part.get("text"), str)
            )
            if text.strip():
                return text
        raise BYOKResponseError("Messages payload contained no final text")
    return _extract_chat_output(response)


def _extract_responses_output(response: Mapping[str, Any]) -> str | dict[str, Any]:
    direct = response.get("output_text")
    if isinstance(direct, str):
        return direct
    output = response.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("json"), dict):
                    return part["json"]
                text = part.get("text")
                if isinstance(text, str):
                    return text
    raise BYOKResponseError("Responses payload contained no usable output text")


def _extract_chat_output(response: Mapping[str, Any]) -> str | dict[str, Any]:
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise BYOKResponseError("chat payload contained no choices")
    choice = choices[0]
    if not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
        raise BYOKResponseError("chat choice contained no message")
    message = choice["message"]
    content = message.get("content")
    if isinstance(content, dict):
        return content
    if isinstance(content, str):
        return content
    # A few OpenAI-compatible gateways expose content as structured parts
    # (the same shape used by the Responses API).  Keep only final text/json
    # parts; reasoning_content is deliberately not used as an answer.
    if isinstance(content, list):
        text_parts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            value = part.get("json")
            if isinstance(value, dict):
                return value
            value = part.get("text")
            if isinstance(value, str):
                text_parts.append(value)
            elif isinstance(part.get("content"), str):
                text_parts.append(part["content"])
        if text_parts:
            return "\n".join(text_parts)
    if content is None and isinstance(message.get("reasoning_content"), str):
        raise BYOKResponseError(
            "chat message contained no final content; reasoning output was not used"
        )
    raise BYOKResponseError("chat message contained no usable content")

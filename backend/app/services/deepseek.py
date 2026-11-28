"""模型调用：上下文预算、历史裁剪、流式生成、错误翻译。

V3 起模型客户端不再绑死服务端环境变量，而是由调用方传入 AIConfig
（用户自带 Key 或显式开启的服务端兜底）。上下文按 token 预算裁剪，
按模型官方窗口吃满（V4 / K3 系列 1M，自定义网关显示上限见 MAX_CONTEXT_WINDOW），
而不是旧的固定字符数。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import AsyncIterator, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from openai import (
    APIConnectionError,
    APIError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    RateLimitError,
)

from ..config import settings
from .ai_config import AIConfig

logger = logging.getLogger(__name__)

_PLACEHOLDER_KEYS = {"", "sk-please-replace-me"}
_CJK_DELETE = {
    code: None
    for start, end in ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0x3040, 0x30FF), (0xAC00, 0xD7AF))
    for code in range(start, end + 1)
}
_http_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        options = {
            "timeout": httpx.Timeout(
                connect=15.0,
                read=float(settings.deepseek_timeout_seconds),
                write=60.0,
                pool=15.0,
            ),
            "limits": httpx.Limits(
                max_connections=100,
                max_keepalive_connections=20,
                keepalive_expiry=30.0,
            ),
        }
        try:
            _http_client = httpx.AsyncClient(trust_env=settings.model_http_trust_env, **options)
        except httpx.InvalidURL:
            if not settings.model_http_trust_env:
                raise
            logger.warning("代理环境变量格式无效，模型连接回退为直连")
            _http_client = httpx.AsyncClient(trust_env=False, **options)
    return _http_client


async def close_http_client() -> None:
    global _http_client
    client, _http_client = _http_client, None
    if client is not None:
        await client.aclose()


class DeepSeekNotConfigured(Exception):
    pass


class DeepSeekError(Exception):
    """带中文用户提示的模型调用错误。"""

    def __init__(self, message: str, *, code: str = "deepseek_error", retryable: bool = False):
        self.message = message
        self.code = code
        self.retryable = retryable
        super().__init__(message)


@dataclass
class StreamEvent:
    content: str = ""
    reasoning: str = ""
    usage: dict | None = None
    finish_reason: str | None = None


@dataclass
class BuiltContext:
    messages: list[dict] = field(default_factory=list)
    trimmed: int = 0
    chars: int = 0
    estimated_tokens: int = 0
    context_window: int = 0
    reserved_output: int = 0


def _server_config() -> AIConfig:
    key = (settings.deepseek_api_key or "").strip()
    return AIConfig(
        configured=key not in _PLACEHOLDER_KEYS,
        source="server" if key not in _PLACEHOLDER_KEYS else "none",
        base_url=(settings.deepseek_base_url or "https://api.deepseek.com").rstrip("/"),
        api_key=key,
        key_hint="",
        model_chat=settings.deepseek_model,
        model_reasoner=settings.deepseek_reasoner_model,
        context_window=settings.default_context_window,
        max_output_tokens=settings.deepseek_max_tokens,
        temperature=settings.deepseek_temperature,
    )


def get_client(
    api_key: str | None = None,
    base_url: str | None = None,
) -> AsyncOpenAI:
    if not api_key:
        server = _server_config()
        api_key = server.api_key
        base_url = base_url or server.base_url
    if not api_key or api_key.strip() in _PLACEHOLDER_KEYS:
        raise DeepSeekNotConfigured("尚未配置模型 API Key，请先在设置 → AI 接入中填写")
    return AsyncOpenAI(
        api_key=api_key,
        base_url=(base_url or "https://api.deepseek.com").rstrip("/"),
        http_client=get_http_client(),
        max_retries=0,  # 流式请求不自动重试，避免重复扣费
    )


def deepseek_configured() -> bool:
    return settings.deepseek_api_key.strip() not in _PLACEHOLDER_KEYS


def _now_text() -> str:
    try:
        tz = ZoneInfo(settings.app_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        tz = timezone.utc
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M（%Z）")


def build_system_prompt() -> str:
    base = (settings.system_prompt or "").strip()
    extra = f"[系统信息] 当前时间：{_now_text()}。请不要声称自己具备实时联网能力，除非工具明确提供。"
    return f"{base}\n\n{extra}" if base else extra


def estimate_tokens(text: str) -> int:
    """保守估算 token：中文/日文/韩语按 0.9 token/字，其他按 0.3 token/字符。"""
    if not text:
        return 1
    if text.isascii():
        return int(len(text) * 0.3) + 1
    cjk = len(text) - len(text.translate(_CJK_DELETE))
    return int(cjk * 0.9 + (len(text) - cjk) * 0.3) + 1


def trim_history(history: Iterable[dict], max_chars: int) -> tuple[list[dict], int]:
    """按字符数裁剪（保留给旧测试/兼容调用）；聊天主路径使用 token 预算。"""
    items = [
        {"role": item["role"], "content": (item.get("content") or "").strip()}
        for item in history
        if item.get("role") in {"user", "assistant"} and (item.get("content") or "").strip()
    ]
    kept: list[dict] = []
    total = 0
    for item in reversed(items):
        size = len(item["content"])
        if kept and total + size > max_chars:
            break
        kept.append(item)
        total += size
    kept.reverse()
    return _merge_adjacent(kept), len(items) - len(kept)


def _merge_adjacent(items: list[dict]) -> list[dict]:
    merged: list[dict] = []
    for item in items:
        if merged and merged[-1]["role"] == item["role"]:
            merged[-1]["content"] += "\n\n" + item["content"]
        else:
            merged.append({"role": item["role"], "content": item["content"]})
    return merged


def _trim_history_tokens_with_size(
    history: Iterable[dict], max_tokens: int
) -> tuple[list[dict], int, int]:
    items = [
        {
            "role": item["role"],
            "content": (item.get("content") or "").strip(),
            **({"_tokens": int(item["_tokens"])} if item.get("_tokens") else {}),
        }
        for item in history
        if item.get("role") in {"user", "assistant"} and (item.get("content") or "").strip()
    ]
    kept: list[dict] = []
    total = 0
    for item in reversed(items):
        size = int(item.get("_tokens") or estimate_tokens(item["content"]))
        if kept and total + size > max_tokens:
            break
        kept.append(item)
        total += size
        if len(kept) == 1 and size > max_tokens:
            break
    kept.reverse()
    merged = _merge_adjacent(kept)
    return merged, len(items) - len(kept), total + max(0, len(kept) - len(merged))


def trim_history_tokens(history: Iterable[dict], max_tokens: int) -> tuple[list[dict], int]:
    """从最新消息往回保留，直到 token 预算用完。"""
    kept, dropped, _ = _trim_history_tokens_with_size(history, max_tokens)
    return kept, dropped


def model_for_mode(mode: str, config: AIConfig | None = None) -> str:
    config = config or _server_config()
    return config.model_for(mode)


def context_window_for(config: AIConfig | None = None, mode: str = "chat") -> int:
    config = config or _server_config()
    return config.context_for(mode)


def _reserved_output(mode: str, config: AIConfig, system_tokens: int) -> int:
    window = context_window_for(config, mode)
    return max(256, min(config.output_for(mode), window - system_tokens - 2_048))


def history_budget(mode: str, config: AIConfig) -> int:
    system_tokens = estimate_tokens(build_system_prompt())
    output = _reserved_output(mode, config, system_tokens)
    return max(1, context_window_for(config, mode) - output - system_tokens - 1_024)


async def load_history(
    pool,
    session_id: int,
    before_id: int,
    *,
    mode: str,
    config: AIConfig,
    batch_size: int = 256,
    max_messages: int = 10_000,
) -> list[dict]:
    """只读取足以填满当前模型上下文的最新消息后缀。"""
    budget = history_budget(mode, config)
    newest_first: list[dict] = []
    total = 0
    after_id = before_id
    scanned = 0
    while scanned < max_messages:
        rows = await pool.fetch(
            """
            SELECT id, role, content, attachments FROM messages
            WHERE session_id = $1 AND id <= $2
              AND role IN ('user', 'assistant')
              AND status IN ('complete', 'stopped')
              AND (content <> '' OR attachments IS NOT NULL)
            ORDER BY id DESC LIMIT $3
            """,
            session_id,
            after_id,
            batch_size,
        )
        if not rows:
            break
        for row in rows:
            content = (row["content"] or "").strip()
            attachments = row["attachments"] or []
            if attachments:
                parts = [content] if content else []
                for attachment in attachments:
                    text = str(attachment.get("text") or "").strip()
                    name = attachment.get("name") or "附件"
                    parts.append(f"[附件：{name}]\n{text}" if text else f"[附件：{name}（二进制文件，未提取到文本）]")
                content = "\n\n".join(parts)
            if not content.strip():
                continue
            tokens = estimate_tokens(content)
            if newest_first and total + tokens > budget:
                return list(reversed(newest_first))
            newest_first.append({"role": row["role"], "content": content, "_tokens": tokens})
            total += tokens
            if total >= budget:
                return list(reversed(newest_first))
        scanned += len(rows)
        if len(rows) < batch_size:
            break
        after_id = rows[-1]["id"]
    return list(reversed(newest_first))


def build_context(
    history: list[dict],
    *,
    mode: str = "chat",
    config: AIConfig | None = None,
) -> BuiltContext:
    config = config or _server_config()
    system_text = build_system_prompt()
    system_tokens = estimate_tokens(system_text)
    window = context_window_for(config, mode)
    output = _reserved_output(mode, config, system_tokens)
    # 给工具/格式/估算误差留 1024 token 余量。
    budget = max(1, window - output - system_tokens - 1_024)
    trimmed, dropped, history_tokens = _trim_history_tokens_with_size(history, budget)
    messages = [{"role": "system", "content": system_text}, *trimmed]
    chars = sum(len(m["content"]) for m in messages)
    estimated = system_tokens + history_tokens
    if trimmed and history_tokens > window - output - system_tokens:
        raise DeepSeekError(
            "当前消息及附件超过模型上下文预算，请减少内容或切换更大上下文的模型",
            code="context_too_long",
        )
    return BuiltContext(
        messages=messages,
        trimmed=dropped,
        chars=chars,
        estimated_tokens=estimated,
        context_window=window,
        reserved_output=output,
    )


async def test_connection(config: AIConfig, mode: str = "chat") -> dict:
    """最小化真实调用，验证 Key / 地址 / 模型是否可用。"""
    credential = config.credential_for(mode)
    if not credential:
        raise DeepSeekNotConfigured(
            f"{config.provider_for(mode)} 尚未配置 API Key，请先在设置 → AI 接入中填写"
        )
    started = time.monotonic()
    client = get_client(credential["api_key"], credential["base_url"])
    model = config.request_model_for(mode)
    try:
        response = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "ping"}],
            max_tokens=8,
            temperature=0,
            stream=False,
        )
        latency = int((time.monotonic() - started) * 1000)
        content = ""
        if response.choices:
            content = (response.choices[0].message.content or "").strip()
        return {
            "ok": True,
            "latency_ms": latency,
            "model": model,
            "provider": config.provider_for(mode),
            "message": content[:120] or "连接成功",
        }
    except AuthenticationError as exc:
        raise DeepSeekError("API Key 无效或已失效", code="auth_error") from exc
    except RateLimitError as exc:
        raise DeepSeekError("上游限流，请稍后再试", code="upstream_rate_limit") from exc
    except (APITimeoutError, APIConnectionError) as exc:
        raise DeepSeekError("连接失败：地址不可达或超时", code="upstream_unreachable") from exc
    except APIError as exc:
        status = getattr(exc, "status_code", None)
        raise DeepSeekError(f"接口返回错误（HTTP {status or 'unknown'}）", code="upstream_error") from exc
    except DeepSeekError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("测试模型连接失败")
        raise DeepSeekError("无法连接模型服务，请检查地址和 Key", code="internal_error") from exc


async def stream_completion(
    history: list[dict],
    *,
    mode: str = "chat",
    config: AIConfig | None = None,
) -> AsyncIterator[StreamEvent]:
    """把历史交给模型，逐块 yield。config 必须由调用方提供（用户 Key）。"""
    config = config or _server_config()
    credential = config.credential_for(mode)
    if not credential:
        raise DeepSeekNotConfigured(
            f"{config.provider_for(mode)} 尚未配置 API Key，请先在设置 → AI 接入中填写"
        )
    client = get_client(credential["api_key"], credential["base_url"])
    model = config.request_model_for(mode)
    context = build_context(history, mode=mode, config=config)
    max_tokens = context.reserved_output
    logger.info(
        "调用模型 source=%s provider=%s mode=%s model=%s messages=%s estimated_tokens=%s window=%s output=%s trimmed=%s",
        config.source,
        config.provider_for(mode),
        mode,
        model,
        len(context.messages),
        context.estimated_tokens,
        context.context_window,
        max_tokens,
        context.trimmed,
    )
    try:
        kwargs = {
            "model": model,
            "messages": context.messages,
            "stream": True,
            "max_tokens": max_tokens,
        }
        if config.provider_for(mode) != "local":
            kwargs["stream_options"] = {"include_usage": True}
        if mode == "chat":
            kwargs["temperature"] = config.temperature
        stream = await client.chat.completions.create(**kwargs)
        usage: dict | None = None
        finish_reason: str | None = None
        try:
            async for chunk in stream:
                chunk_usage = getattr(chunk, "usage", None)
                if chunk_usage is not None:
                    details = getattr(chunk_usage, "completion_tokens_details", None)
                    usage = {
                        "prompt_tokens": int(getattr(chunk_usage, "prompt_tokens", 0) or 0),
                        "completion_tokens": int(getattr(chunk_usage, "completion_tokens", 0) or 0),
                        "total_tokens": int(getattr(chunk_usage, "total_tokens", 0) or 0),
                        "reasoning_tokens": int(getattr(details, "reasoning_tokens", 0) or 0),
                    }
                if not getattr(chunk, "choices", None):
                    continue
                choice = chunk.choices[0]
                if getattr(choice, "finish_reason", None):
                    finish_reason = choice.finish_reason
                delta = getattr(choice, "delta", None)
                reasoning = None
                if delta:
                    reasoning = getattr(delta, "reasoning_content", None) or getattr(
                        delta, "reasoning", None
                    )
                if reasoning:
                    yield StreamEvent(reasoning=reasoning)
                content = getattr(delta, "content", None) if delta else None
                if content:
                    yield StreamEvent(content=content)
            yield StreamEvent(usage=usage, finish_reason=finish_reason)
        finally:
            try:
                await stream.close()
            except Exception:  # noqa: BLE001
                pass
    except AuthenticationError as exc:
        logger.error("模型鉴权失败：%s", exc)
        raise DeepSeekError("API Key 无效或已失效，请在设置 → AI 接入中更新", code="auth_error") from exc
    except RateLimitError as exc:
        logger.warning("模型上游限流：%s", exc)
        raise DeepSeekError("上游限流，请稍后再试", code="upstream_rate_limit", retryable=True) from exc
    except (APITimeoutError, APIConnectionError) as exc:
        logger.warning("模型连接失败：%s", exc)
        raise DeepSeekError("连接模型服务超时或网络异常，请稍后重试", code="upstream_unreachable", retryable=True) from exc
    except APIError as exc:
        status = getattr(exc, "status_code", None)
        logger.error("模型 API 错误 status=%s err=%s", status, exc)
        raise DeepSeekError(f"模型接口返回错误（HTTP {status or 'unknown'}）", code="upstream_error", retryable=True) from exc
    except DeepSeekError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("模型调用出现未预期异常")
        raise DeepSeekError("模型服务暂时不可用，请稍后重试", code="internal_error") from exc

"""本地模型兜底：Ollama 生成客户端，与 `DeepSeekClient` 同契约。

**为什么补这一层**：`PMA_FALLBACK_MODEL=ollama:qwen3:8b` 此前是死配置——
`ollama_client.py` 只实现了 `OllamaEmbedder`（向量化），没有生成能力；
`model_router._fallback()` 在规则也拿不到结果时直接返回 `blocked`。
断网、或卡片含 `local_only` 被 guard 拦住时，系统就没有任何可用的生成路径，
这与 `model_router` 头部「规则不可用时才用本地小模型」的承诺不符。

**边界（不能混的两件事）**：
1. 本机进程，请求不出机器。所以 `local_only` 卡片交给它处理不构成外泄——
   guard 仍然拦住云，本地只是接住被拦下的那一次调用。
2. 它不替代确定性能力。`extract_meta` 的正则、洞察规则、digest 模板都不经过
   router，不受本模块影响（那几处「只做规则」的理由是幂等性，见
   `extract_meta` 头部说明）。

**为什么默认 `think: false`**：qwen3 默认开启思考模式，正文前会带 `` 段落，
`chat_json` 的 JSON 解析会成片失败。Ollama 0.9+ 支持在请求体里关掉。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from .deepseek_client import DeepSeekError, ModelResponse

DEFAULT_BASE = os.environ.get("OLLAMA_BASE", "http://127.0.0.1:11434")


class LocalModelError(DeepSeekError):
    """继承 `DeepSeekError`，让 `model_router` 用同一个 except 分支接住。

    `code` 的取值：local_unavailable（连不上）/ local_model_missing（模型没拉）/
    timeout / server_error / invalid_response。

    **为什么要重写 `__init__`**：父类会把不在 DeepSeek 白名单里的 code 一律改写成
    `invalid_response`。那会让「本机根本没起 Ollama」和「模型返回了坏 JSON」在审计里
    长得一样，降级原因就失真了。这里用自己的码表覆盖回去。
    """

    CODES = {"local_unavailable", "local_model_missing", "timeout", "server_error",
             "invalid_response"}
    RETRYABLE = {"timeout", "server_error"}

    def __init__(self, code: str, message: str, *, status: int | None = None,
                 retryable: bool | None = None):
        super().__init__(code, message, status=status, retryable=retryable)
        self.code = code if code in self.CODES else "invalid_response"
        if retryable is None:
            self.retryable = self.code in self.RETRYABLE


def resolve_spec(spec: str | None) -> tuple[str, str] | None:
    """把 ``ollama:<model>`` 解析成 ``("ollama", "<model>")``。

    解析不出（空串、不认识的前缀）返回 None —— 调用方据此判定「没有本地兜底」，
    而不是构造一个永远失败的客户端。
    """
    raw = (spec or "").strip()
    if not raw:
        return None
    provider, sep, name = raw.partition(":")
    provider, name = provider.strip().lower(), name.strip()
    if not sep or provider != "ollama" or not name:
        return None
    return provider, name


@dataclass
class _Raw:
    text: str
    model: str
    usage: dict


class OllamaChatClient:
    """只覆盖 router 用得到的两个方法：`chat` 与 `chat_json`。"""

    provider = "ollama"

    def __init__(
        self,
        model: str,
        *,
        base_url: str = DEFAULT_BASE,
        timeout_s: float = 90.0,
        num_ctx: int = 8192,
        think: bool = False,
        transport: httpx.BaseTransport | None = None,
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.num_ctx = num_ctx
        self.think = think
        self._transport = transport

    # ---- 内部 ----
    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(self.timeout_s, connect=5.0),
            transport=self._transport,
        )

    def _post(self, body: dict) -> _Raw:
        try:
            with self._client() as c:
                resp = c.post("/api/chat", json=body)
        except httpx.TimeoutException as exc:
            raise LocalModelError("timeout", f"{type(exc).__name__}: 本地模型超时") from exc
        except httpx.HTTPError as exc:
            raise LocalModelError(
                "local_unavailable", f"连不上本地 Ollama：{type(exc).__name__}", retryable=False
            ) from exc

        if resp.status_code == 404:
            raise LocalModelError(
                "local_model_missing",
                f"本地没有模型 {self.model}（先 ollama pull {self.model}）",
                status=404, retryable=False,
            )
        if resp.status_code >= 400:
            raise LocalModelError(
                "server_error", f"HTTP {resp.status_code}: {resp.text[:200]}",
                status=resp.status_code,
            )

        try:
            data = resp.json()
        except json.JSONDecodeError as exc:
            raise LocalModelError("invalid_response", f"响应不是 JSON: {exc}", retryable=False) from exc

        content = ((data.get("message") or {}).get("content") or "")
        if not content.strip():
            raise LocalModelError("invalid_response", "本地模型返回了空内容", retryable=False)
        usage = {
            "prompt_tokens": data.get("prompt_eval_count"),
            "completion_tokens": data.get("eval_count"),
        }
        return _Raw(text=content, model=data.get("model") or self.model, usage=usage)

    def _body(self, messages: list[dict], *, temperature: float, fmt: Any) -> dict:
        body: dict = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "think": self.think,
            "options": {"temperature": temperature, "num_ctx": self.num_ctx},
        }
        if fmt is not None:
            body["format"] = fmt
        return body

    # ---- 对外契约 ----
    def chat(
        self, messages: list[dict], *, temperature: float = 0.0, response_format: dict | None = None
    ) -> ModelResponse:
        fmt: Any = None
        if response_format and response_format.get("type") == "json_object":
            fmt = "json"
        raw = self._post(self._body(messages, temperature=temperature, fmt=fmt))
        return ModelResponse(text=raw.text, model=raw.model, provider=self.provider,
                             cloud_called=False, usage=raw.usage)

    def chat_json(self, messages: list[dict], schema: type[BaseModel]) -> tuple[BaseModel, ModelResponse]:
        """结构化输出。先按 JSON Schema 约束解码，失败退回纯 ``json`` 模式重试一次。

        为什么留这条退路：Ollama 对 schema 的支持随版本变化，个别字段（如
        ``additionalProperties``）可能被拒。退回 ``json`` 只是放宽语法约束，
        校验仍由 pydantic 做——不会把坏结构当成功。
        """
        try:
            raw = self._post(self._body(messages, temperature=0.0, fmt=schema.model_json_schema()))
        except LocalModelError as exc:
            if exc.code != "server_error":
                raise
            raw = self._post(self._body(messages, temperature=0.0, fmt="json"))

        try:
            parsed = schema.model_validate_json(raw.text)
        except ValidationError as exc:
            raise LocalModelError(
                "invalid_response", f"输出不符合 schema: {exc.error_count()} 处错误", retryable=False
            ) from exc
        return parsed, ModelResponse(text=raw.text, model=raw.model, provider=self.provider,
                                     cloud_called=False, usage=raw.usage)

    def has_model(self) -> bool:
        """探一次 ``/api/tags``。仅用于健康检查与「要不要尝试」的前置判断，不参与路由决策。"""
        try:
            with self._client() as c:
                resp = c.get("/api/tags", timeout=3.0)
            names = {m.get("name") for m in (resp.json().get("models") or [])}
        except (httpx.HTTPError, json.JSONDecodeError):
            return False
        return self.model in names or f"{self.model}:latest" in names

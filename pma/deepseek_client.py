"""DeepSeek OpenAI 兼容客户端。

三条硬规则：
1. **key 只从环境变量 `DEEPSEEK_API_KEY` 读**，不进配置文件、不进日志、不进异常信息。
2. 出错必须分类（`auth_error|rate_limit|timeout|server_error|invalid_response`），
   让上层能决定「重试」「降级」还是「blocked」，而不是笼统 except。
3. 响应要过 Pydantic 校验。模型返回结构不对等于没返回，归为 `invalid_response`。

重试只对可重试类别生效（timeout / server_error / rate_limit），最多 2 次，指数退避；
auth_error 与 invalid_response 立刻失败 —— 重试它们只会放大问题。
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field

import httpx
from pydantic import BaseModel, Field, ValidationError

from . import audit

RETRYABLE = {"timeout", "server_error", "rate_limit"}
ERROR_CODES = {"auth_error", "rate_limit", "timeout", "server_error", "invalid_response"}


class DeepSeekError(RuntimeError):
    def __init__(self, code: str, message: str, *, status: int | None = None, retryable: bool | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code if code in ERROR_CODES else "invalid_response"
        self.message = message
        self.status = status
        self.retryable = RETRYABLE.__contains__(self.code) if retryable is None else retryable


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatChoice(BaseModel):
    index: int = 0
    message: ChatMessage


class ChatCompletion(BaseModel):
    id: str | None = None
    model: str | None = None
    choices: list[ChatChoice] = Field(min_length=1)


@dataclass
class ModelResponse:
    text: str
    model: str
    provider: str = "deepseek"
    cloud_called: bool = True
    usage: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "text": self.text,
            "model": self.model,
            "provider": self.provider,
            "cloud_called": self.cloud_called,
            "usage": self.usage,
        }


def _api_key() -> str | None:
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    return key or None


def api_key_present() -> bool:
    """只回答「有没有」，不返回内容 —— 避免调用方把 key 带进日志。"""
    return _api_key() is not None


def _classify_status(status: int) -> str:
    if status in (401, 403):
        return "auth_error"
    if status == 429:
        return "rate_limit"
    if 500 <= status < 600:
        return "server_error"
    if 400 <= status < 500:
        # 4xx 里除鉴权/限流外都是我们自己的请求有问题，重试无意义
        return "invalid_response"
    return "server_error"


class DeepSeekClient:
    provider = "deepseek"

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        timeout_s: float = 30.0,
        max_retries: int = 2,
        transport: httpx.BaseTransport | None = None,
        sleep=time.sleep,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self.max_retries = max(0, max_retries)
        self._transport = transport
        self._sleep = sleep
        self.last_usage: dict = {}

    # ---- 内部 ----
    def _headers(self) -> dict:
        key = _api_key()
        if not key:
            raise DeepSeekError("auth_error", "未设置 DEEPSEEK_API_KEY 环境变量", retryable=False)
        return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def _post_once(self, body: dict) -> httpx.Response:
        kwargs = {"timeout": self.timeout_s}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        with httpx.Client(**kwargs) as client:
            return client.post(f"{self.base_url}/chat/completions", json=body, headers=self._headers())

    # ---- 对外 ----
    def chat(self, messages: list[dict], *, temperature: float = 0.0, response_format: dict | None = None) -> ModelResponse:
        body = {"model": self.model, "messages": messages, "temperature": temperature, "stream": False}
        if response_format:
            body["response_format"] = response_format

        attempt = 0
        last_error: DeepSeekError | None = None
        while attempt <= self.max_retries:
            try:
                resp = self._post_once(body)
            except httpx.TimeoutException as exc:
                last_error = DeepSeekError("timeout", f"{type(exc).__name__}: 请求超时")
            except httpx.HTTPError as exc:
                last_error = DeepSeekError("server_error", f"连接失败: {type(exc).__name__}")
            else:
                if resp.status_code >= 400:
                    code = _classify_status(resp.status_code)
                    # 只截断摘要，不把响应头/请求头（含 key）带出去
                    last_error = DeepSeekError(code, f"HTTP {resp.status_code}: {resp.text[:200]}",
                                               status=resp.status_code)
                else:
                    return self._parse(resp, attempt)

            if not last_error.retryable or attempt >= self.max_retries:
                raise last_error
            backoff = 0.5 * (2 ** attempt)
            audit.append(
                action="model.retry",
                target=f"deepseek/{self.model}",
                detail=f"code={last_error.code} attempt={attempt + 1} backoff={backoff}s",
                result="fail",
            )
            self._sleep(backoff)
            attempt += 1
        raise last_error or DeepSeekError("server_error", "未知失败")

    def _parse(self, resp: httpx.Response, attempt: int) -> ModelResponse:
        try:
            payload = resp.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise DeepSeekError("invalid_response", f"响应不是 JSON: {exc}", retryable=False) from exc
        try:
            parsed = ChatCompletion.model_validate(payload)
        except ValidationError as exc:
            # 只报字段路径，不回显原文（原文可能含用户内容）
            raise DeepSeekError("invalid_response", f"响应结构不合 schema: {exc.error_count()} 处错误",
                                retryable=False) from exc
        self.last_usage = payload.get("usage") or {}
        return ModelResponse(
            text=parsed.choices[0].message.content,
            model=parsed.model or self.model,
            usage=self.last_usage,
        )

    def chat_json(self, messages: list[dict], schema: type[BaseModel]) -> tuple[BaseModel, ModelResponse]:
        """要求模型输出 JSON，并按给定 Pydantic schema 校验。校验失败即 invalid_response。"""
        res = self.chat(messages, response_format={"type": "json_object"})
        try:
            data = json.loads(res.text)
        except json.JSONDecodeError as exc:
            raise DeepSeekError("invalid_response", f"模型输出不是 JSON: {exc}", retryable=False) from exc
        try:
            return schema.model_validate(data), res
        except ValidationError as exc:
            raise DeepSeekError("invalid_response", f"输出不符合 schema: {exc.error_count()} 处错误",
                                retryable=False) from exc


class MockDeepSeekClient:
    """测试用：不联网，记录每次请求的 payload —— 泄漏测试就是靠它捕获「发出去的原文」。

    `canned` 可以是固定文本，或 callable(messages) -> 文本。
    设置 `fail_with` 可模拟指定错误码，用于验证降级路径。
    """

    provider = "mock-deepseek"

    def __init__(self, canned="{}", *, fail_with: str | None = None, model: str = "deepseek-chat"):
        self.canned = canned
        self.fail_with = fail_with
        self.model = model
        self.calls: list[dict] = []
        self.last_usage = {"prompt_tokens": 0, "completion_tokens": 0}

    def chat(self, messages: list[dict], *, temperature: float = 0.0, response_format: dict | None = None) -> ModelResponse:
        self.calls.append({"messages": messages, "model": self.model, "response_format": response_format})
        if self.fail_with:
            raise DeepSeekError(self.fail_with, f"mock failure {self.fail_with}",
                                retryable=self.fail_with in RETRYABLE)
        text = self.canned(messages) if callable(self.canned) else self.canned
        return ModelResponse(text=text, model=self.model, provider=self.provider)

    def chat_json(self, messages: list[dict], schema: type[BaseModel]):
        res = self.chat(messages, response_format={"type": "json_object"})
        try:
            data = json.loads(res.text)
        except json.JSONDecodeError as exc:
            raise DeepSeekError("invalid_response", f"模型输出不是 JSON: {exc}", retryable=False) from exc
        try:
            return schema.model_validate(data), res
        except ValidationError as exc:
            raise DeepSeekError("invalid_response", f"输出不符合 schema: {exc.error_count()} 处错误",
                                retryable=False) from exc

    def sent_text(self) -> str:
        """把发出去的所有内容拼成一串，供泄漏测试做子串断言。"""
        return json.dumps(self.calls, ensure_ascii=False)

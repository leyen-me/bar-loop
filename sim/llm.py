# -*- coding: utf-8 -*-
"""OpenAI-compatible chat/completions client (stdlib only).

Configuration comes from environment variables (a local `.env` file at the
project root is loaded automatically if present):

    SIM_LLM_BASE_URL   API base URL (default: https://api.openai.com/v1)
                       also falls back to OPENAI_BASE_URL
    SIM_LLM_API_KEY    API key (optional for local servers)
                       also falls back to OPENAI_API_KEY
    SIM_LLM_MODEL      model id (default: gpt-4o-mini)
    SIM_LLM_PROVIDER   provider label used in run names / "provider/model" specs
    SIM_CONTEXT_LIMIT  context window in tokens (default: 128000)
"""
import json
import os
import time
import urllib.error
import urllib.request

from .config import load_dotenv

load_dotenv()

DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_PROVIDER = "openai"
DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_CONTEXT_LIMIT = 128000


def _env(*names, default=None):
    """First non-empty environment variable among *names*."""
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return default


def resolve_endpoint(model=None):
    """Return (base_url, api_key, provider, model_id).

    *model* may be "provider/model" where the prefix matches SIM_LLM_PROVIDER
    (or DEFAULT_PROVIDER); the prefix is then stripped. Slashes in other model
    ids (e.g. "meta-llama/Llama-3") are kept as part of the model id.
    """
    provider = _env("SIM_LLM_PROVIDER", default=DEFAULT_PROVIDER)
    model_id = model or _env("SIM_LLM_MODEL", default=DEFAULT_MODEL)
    if "/" in model_id:
        prefix, rest = model_id.split("/", 1)
        if prefix == provider:
            model_id = rest
    base_url = _env("SIM_LLM_BASE_URL", "OPENAI_BASE_URL", default=DEFAULT_BASE_URL)
    api_key = _env("SIM_LLM_API_KEY", "OPENAI_API_KEY", default="")
    return base_url.rstrip("/"), api_key, provider, model_id


def resolve_context_limit(provider=None, model=None):
    """Context window size in tokens: SIM_CONTEXT_LIMIT > DEFAULT_CONTEXT_LIMIT."""
    value = _env("SIM_CONTEXT_LIMIT")
    if value:
        try:
            return int(value)
        except ValueError:
            pass
    return DEFAULT_CONTEXT_LIMIT


class LLMClient:
    def __init__(self, model=None, base_url=None, api_key=None, temperature=0.0,
                 max_tokens=4096, timeout=300, max_retries=8):
        r_url, r_key, self.provider, self.model = resolve_endpoint(model)
        self.base_url = (base_url or r_url).rstrip("/")
        self.api_key = api_key or r_key
        self.context_limit = resolve_context_limit(self.provider, self.model)
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.max_retries = max_retries

    def chat(self, messages, max_tokens=None, temperature=None, tools=None, tool_choice=None):
        """调用 /chat/completions，返回 {content, reasoning, tool_calls, usage, latency_s, finish_reason}。

        tools: OpenAI 工具 schema 列表；传入后模型可以返回 tool_calls（[{id, name, arguments}]）。
        """
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature if temperature is None else temperature,
            "max_tokens": self.max_tokens if max_tokens is None else max_tokens,
            "stream": False,
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = tool_choice or "auto"
        data = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key

        last_err = None
        for attempt in range(self.max_retries):
            req = urllib.request.Request(self.base_url + "/chat/completions", data=data, headers=headers)
            t0 = time.time()
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                msg = payload["choices"][0]["message"]
                tool_calls = []
                for tc in (msg.get("tool_calls") or []):
                    fn = tc.get("function") or {}
                    tool_calls.append({
                        "id": tc.get("id") or f"call_{len(tool_calls)}",
                        "name": fn.get("name") or "",
                        "arguments": fn.get("arguments") or "{}",
                    })
                return {
                    "content": msg.get("content") or "",
                    "reasoning": msg.get("reasoning_content") or msg.get("reasoning") or "",
                    "tool_calls": tool_calls,
                    "usage": payload.get("usage") or {},
                    "finish_reason": payload["choices"][0].get("finish_reason"),
                    "latency_s": round(time.time() - t0, 2),
                }
            except urllib.error.HTTPError as ex:
                detail = ""
                try:
                    detail = ex.read().decode("utf-8", "replace")[:300]
                except Exception:
                    pass
                last_err = f"HTTP {ex.code}: {detail}"
                if ex.code in (400, 401, 403, 404):
                    break  # 请求本身有问题，重试无意义
            except Exception as ex:  # 超时 / 断连 / 解析错误
                last_err = f"{type(ex).__name__}: {ex}"
            time.sleep(min(2 ** attempt, 30))  # 1+2+4+8+16+30+30 ≈ 91s，扛住临时断连/限流
        raise RuntimeError(f"LLM 调用失败（{self.model}）：{last_err}")

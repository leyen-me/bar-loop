# -*- coding: utf-8 -*-
"""OpenAI 兼容的 chat/completions 客户端（仅标准库），配置默认读取 opencode.json 的 llama provider。

优先级：显式参数 > 环境变量 SIM_LLM_BASE_URL / SIM_LLM_API_KEY / SIM_LLM_MODEL > ~/.config/opencode/opencode.json
"""
import json
import os
import time
import urllib.error
import urllib.request

OPENCODE_CONFIG = os.path.join(os.path.expanduser("~"), ".config", "opencode", "opencode.json")
DEFAULT_PROVIDER = "llama"
DEFAULT_MODEL = "qwen4-35b-a3b-gsq-rco-q3_k"


def resolve_endpoint(model=None):
    """返回 (base_url, api_key, provider, model_id)。模型可写成 'provider/model' 或裸模型名。"""
    providers = {}
    if os.path.exists(OPENCODE_CONFIG):
        with open(OPENCODE_CONFIG, encoding="utf-8") as f:
            providers = json.load(f).get("providers", {})

    model = model or os.environ.get("SIM_LLM_MODEL") or DEFAULT_MODEL
    provider = DEFAULT_PROVIDER
    if "/" in model:
        p, m = model.split("/", 1)
        if p in providers:
            provider, model = p, m

    settings = providers.get(provider, {}).get("settings", {})
    base_url = os.environ.get("SIM_LLM_BASE_URL") or settings.get("baseURL")
    api_key = os.environ.get("SIM_LLM_API_KEY") or settings.get("apiKey")
    if not base_url:
        raise RuntimeError(f"找不到 provider {provider!r} 的 baseURL，请在 opencode.json 配置或设置 SIM_LLM_BASE_URL")
    return base_url.rstrip("/"), api_key or "", provider, model


def resolve_context_limit(provider=None, model=None):
    """上下文窗口大小（tokens）：环境变量 SIM_CONTEXT_LIMIT > opencode.json 的 models.<id>.limit.context > 1,048,576。"""
    if os.environ.get("SIM_CONTEXT_LIMIT"):
        try:
            return int(os.environ["SIM_CONTEXT_LIMIT"])
        except ValueError:
            pass
    try:
        with open(OPENCODE_CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
        p = cfg.get("providers", {}).get(provider or DEFAULT_PROVIDER, {})
        c = ((p.get("models") or {}).get(model or "", {}).get("limit") or {}).get("context")
        if c:
            return int(c)
    except Exception:
        pass
    return 1048576


class LLMClient:
    def __init__(self, model=None, base_url=None, api_key=None, temperature=0.0,
                 max_tokens=4096, timeout=300, max_retries=4):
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
            time.sleep(min(2 ** attempt, 15))
        raise RuntimeError(f"LLM 调用失败（{self.model}）：{last_err}")

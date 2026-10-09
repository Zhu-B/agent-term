# -*- coding: utf-8 -*-
r"""provider.py — LLM provider 层: 读 providers.json, urllib 非流式调用, 抹平家差异.

家法(与作者其它工具 stock/gant 系一脉相承):
  - key 只读环境变量(providers.json 每家的 key_env 字段), 绝不落盘;
    无 key = available=False 不崩, 由入口层给指引.
  - urllib.request 直连 OpenAI 兼容 /chat/completions, 非流式, 120s 超时,
    失败返回 None 并留 last_error(调用方决定重试/降级).
  - 所有 open() 显式 encoding="utf-8".

关键设计: build_payload 与 send 分成两截 —— agent 拿到 payload 先落 trace 再发送,
中间这道缝就是 M6 实验旋钮(temperature/effort/...)的注入点, 发了什么 trace 里全有.

内部消息规范形 = OpenAI chat 格式(规范形=wire 形, 免来回转换丢信息;
Anthropic 适配器是 M6 的活, 到时在本层做双向转换).
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

# ------ Config ------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROVIDERS_CHAIN = [
    os.environ.get("AT_PROVIDERS"),                       # 显式覆盖
    os.path.join(BASE_DIR, "providers.json"),             # 仓库本地配置(gitignore, 见 example)
    os.path.join(os.path.expanduser("~"), "providers.json"),  # 用户主目录共享配置
]
TIMEOUT = 120


def load_providers() -> dict:
    """按候选链找 providers.json(家法: 链式取值), 读成 {name: Provider}."""
    for path in PROVIDERS_CHAIN:
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
            return {name: Provider(name, item) for name, item in cfg.items()}
    return {}


class ChatResult:
    """一次调用的规范形结果 —— 所有 provider 家差异在此抹平."""

    def __init__(self, message, usage, finish_reason, latency_ms, raw,
                 reasoning=None, cached=False):
        self.message = message          # 规范形 assistant 消息(可能带 tool_calls)
        self.usage = usage              # {"prompt_tokens","completion_tokens","total_tokens"}
        self.finish_reason = finish_reason  # "stop" | "tool_calls" | "length" | ...
        self.latency_ms = latency_ms
        self.raw = raw                  # 原始响应 JSON 整体(插桩证据, 走 raw_sink 落盘)
        self.reasoning = reasoning      # DeepSeek-R1 系剥出来的 reasoning_content
        self.cached = cached            # AT_CACHE 回放命中(usage 记账单列, 不混算)


# 连接路线: host → "direct" | "proxy". 实测坑(2026-10-09 面板首用翻车):
# Windows 的 urllib 默认读注册表系统代理, 本地代理客户端挂着时会把
# open.bigmodel.cn 这类国内端点也打进代理 → SSL UNEXPECTED_EOF.
# 策略: 直连优先, 网络层失败(SSL/URLError/超时)才回退系统代理, 按 host 记忆
# —— 国内端点直连秒过, openrouter 等外国端点直连必败自然落代理.
_ROUTE: dict = {}


def _open(req, timeout):
    proxies = urllib.request.getproxies()
    host = req.host
    route = _ROUTE.get(host)
    plans = [True, False] if route == "proxy" else [False, True]   # 记忆只定顺序不锁死
    last = None
    for use_proxy in plans:
        handler = urllib.request.ProxyHandler(proxies if use_proxy else {})
        opener = urllib.request.build_opener(handler)
        try:
            r = opener.open(req, timeout=timeout)
            _ROUTE[host] = "proxy" if use_proxy else "direct"
            return r
        except urllib.error.HTTPError:
            raise                            # HTTP 层错误=网络已通, 语义交给上层
        except Exception as ex:              # 网络层失败 → 换路线
            last = ex
    raise last


class Provider:
    def __init__(self, name, item):
        self.name = name
        self.base_url = (item.get("base_url") or "").rstrip("/")
        self.model = item.get("model") or ""
        self.family = item.get("family") or ""
        self.price_in = item.get("price_in")
        self.price_out = item.get("price_out")
        self.key_env = item.get("key_env") or ""
        self.key = os.environ.get(self.key_env) or None if self.key_env else None
        self.available = self.key is not None
        self.last_error = ""

    # ------ Payload seam ------
    def build_payload(self, messages, tools=None, **extra):
        payload = {"model": self.model, "messages": messages}
        if tools:
            # 空 tools 数组整键不发 —— 有的端点对 [] 直接 400
            payload["tools"] = tools
        payload.update(extra)   # M6 旋钮从这里进, trace 全量可见
        return payload

    def send(self, payload):
        """POST /chat/completions. 失败返回 None(家法), 细节在 self.last_error."""
        url = self.base_url + "/chat/completions"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = "Bearer " + self.key
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        t0 = time.time()
        try:
            with _open(req, TIMEOUT) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as ex:
            try:
                detail = ex.read().decode("utf-8", "replace")[:300]
            except Exception:
                detail = ""
            self.last_error = "HTTP %s: %s" % (ex.code, detail)
            return None
        except Exception as ex:
            self.last_error = "%s: %s" % (type(ex).__name__, ex)
            return None
        try:
            return self._parse(data, int((time.time() - t0) * 1000))
        except Exception as ex:
            self.last_error = "bad response shape: %s: %s" % (type(ex).__name__, ex)
            return None

    # ------ Normalize ------
    def _parse(self, data, latency_ms):
        choices = data.get("choices") or []
        if not choices:
            raise ValueError("empty choices")
        choice = choices[0]
        msg, reasoning = _normalize(choice.get("message") or {})
        return ChatResult(message=msg,
                          usage=data.get("usage") or {},
                          finish_reason=choice.get("finish_reason") or "",
                          latency_ms=latency_ms,
                          raw=data,
                          reasoning=reasoning)


def _normalize(msg):
    """wire 形 assistant 消息 → 规范形. 返回 (message, reasoning).

    已知家差异(计划风险清单 #3 的坑位):
      - tool_calls[].function.arguments 是 JSON *字符串*, 可能截断/坏 JSON
        → 这里不解析, 原样保留(宽容解析放 tools.dispatch, 坏 JSON 变 error ToolRet
          回喂模型自纠, 不崩).
      - glm-4-flash 偶发 tool_call 不带 id → 自造 call_<ts>_<i>, assistant 消息与
        后续 tool 回填消息两侧都用它(不修这个, 下一轮 400).
      - DeepSeek-R1 系多 reasoning_content → 剥离出消息(官方要求不要回传), 单独给
        ChatResult.reasoning, trace 的 raw 里仍有原件.
      - content 为 None(纯 tool_call 轮) → 置 "".
    """
    reasoning = msg.get("reasoning_content") or None
    out = {"role": "assistant", "content": msg.get("content") or ""}
    calls = []
    for i, tc in enumerate(msg.get("tool_calls") or []):
        fn = tc.get("function") or {}
        calls.append({
            "id": tc.get("id") or "call_%d_%d" % (int(time.time() * 1000) % 1000000, i),
            "type": "function",
            "function": {"name": fn.get("name") or "",
                         "arguments": fn.get("arguments") or ""},
        })
    if calls:
        out["tool_calls"] = calls
    return out, reasoning


# ------ Probe ------
def probe(providers, name) -> str:
    """单 provider 连通探针(api_probe.py 的 urllib 化): 打一轮 'ping', 返回人话结论."""
    p = providers.get(name)
    if p is None:
        return "%s: providers.json 里没有这家" % name
    if not p.available:
        return "%s: 环境变量 %s 未设置(无 key 不花钱, 也不发请求)" % (name, p.key_env)
    payload = p.build_payload([{"role": "user", "content": "ping. 只回一个 pong, 别多说."}])
    r = p.send(payload)
    if r is None:
        return "%s: FAIL %s" % (name, p.last_error)
    return "%s: ok · %s · %.1fs · in=%s out=%s · 回复: %s" % (
        name, p.model, r.latency_ms / 1000.0,
        r.usage.get("prompt_tokens", "?"), r.usage.get("completion_tokens", "?"),
        (r.message.get("content") or "").strip()[:60])

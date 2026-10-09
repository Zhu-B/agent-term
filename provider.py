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

# ------ 本地 key 库(M8 前端导入功能引入; 家法修订并收窄) ------
# 原文"key 只读环境变量绝不落盘"收窄为: key 绝不进 仓库/trace/事件流/网络上传.
# GUI 导入的 key 存用户主目录 ~/.agent-term/keys.json(仓库外);
# 优先级 = 环境变量 > 本地库(环境变量在场时本地库同名 key 不生效).
KEY_STORE = os.path.join(os.path.expanduser("~"), ".agent-term", "keys.json")


def load_key_store() -> dict:
    try:
        with open(KEY_STORE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_key(name: str, key: str) -> str:
    """把 key 写进本地库(仓库外), 返回库路径. 空 key = 删除该家条目."""
    os.makedirs(os.path.dirname(KEY_STORE), exist_ok=True)
    store = load_key_store()
    if key and key.strip():
        store[name] = key.strip()
    else:
        store.pop(name, None)
    with open(KEY_STORE, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    return KEY_STORE


def delete_key(name: str) -> None:
    save_key(name, "")


def key_source(p) -> str:
    """该 provider 当前 key 来源: "env" | "store" | ""(未配置)."""
    if p.key_env and os.environ.get(p.key_env):
        return "env"
    return "store" if getattr(p, "key_from_store", False) else ""


# ------ 本地模型库(M8.1 模型页: 用户自增的模型档位) ------
# 两类条目(都在 ~/.agent-term/models.json, 仓库外):
#   ① 家内档位: {"provider": 家名(providers.json 里的), "model": 型号}
#      —— 连接配置(endpoint/key_env)仍以 providers.json 为准, 不复制.
#   ② 中转站:   {"provider": "custom", "label": 名称, "base_url": "https://…/v1",
#                "key": "sk-…", "model": 型号, "family": "OpenAI-compat"(可选)}
#      —— 自带连接配置与 key(OpenAI 兼容协议的中转都走这个).
MODELS_STORE = os.path.join(os.path.expanduser("~"), ".agent-term", "models.json")

# ------ 用户偏好(M8.4: 默认家/档) ------
# "设为默认"写这里 —— providers.json 是共享配置(课题实验也在消费), 本程序不自动改写它.
SETTINGS_STORE = os.path.join(os.path.expanduser("~"), ".agent-term", "settings.json")


def load_settings() -> dict:
    try:
        with open(SETTINGS_STORE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def set_default_model(provider: str, model: str) -> None:
    """把 (家, 型号) 设为用户默认: 家成为优先选家, 型号为该家默认档."""
    os.makedirs(os.path.dirname(SETTINGS_STORE), exist_ok=True)
    s = load_settings()
    s["preferred_provider"] = provider
    s.setdefault("defaults", {})[provider] = model
    with open(SETTINGS_STORE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)


def load_models() -> list:
    try:
        with open(MODELS_STORE, encoding="utf-8") as f:
            data = json.load(f)
        return [m for m in data.get("models", [])
                if isinstance(m, dict) and m.get("provider") and m.get("model")]
    except Exception:
        return []


def save_models(models: list) -> None:
    os.makedirs(os.path.dirname(MODELS_STORE), exist_ok=True)
    with open(MODELS_STORE, "w", encoding="utf-8") as f:
        json.dump({"models": models}, f, ensure_ascii=False, indent=2)


def add_model(provider: str, model: str, **extra) -> None:
    model = model.strip()
    entry = {"provider": provider, "model": model}
    entry.update({k: v for k, v in extra.items() if v})
    models = load_models()
    if model and entry not in models:
        models.append(entry)
        save_models(models)


def delete_model(provider: str, model: str, label: str = "") -> None:
    def keep(m):
        if m["provider"] != provider or m["model"] != model:
            return True
        if label and m.get("label") != label:
            return True     # 同 (custom, model) 多条时只删指定 label 的
        return False
    save_models([m for m in load_models() if keep(m)])


def custom_providers() -> dict:
    """把模型库里的中转站条目物化成 Provider(label 为家名), 与官方家同构."""
    out = {}
    for m in load_models():
        if m.get("provider") == "custom" and m.get("base_url"):
            name = m.get("label") or ("中转-" + m["model"])
            p = Provider(name, {"base_url": m["base_url"], "model": m["model"],
                                "family": m.get("family") or "OpenAI-compat",
                                "key_env": ""})
            if m.get("key"):
                p.key, p.available = m["key"], True
                p.key_from_store = True   # 口径: 非环境变量来源都算"本地"
            out[name] = p
    return out


def load_providers() -> dict:
    """按候选链找 providers.json(家法: 链式取值), 读成 {name: Provider};
    env key 之外, 再用本地 key 库补齐缺 key 的家(GUI 导入的 key 生效处)."""
    for path in PROVIDERS_CHAIN:
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
            providers = {name: Provider(name, item) for name, item in cfg.items()}
            store = load_key_store()
            for p in providers.values():
                if p.key is None and store.get(p.name):
                    p.key = store[p.name]
                    p.available = True
                    p.key_from_store = True
            providers.update(custom_providers())   # 中转站条目一并成为可选家
            return providers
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
        self.key_from_store = False   # key 来自本地 key 库(GUI 导入)时为 True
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


def fetch_models(p, timeout: int = 30) -> list:
    """该家真实可调型号清单: GET {base_url}/models (OpenAI 兼容; deepseek/glm 实测可用).

    返回去重保序的 id 列表; 网络/形状异常原样上抛, 由 UI 层显示原因 + 重试."""
    req = urllib.request.Request(p.base_url + "/models")
    if p.key:
        req.add_header("Authorization", "Bearer " + p.key)
    with _open(req, timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    out, seen = [], set()
    for m in (data.get("data") or []):
        mid = m.get("id") if isinstance(m, dict) else None
        if mid and mid not in seen:
            seen.add(mid)
            out.append(mid)
    if not out:
        raise ValueError("响应里没有 data[].id 模型清单")
    return out

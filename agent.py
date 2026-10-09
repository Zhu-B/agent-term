# -*- coding: utf-8 -*-
"""agent.py — agent 主循环: LLM → tool_calls → 执行回填 → 再循环, 直到无 tool_calls.

对应 Claude Code 的 agent loop 子系统(学习复刻参照系之一).

循环不变量(红线):
  1. 每个 tool_call_id 必须有配对的 role=tool 消息 —— 中断/失败路径也要补齐,
     否则下一轮请求直接 400(OpenAI 协议硬约束); Ctrl+C 也走 _fixup 补齐后再收工.
  2. 工具错误一律变 error ToolRet 回喂模型自纠(tools.py 的约定), 本层不再捕获.
  3. payload 先 build 后 send, 中间的缝落 trace —— 将来实验旋钮在这里注入.

M1 增: session 挂钩 —— 每条进 messages 的消息同步落 transcript(断电可续);
preload 参数支持 resume 时把旧会话消息整体搬进来(不再注系统提示词, 旧会话自带).
"""
from __future__ import annotations

import os
import time

import instr
import knobs as knobs_mod
import tools
from instr import payload_sha1, sha1_text

MAX_ITERS = 25      # 熔断: 防模型无限调工具烧钱
RETRIES = 2         # provider.send 失败重试次数(共 1+RETRIES 次尝试)
BACKOFF = 2.0       # 退避基数: 2s, 4s


class AbortFlag:
    """Ctrl+C 的载体. M0 是骨架: 循环点检查; M1 的 REPL 由 KeyboardInterrupt 兜底."""

    def __init__(self):
        self.stop = False

    def set(self):
        self.stop = True


class TurnSummary:
    def __init__(self, iterations, usage_total, aborted, final_text, error=""):
        self.iterations = iterations
        self.usage_total = usage_total
        self.aborted = aborted
        self.final_text = final_text
        self.error = error


class AgentLoop:
    def __init__(self, provider, registry, bus, sysprompt="", max_iters=MAX_ITERS,
                 cwd=None, session=None, preload=None, perms=None, knobs=None):
        self.provider = provider
        self.registry = registry
        self.bus = bus
        self.max_iters = max_iters
        self.knobs = knobs if knobs is not None else {}   # 同一 dict 引用: REPL /knob 原地改
        self.abort = AbortFlag()
        self.perms = perms
        self.ctx = tools.ToolCtx(cwd=cwd or os.getcwd(), abort=self.abort, perms=perms,
                                 bus=bus)
        self.session = session
        self.use_cache = os.environ.get("AT_CACHE") == "1"   # 显式回放模式, 默认关
        self.messages = []
        if preload:
            self.messages = list(preload)   # resume: 旧会话消息原样搬入, 不再注系统提示词
        elif sysprompt:
            self._append({"role": "system", "content": sysprompt})

    # ------ Message bookkeeping ------
    def _append(self, msg):
        self.messages.append(msg)
        if self.session is not None:
            try:
                self.session.append("message", msg)
            except Exception:
                pass  # transcript 落盘失败不伤主流程

    # ------ Main loop ------
    def run_turn(self, user_text):
        self._append({"role": "user", "content": user_text})
        self.bus.emit("turn_start", user_text=user_text)

        usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        final_text, error, aborted = "", "", False
        iterations = 0

        try:
            while iterations < self.max_iters:
                if self.abort.stop:
                    aborted = True
                    break

                iterations += 1
                if iterations == self.max_iters:
                    # 熔断: 最后一轮强制要结论, 不再给工具发挥空间
                    self._append({"role": "user",
                                  "content": "[系统提示] 已达到迭代上限, 停止调用工具, 直接给出最终结论."})

                result = self._call_llm()
                if result is None:
                    error = self.provider.last_error
                    # 补一条 assistant 消息兜住对话结构, 避免 transcript 尾部悬挂 tool 消息
                    self._append({"role": "assistant",
                                  "content": "(llm 调用失败, 本轮中止: %s)" % error})
                    break

                self._append(result.message)
                for k in usage_total:
                    usage_total[k] += (result.usage or {}).get(k, 0) or 0

                calls = result.message.get("tool_calls") or []
                if not calls:
                    final_text = result.message.get("content") or ""
                    break

                if self._run_tool_calls(calls):
                    aborted = True
                    break
        except KeyboardInterrupt:
            # Ctrl+C: transcript 结构完整性优先(红线 1), 补齐配对再收工
            aborted = True
            self._fixup_after_interrupt()

        summary = TurnSummary(iterations, usage_total, aborted, final_text, error)
        self.bus.emit("turn_end", iterations=iterations, usage_total=usage_total,
                      aborted=aborted, error=error)
        return summary

    # ------ Pieces ------
    def _call_llm(self):
        """build → trace → send(带退避重试). 发出去的 payload 与回来的响应都全量落事件.
        AT_CACHE=1 时先查回放缓存(同 payload 命中历史响应, 不发网络, usage 记账单列)."""
        payload = self.provider.build_payload(
            self.messages, tools=self.registry.schemas() or None)
        # M6 旋钮缝: build 与 send 之间注入 —— payload 带旋钮落 trace,
        # record 并进事件, 研究扫描不用重解 payload。
        payload, knob_record = knobs_mod.apply(payload, self.knobs,
                                               getattr(self.provider, "family", ""))
        sha = payload_sha1(payload)
        self.bus.emit("llm_request", provider=self.provider.name,
                      model=self.provider.model, payload=payload,
                      payload_sha1=sha, knobs=knob_record)
        if self.use_cache:
            hit = instr.cache_get(sha)
            if hit is not None:
                try:
                    result = self.provider._parse(hit, 0)
                    result.cached = True
                except Exception:
                    result = None
                if result is not None:
                    self.bus.emit("llm_response", provider=self.provider.name,
                                  model=self.provider.model, message=result.message,
                                  usage=result.usage, finish_reason=result.finish_reason,
                                  latency_ms=0, cached=True, _raw=hit)
                    return result
        for attempt in range(RETRIES + 1):
            result = self.provider.send(payload)
            if result is not None:
                if self.use_cache:
                    instr.cache_put(sha, result.raw)
                self.bus.emit("llm_response", provider=self.provider.name,
                              model=self.provider.model, message=result.message,
                              usage=result.usage, finish_reason=result.finish_reason,
                              latency_ms=result.latency_ms, cached=result.cached,
                              _raw=result.raw)
                return result
            self.bus.emit("error", where="provider.send",
                          repr_=self.provider.last_error, attempt=attempt)
            if attempt < RETRIES:
                time.sleep(BACKOFF * (2 ** attempt))
        return None

    def _run_tool_calls(self, calls) -> bool:
        """逐个执行 tool_call 并回填. 返回 True 表示被中断(红线 1: 配对必须补齐)."""
        for tc in calls:
            call_id = tc.get("id") or ""
            fn = tc.get("function") or {}
            name = fn.get("name") or ""
            args_raw = fn.get("arguments") or ""
            self.bus.emit("tool_call", name=name, args_raw=args_raw, call_id=call_id)
            t0 = time.time()
            ret = self._gate_and_dispatch(name, args_raw)
            duration_ms = int((time.time() - t0) * 1000)
            self.bus.emit("tool_result", call_id=call_id, ok=ret.ok,
                          content_len=len(ret.content), content_sha1=sha1_text(ret.content),
                          duration_ms=duration_ms, truncated=ret.truncated,
                          _content=ret.content)
            # 红线 1: 无论 ok/err/中断, 每个 call_id 都配对一条 tool 消息
            self._append({"role": "tool", "tool_call_id": call_id,
                          "content": ret.content})
            if self.abort.stop:
                return True
        return False

    def _gate_and_dispatch(self, name, args_raw):
        """M2 权限门: 过门才执行; 拒绝不是异常 —— 拒绝消息作为 error ToolRet 回喂模型自纠."""
        if self.perms is None:
            return self.registry.dispatch(name, args_raw, self.ctx)
        tool = self.registry.get(name) or {"name": name, "risk": "write"}
        _, parsed = tools.parse_args(args_raw)
        verdict, by = self.perms.decide(tool, parsed)
        self.bus.emit("perm_decision", name=name, decision=verdict, allowed_by=by)
        if verdict == "allow":
            return self.registry.dispatch(name, args_raw, self.ctx)
        return tools.ToolRet(False, "权限拒绝(%s): 本次 %s 调用未被允许. "
                                  "不要原样重试, 换只读途径或向用户说明." % (by, name))

    def _fixup_after_interrupt(self):
        """中断后修消息列: 未配对的 tool_call 补 aborted, 收尾一条 assistant 说明."""
        last_as = None
        for m in reversed(self.messages):
            if m.get("role") == "assistant" and m.get("tool_calls"):
                last_as = m
                break
        if last_as is not None:
            start = self.messages.index(last_as)
            paired = {m.get("tool_call_id") for m in self.messages[start:]
                      if m.get("role") == "tool"}
            for tc in last_as["tool_calls"]:
                if tc.get("id") not in paired:
                    self._append({"role": "tool", "tool_call_id": tc["id"],
                                  "content": "aborted by user"})
        self._append({"role": "assistant", "content": "(用户中断了本轮操作)"})

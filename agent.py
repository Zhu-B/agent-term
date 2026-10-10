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

import json
import os
import re
import time

import instr
import knobs as knobs_mod
import prompts as prompts_mod
import session as session_mod
import tools
from instr import payload_sha1, sha1_text

MAX_ITERS = 25      # 熔断: 防模型无限调工具烧钱
RETRIES = 2         # provider.send 失败重试次数(共 1+RETRIES 次尝试)
BACKOFF = 2.0       # 退避基数: 2s, 4s

COMPACT_MIN_CHARS = 2000            # 会话小于此规模不压(摘要也花钱, 不做亏本买卖)
AUTOCOMPACT_ENV = "AT_AUTOCOMPACT_TOK"
AUTOCOMPACT_DEFAULT = 80000         # 默认水位线(prompt tokens); 0=关闭

SUMMARIZER_PROMPT = (
    "你是会话压缩器. 把给定的 agent 对话历史压缩成一份'接续摘要', 供同一个 agent "
    "无损接续工作. 必须保留: 用户的目标与偏好指示 / 已做的关键决定及其理由 / "
    "涉及到的文件路径与命令 / 工具核实过的事实与数字 / 未完成事项与下一步. "
    "丢弃: 寒暄 / 失败尝试的细节(只留'试过X不行'一句) / 工具原始输出的原文. "
    "用中文条目式输出, 不超过 1200 字, 不要调用任何工具."
)

MEMORY_DIGEST_PROMPT = (
    "你是记忆整理器. 根据本轮对话与现有记忆卡清单, 判断有没有值得跨会话长期保留的"
    "新事实或对既有卡的更新 —— 用户偏好与长期指示 / 项目背景与关键决定 / 本轮核实过"
    "的稳定事实. 只在确有价值时输出, 格式严格:\n"
    "【记忆】标题(与现有卡同名 = 更新那张卡)\n"
    "内容(可多行, 写给未来会话读)\n"
    "【/记忆】\n"
    "可输出多个块; 没有值得存的只回\"无\". 不要存: 临时任务细节 / 一次性上下文 / 寒暄."
)

_MEM_BLOCK = re.compile(r"【记忆】(.+?)\n(.*?)【/记忆】", re.S)


def parse_memory_blocks(text):
    """整理器输出 → [(标题, 内容)]; 不含块/空块 → []."""
    out = []
    for m in _MEM_BLOCK.finditer(text or ""):
        title, content = m.group(1).strip(), m.group(2).strip()
        if title and content:
            out.append((title, content))
    return out


def _render_for_summary(messages):
    """把消息列渲染成给摘要器的纯文本(tool_calls/长内容都裁剪)."""
    lines = []
    for m in messages:
        role = m.get("role", "?")
        if role == "tool":
            content = (m.get("content") or "")[:300]
            lines.append("tool[%s]: %s" % (m.get("tool_call_id", ""), content))
            continue
        text = (m.get("content") or "")[:2000]
        calls = m.get("tool_calls") or []
        if calls:
            rendered = "; ".join("%s(%s)" % (
                (c.get("function") or {}).get("name", ""),
                ((c.get("function") or {}).get("arguments") or "")[:200])
                for c in calls)
            text = (text + " " if text else "") + "[调用 " + rendered + "]"
        lines.append("%s: %s" % (role, text))
    return "\n".join(lines)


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
                 cwd=None, session=None, preload=None, perms=None, knobs=None,
                 todos=None, stream=False, auto_memory=False):
        self.provider = provider
        self.registry = registry
        self.bus = bus
        self.max_iters = max_iters
        self.stream = stream   # M6: SSE 流式(loop 级开关; compact 摘要调用恒非流式)
        self.auto_memory = auto_memory   # M9.3: 轮末自动记忆(前端默认开; runlab 恒关)
        self.knobs = knobs if knobs is not None else {}   # 同一 dict 引用: REPL /knob 原地改
        self.abort = AbortFlag()
        self.perms = perms
        self.ctx = tools.ToolCtx(cwd=cwd or os.getcwd(), abort=self.abort, perms=perms,
                                 bus=bus, session=session)
        if todos:
            self.ctx.todos = list(todos)    # M7: resume/compact 恢复任务清单
        self.session = session
        self.use_cache = os.environ.get("AT_CACHE") == "1"   # 显式回放模式, 默认关
        try:
            self.autocompact_tokens = int(os.environ.get(AUTOCOMPACT_ENV,
                                                         AUTOCOMPACT_DEFAULT))
        except ValueError:
            self.autocompact_tokens = AUTOCOMPACT_DEFAULT
        self._last_prompt_tokens = 0        # 水位线依据: 最近一次请求的 prompt_tokens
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
        # M7 水位管理: 上一轮请求超线则先压缩再接新话(每轮最多一次, 压不下去也继续)
        if self.autocompact_tokens and self._last_prompt_tokens >= self.autocompact_tokens:
            stats, err = self.compact()
            self.bus.emit("auto_compact", stats=stats,
                          note=err or "auto compacted before turn")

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
                self._last_prompt_tokens = (result.usage or {}).get("prompt_tokens") or 0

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
        if self.auto_memory and not aborted and final_text:
            try:
                self._memory_digest()
            except Exception:
                pass        # 记忆整理崩了不能伤主流程
        return summary

    # ------ 轮末自动记忆(M9.3) ------
    def _memory_digest(self):
        """每轮回复完用户后自动整理记忆: 一次小调用(无工具不注旋钮, 同 compact
        摘要的'内部机械处置'口径)提取本轮值得长期保留的事实 → 写卡(同名覆写=更新).
        事件全带 internal="memory_digest" 标记: UI 不渲染, trace 可分辨(研究口径);
        每张卡照发 memory_write 事件 → 聊天流"已存记忆卡"提示与卡列刷新复用同一条路."""
        import memory as memory_mod
        try:
            cards = memory_mod.list_cards()
        except Exception:
            cards = []
        titles = ", ".join(c["title"] for c in cards) or "(空)"
        user_text = ""
        for m in reversed(self.messages):
            if m.get("role") == "user":
                user_text = (m.get("content") or "")[:1500]
                break
        final = ""
        for m in reversed(self.messages):
            if m.get("role") == "assistant" and m.get("content"):
                final = m["content"][:1500]
                break
        msgs = [{"role": "system", "content": MEMORY_DIGEST_PROMPT},
                {"role": "user",
                 "content": "现有记忆卡: %s\n\n本轮对话:\n用户: %s\n\n助手最终回复: %s"
                            % (titles, user_text, final)}]
        payload = self.provider.build_payload(msgs, tools=None)
        self.bus.emit("llm_request", provider=self.provider.name,
                      model=self.provider.model, payload=payload,
                      payload_sha1=payload_sha1(payload),
                      internal="memory_digest")
        result = self.provider.send(payload)
        if result is None:
            self.bus.emit("memory_digest", cards=[], err=self.provider.last_error)
            return
        self.bus.emit("llm_response", provider=self.provider.name,
                      model=self.provider.model, message=result.message,
                      usage=result.usage, finish_reason=result.finish_reason,
                      latency_ms=result.latency_ms, cached=result.cached,
                      _raw=result.raw, internal="memory_digest")
        written = []
        for title, content in parse_memory_blocks(result.message.get("content") or ""):
            t = memory_mod.write_card(title, content)
            if t:
                self.bus.emit("memory_write", title=t,
                              overwritten=any(c["title"] == t for c in cards))
                written.append(t)
        self.bus.emit("memory_digest", cards=written, usage=result.usage or {})

    # ------ Compact (M5 落地于 at.py, M7 下沉为本方法: 手动/自动共用一条路) ------
    def compact(self, min_chars=COMPACT_MIN_CHARS):
        """上下文压缩, messages **原地**替换(自动/手动共用; loop 引用不变):

        摘要调用(无工具, 不注旋钮=内部机械非实验处置, 事件走本总线照常记账) →
        新消息 = [重建的系统提示词(AGENT.md 重新发现), 前情摘要] →
        transcript 轮转(旧档改名 .pre-compact 保留, 同 sid 新文件记 compact meta
        并重放压缩后消息与当前 todo 清单). 返回 (stats, ""); 失败 (None, 原因)."""
        msgs = self.messages
        chars = sum(len(json.dumps(m, ensure_ascii=False)) for m in msgs)
        if len(msgs) < 4 or chars < min_chars:
            return None, "会话还小(%d 条 / %d 字符 < %d), 不值得压缩" % (
                len(msgs), chars, min_chars)

        sum_msgs = [{"role": "system", "content": SUMMARIZER_PROMPT},
                    {"role": "user",
                     "content": "把以下 agent 对话历史压缩成接续摘要:\n\n"
                                + _render_for_summary(msgs)}]
        payload = self.provider.build_payload(sum_msgs, tools=None)
        sha = payload_sha1(payload)
        self.bus.emit("llm_request", provider=self.provider.name,
                      model=self.provider.model, payload=payload, payload_sha1=sha)
        result = self.provider.send(payload)
        if result is None:
            return None, "摘要调用失败: %s (会话未动)" % self.provider.last_error
        self.bus.emit("llm_response", provider=self.provider.name,
                      model=self.provider.model, message=result.message,
                      usage=result.usage, finish_reason=result.finish_reason,
                      latency_ms=result.latency_ms, cached=result.cached,
                      _raw=result.raw)
        summary = (result.message.get("content") or "").strip()
        if not summary:
            return None, "摘要为空, 放弃压缩 (会话未动)"

        sp = prompts_mod.build_sysprompt(
            self.ctx.cwd, registry=self.registry,
            provider=self.provider.name, model=self.provider.model,
            agent_md=prompts_mod.discover_agent_md(self.ctx.cwd))
        new_msgs = [{"role": "system", "content": sp},
                    {"role": "user",
                     "content": "[前情摘要] 以下是此前会话的机器压缩, 事实以此为准, "
                                "从这里继续协助用户:\n\n" + summary}]
        new_chars = sum(len(json.dumps(m, ensure_ascii=False)) for m in new_msgs)

        rotated = ""
        if self.session is not None:
            # 轮转: 先关句柄(Windows 打开中的文件不能 rename), 旧档原样保留
            self.session.close()
            rot = self.session.path + ".pre-compact"
            n = 1
            while os.path.exists(rot):
                n += 1
                rot = "%s.pre-compact-%d" % (self.session.path, n)
            os.rename(self.session.path, rot)
            new_sess = session_mod.Session(self.session.sid, self.session.path)
            new_sess.meta(event="compact", before_messages=len(msgs), before_chars=chars,
                          after_messages=len(new_msgs), after_chars=new_chars,
                          rotated_from=os.path.basename(rot))
            for m in new_msgs:
                new_sess.append("message", m)
            for t in self.ctx.todos:          # todo 续传: 清单搬进新档
                new_sess.append("todo", t)
            self.session = new_sess
            self.ctx.session = new_sess
            rotated = rot

        self.messages = list(new_msgs)
        self._last_prompt_tokens = 0          # 压缩后水位重新计
        return {"before": (len(msgs), chars), "after": (len(new_msgs), new_chars),
                "rotated": rotated, "usage": result.usage or {}}, ""

    # ------ Pieces ------
    def _call_llm(self):
        """build → trace → send(带退避重试). 发出去的 payload 与回来的响应都全量落事件.
        AT_CACHE=1 时先查回放缓存(同 payload 命中历史响应, 不发网络, usage 记账单列).
        stream=True 时 send 带 on_chunk: 增量走 llm_chunk 事件(UI 逐字呈现),
        llm_response 仍发组装后的规范形(transcript/记账/golden 口径不变)."""
        payload = self.provider.build_payload(
            self.messages, tools=self.registry.schemas() or None)
        # M6 旋钮缝: build 与 send 之间注入 —— payload 带旋钮落 trace,
        # record 并进事件, 研究扫描不用重解 payload。
        payload, knob_record = knobs_mod.apply(payload, self.knobs,
                                               getattr(self.provider, "family", ""))
        sha = payload_sha1(payload)
        emit_kw = {}
        if self.stream:
            emit_kw["stream"] = True   # 事件级标注; payload 不动(sha1 与回放口径稳定)
        self.bus.emit("llm_request", provider=self.provider.name,
                      model=self.provider.model, payload=payload,
                      payload_sha1=sha, knobs=knob_record, **emit_kw)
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
        emitted = [0]                  # 已吐出的流式增量数

        def on_chunk(kind, text):
            emitted[0] += 1
            self.bus.emit("llm_chunk", kind=kind, text=text)

        for attempt in range(RETRIES + 1):
            result = self.provider.send(payload,
                                        on_chunk=on_chunk if self.stream else None)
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
            if emitted[0]:
                break   # 流式半途而废: 正文已吐一半, 重发会重复 —— 本轮直接失败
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

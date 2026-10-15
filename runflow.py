# -*- coding: utf-8 -*-
"""runflow.py — 流水线执行器(M18): 把组装厂画布上的流水线真跑起来.

语义(2026-10-14 用户拍板):
  - 节点 = 完整 agent 循环(带工具; 默认不带 spawn, 「允许分身」才带)
  - 多入边 = 各上游结果按连线创建序拼接喂一次
  - rounds = 整条 DAG 跑完算一轮, 第 N+1 轮把第 N 轮输出喂回输入块(迭代打磨);
    rounds=0 = 收敛模式(本轮输出==上轮输出即停, 硬顶 RUN_MAX_PASSES)
  - parallel 开 = 无依赖分支并行(≤4 daemon 线程, spawn 同款规矩); 关 = 拓扑串行
  - time_limit_s 全程生效; fail-fast: 节点失败即停(并行时宽限收在飞兄弟)
  - 中止 = run 级旗 + watcher 线程给 live 节点 loop 发 abort —— 节点的 run_turn
    头会复位自己的旗, 绝不可共享单旗(agent.py:221-224 同款教训)

事件(自由格式, 聊天窗对未知类型静默忽略; 组装厂自己订阅):
  flow_run_start / flow_node_start / flow_node_finish / flow_run_end
不写 trace、不落会话: usage 从 TurnSummary.usage_total 在内存并账.
"""
from __future__ import annotations

import threading
import time
from collections import deque

import agent
import tools

RUN_PARALLEL_MAX = 4
JOIN_POLL = 0.2
RUN_MAX_PASSES = 10

# 设置默认(与 factory.DEFAULT_SETTINGS 同值; load_dict 落盘时已并入 settings,
# 这里只兜手工构造的 FlowModel)
_FALLBACK = {"rounds": 3, "time_limit_s": 300, "node_max_iters": 8, "parallel": False}

FLOW_NODE_SYS = """\
你是流水线中的一个执行环节, 不是面向用户的完整助手.
你会收到一段或多段上游文本, 按其中的【本步指令】/【上游交代】/【你的输出要按此】执行加工.
只输出加工结果本身(给下游或最终用户看的内容), 不要加解释、寒暄或"完成了"之类的话.
中文, 简洁. 可以用工具查证/取数据, 但最终输出必须是纯结果."""


def build_flow_registry(allow_spawn: bool = False):
    """节点 agent 的工具集: 全套 minus spawn(成本倍增器, 默认不带)."""
    return tools.build_registry(exclude=() if allow_spawn else ("spawn",))


def node_user_text(n: dict, incoming: list) -> str:
    """一个 agent 节点的喂入文本(纯函数): 【本步指令】in_p → 上游块(边创建序,
    各带【上游交代】edge.prompt 当有) → 【你的输出要按此】out_p; 全空给占位
    (有的端点对空 user 内容直接 400)."""
    parts = []
    if (n.get("in_p") or "").strip():
        parts.append("【本步指令】\n" + n["in_p"].strip())
    for e, text in incoming:
        if (e.get("prompt") or "").strip():
            parts.append("【上游交代】%s\n%s" % (e["prompt"].strip(), text))
        else:
            parts.append(text)
    if (n.get("out_p") or "").strip():
        parts.append("【你的输出要按此】\n" + n["out_p"].strip())
    return "\n\n".join(parts) or "(上游没有传来任何内容)"


def _merge_usage(dst: dict, src: dict):
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        dst[k] = dst.get(k, 0) + (src or {}).get(k, 0) or 0


def _run_node(n: dict, text: str, resolve, bus, perms, cwd, max_iters, registry,
              live: dict, pass_no: int, sub_provider_fn=None, sub_models=None,
              sub_allow_other=None):
    """跑一个 agent 节点(串行/并行线程共用). 返回 (TurnSummary|None, err_tuple).
    sub_* = M21 注入节点内的 spawn 挑模型三件(与聊天窗同款; None=不支持点名)."""
    label = n.get("label") or n.get("agent") or n["id"]
    pc = resolve(n.get("agent") or "")
    if pc is None:
        return None, (n["id"], label, "agent 现在不可用(没 key 或没有这号)")
    sub = agent.SubBusProxy(bus, n["id"], label)
    loop = agent.AgentLoop(pc, registry, sub, sysprompt=FLOW_NODE_SYS,
                           max_iters=max_iters, cwd=cwd, session=None, perms=perms,
                           stream=False, auto_memory=False,
                           sub_provider_fn=sub_provider_fn, sub_models=sub_models,
                           sub_allow_other=sub_allow_other)
    live[n["id"]] = loop
    bus.emit("flow_node_start", nid=n["id"], label=label, pass_no=pass_no,
             agent=n.get("agent") or "")
    try:
        sm = loop.run_turn(text)
    finally:
        live.pop(n["id"], None)
    bus.emit("flow_node_finish", nid=n["id"], pass_no=pass_no,
             ok=bool(not sm.error and not sm.aborted), usage=sm.usage_total,
             error=sm.error or "", aborted=bool(sm.aborted),
             text_head=(sm.final_text or "")[:80])
    return sm, None


def _run_pass(nodes: dict, edges: list, out_e: dict, indeg0: dict, inp_id,
              out_id, payload: str, pass_no: int, resolve, bus, perms, cwd,
              max_iters: int, parallel: bool, registry, live: dict, fail,
              abort, deadline=None, sub_provider_fn=None, sub_models=None,
              sub_allow_other=None) -> dict:
    """跑一轮 → {results: nid->text, usage: nid->usage, errors, aborted}.
    errors 非空 = fail-fast(在飞兄弟已宽限中止, 不算用户中止); aborted=True =
    用户中止或超时(中止/超时两者都走这旗, run_flow 按 abort.stop/墙钟归因)."""
    indeg = dict(indeg0)
    incoming = {}               # nid -> [(edge, text)], 边创建序 = 拼接序
    results = {}
    usage = {}
    errors = []
    ready = deque()
    if inp_id is not None:
        results[inp_id] = payload
        ready.append(inp_id)
    else:
        ready.extend(n["id"] for n in nodes.values() if indeg[n["id"]] == 0)

    def extend(nid, text):
        for e in out_e.get(nid, []):
            incoming.setdefault(e["to"], []).append((e, text))
            indeg[e["to"]] -= 1
            if indeg[e["to"]] == 0:
                ready.append(e["to"])

    def finish(nid, text):
        results[nid] = text
        extend(nid, text)

    def over_deadline():
        return deadline is not None and time.time() >= deadline

    # ---- 统一调度: 每个 agent 节点一个 daemon 线程跑(串行=池1, 并行=池≤4);
    #      调度线程 0.2s 轮询收果 —— 中止/超时/fail-fast 都能及时回来, 卡死的
    #      节点(阻塞 send)丢在后台收尾, 绝不让 run_flow 陪它挂住 ----
    pool = RUN_PARALLEL_MAX if parallel else 1
    node_out = {}               # nid -> TurnSummary(线程写, 键唯一)
    threads = {}                # thread -> nid
    fail_at = None              # fail-fast 起的宽限收尾起点(最多再等 1s)

    def worker(nid):
        n = nodes[nid]
        sm, err = _run_node(n, node_user_text(n, incoming.get(nid, [])), resolve,
                            bus, perms, cwd, max_iters, registry, live, pass_no,
                            sub_provider_fn, sub_models, sub_allow_other)
        node_out[nid] = (sm, err)

    while True:
        while ready and len(threads) < pool and not abort.stop \
                and not fail.is_set() and not over_deadline():
            nid = ready.popleft()
            n = nodes[nid]
            if n.get("kind", "agent") != "agent":
                finish(nid, payload if nid == inp_id else "\n\n".join(
                    t for _, t in incoming.get(nid, [])))
                continue
            t = threading.Thread(target=worker, args=(nid,), daemon=True)
            t.start()
            threads[t] = nid
        if abort.stop or over_deadline():
            return {"results": results, "usage": usage, "errors": errors,
                    "aborted": True}     # 中止/超时: 不陪在飞节点等, 后台收尾
        if not threads:
            break                        # 无事在飞且没活可派(正常收完/fail 宽限完)
        if fail.is_set():
            if fail_at is None:
                fail_at = time.time()
            elif time.time() - fail_at > 1.0:
                break                    # 兄弟被 abort 后仍不归(卡死 send), 不再等
        for t in list(threads):
            t.join(JOIN_POLL)
        for t in list(threads):
            if t.is_alive():
                continue
            nid = threads.pop(t)
            sm, err = node_out.pop(nid, (None, None))
            if err is not None:
                fail.set()
                errors.append(err)
                continue
            if sm is None:
                continue
            if sm.aborted:
                if fail.is_set():
                    continue            # 被 fail-fast 宽限中止的兄弟, 不算数
                return {"results": results, "usage": usage, "errors": errors,
                        "aborted": True}
            if sm.error:
                fail.set()
                errors.append((nid, nodes[nid].get("label") or nid, sm.error))
                continue
            usage[nid] = sm.usage_total
            finish(nid, sm.final_text or "")
    if len(results) < len(nodes) and not abort.stop and not fail.is_set() \
            and not over_deadline():
        missing = [n["id"] for n in nodes.values() if n["id"] not in results]
        fail.set()
        errors.append(("graph", "图", "有 %d 个节点永远等不到输入(图不完整): %s"
                       % (len(missing), "、".join(missing))))
    return {"results": results, "usage": usage, "errors": errors,
            "aborted": bool(abort.stop or over_deadline())}


def run_flow(fm, resolve, bus, abort=None, cwd=None, perms=None,
             allow_spawn=False, sub_provider_fn=None, sub_models=None,
             sub_allow_other=None) -> dict:
    """跑一条流水线 → {ok, aborted, timed_out, output, passes_done, wall_s,
    usage_by_node, errors}. resolve(label)->Provider|None(UI 线程预解析好的
    map.get). 只读 fm, 不碰 UI(worker 线程安全)."""
    t0 = time.time()
    abort = abort or agent.AbortFlag()
    s = dict(_FALLBACK, **{k: v for k, v in (fm.settings or {}).items()})
    rounds = int(s.get("rounds") or 0)
    time_limit = float(s.get("time_limit_s") or 0)
    max_iters = max(1, int(s.get("node_max_iters") or 1))
    parallel = bool(s.get("parallel"))
    converge = rounds <= 0
    cap = rounds if not converge else RUN_MAX_PASSES
    deadline = (t0 + time_limit) if time_limit > 0 else None

    nodes = {n["id"]: n for n in fm.nodes}
    edges = list(fm.edges)
    out_e = {}
    for e in edges:
        out_e.setdefault(e["from"], []).append(e)
    indeg = {n["id"]: sum(1 for e in edges if e["to"] == n["id"])
             for n in fm.nodes}
    inp_node = next((n for n in fm.nodes if n.get("kind", "agent") == "input"), None)
    out_node = next((n for n in fm.nodes if n.get("kind", "agent") == "output"), None)
    registry = build_flow_registry(allow_spawn)

    live = {}                   # nid -> AgentLoop(在跑); watcher 需要它发中止
    fail = threading.Event()
    done = threading.Event()

    def watcher():
        while not done.wait(0.1):
            if abort.stop or fail.is_set() or \
               (deadline is not None and time.time() >= deadline):
                for loop in list(live.values()):
                    try:
                        loop.abort.set()
                    except Exception:
                        pass
                return

    threading.Thread(target=watcher, daemon=True).start()
    bus.emit("flow_run_start", name=fm.name,
             rounds=(rounds if not converge else 0), converge=converge,
             parallel=parallel, n_nodes=len(fm.nodes), time_limit_s=time_limit)

    errors = []
    usage_by_node = {}
    output, prev = "", None
    passes_done = 0
    aborted = timed_out = False
    payload = (inp_node or {}).get("text") or ""
    try:
        for p in range(1, cap + 1):
            if abort.stop:
                aborted = True
                break
            res = _run_pass(nodes, edges, out_e, indeg, inp_node["id"] if inp_node
                            else None, out_node["id"] if out_node else None,
                            payload, p, resolve, bus, perms, cwd, max_iters,
                            parallel, registry, live, fail, abort, deadline,
                            sub_provider_fn, sub_models, sub_allow_other)
            passes_done = p
            for nid, u in (res.get("usage") or {}).items():
                usage_by_node.setdefault(nid, {"prompt_tokens": 0,
                                               "completion_tokens": 0,
                                               "total_tokens": 0})
                _merge_usage(usage_by_node[nid], u)
            errors += res.get("errors") or []
            if out_node is not None:
                output = (res.get("results") or {}).get(out_node["id"], "") or ""
            if res.get("aborted"):
                if abort.stop:
                    aborted = True
                elif deadline is not None and time.time() >= deadline:
                    timed_out = True
                else:
                    aborted = True
                break
            if errors:
                break                       # fail-fast
            if converge and output and output == prev:
                break
            prev = output
            payload = output                # 下轮喂回输入块
    finally:
        done.set()                      # watcher 收工(daemon 自己退出)

    wall = round(time.time() - t0, 2)
    ok = bool(output) and not errors and not aborted and not timed_out
    bus.emit("flow_run_end", ok=ok, aborted=aborted, timed_out=timed_out,
             output=output, passes_done=passes_done, rounds=rounds,
             wall_s=wall, usage_by_node=usage_by_node, errors=errors)
    return {"ok": ok, "aborted": aborted, "timed_out": timed_out, "output": output,
            "passes_done": passes_done, "wall_s": wall,
            "usage_by_node": usage_by_node, "errors": errors}

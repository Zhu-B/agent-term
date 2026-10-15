# -*- coding: utf-8 -*-
"""runlab.py — M7 实验批跑器: 任务 × 模型 × 旋钮 × 重复数 的矩阵扫描.

研究仪器的面板件: 旋钮层(knobs)管"单发怎么注", 批跑器管"一整批怎么扫".
设计:
  - run_batch() 纯参数函数(注入 provider 工厂即可无网测试), main() 只做 IO;
  - 每格(job × rep)独立沙箱 + 独立会话 + 独立 trace —— 格与格零串扰,
    trace 即账本的口径不变, 批跑只是把"发多少格"自动化;
  - summary.jsonl 一行一格: 自变量(provider/model/knobs/rep) + 因变量
    (iterations/usage/wall/final/aborted/error) + 旋钮 record(从 trace 首个
    llm_request 摘出, 扫描免重解);
  - Ctrl+C 中断保存已完成格子(实验礼仪: 跑了一半的数据也是数据).

用法:
  python runlab.py run/lab.example.jsonl            # 批跑(真 key)
  python runlab.py jobs.jsonl --limit 4             # 只跑前 4 格(试跑)
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import agent  # noqa: E402
import instr  # noqa: E402
import perms as perms_mod  # noqa: E402
import session as session_mod  # noqa: E402
from tools import build_registry  # noqa: E402

FIELDS = ["job", "rep", "provider", "model", "knobs", "iterations",
          "prompt_tokens", "completion_tokens", "wall_s", "aborted",
          "error", "final_head", "knob_record"]


def load_jobs(path) -> list:
    jobs = []
    with open(path, encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if not ln or ln.startswith("#"):
                continue
            d = json.loads(ln)
            d.setdefault("reps", 1)
            d.setdefault("provider", "")
            d.setdefault("model", "")
            d.setdefault("knobs", {})
            d.setdefault("prompt", "")
            d.setdefault("tools", True)
            d.setdefault("yes", False)
            d.setdefault("sysprompt", "")
            jobs.append(d)
    return jobs


def run_batch(jobs, provider_get, out_dir, sb_root, log=print):
    """跑一批. provider_get(name) → Provider(真 key 或 FakeProvider).
    返回 summary 行列表(也逐行写 out_dir/summary.jsonl)."""
    os.makedirs(out_dir, exist_ok=True)
    summary_path = os.path.join(out_dir, "summary.jsonl")
    rows = []
    total = sum(max(1, int(j.get("reps", 1))) for j in jobs)
    done = 0
    try:
        for job in jobs:
            reps = max(1, int(job.get("reps", 1)))
            for rep in range(1, reps + 1):
                try:
                    row = run_cell(job, rep, provider_get, out_dir, sb_root)
                except Exception as ex:
                    # 单格崩不烧整批: 落一行 error 行, 批继续
                    row = {"job": str(job.get("id") or "job"), "rep": rep,
                           "provider": job.get("provider") or "?",
                           "model": job.get("model") or "?",
                           "knobs": job.get("knobs") or {},
                           "iterations": 0, "prompt_tokens": 0,
                           "completion_tokens": 0, "wall_s": 0.0,
                           "aborted": False,
                           "error": "cell crashed: %s: %s" % (type(ex).__name__, ex),
                           "final_head": "", "knob_record": {}}
                rows.append(row)
                with open(summary_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                done += 1
                log("[%d/%d] %s#%d %s/%s %s → %d轮 in=%s out=%s %.1fs%s"
                    % (done, total, job.get("id", "?"), rep,
                       row["provider"], row["model"],
                       json.dumps(job.get("knobs", {}), ensure_ascii=False),
                       row["iterations"], row["prompt_tokens"],
                       row["completion_tokens"], row["wall_s"],
                       " ✗" + str(row["error"])[:40] if row["error"] else ""))
    except KeyboardInterrupt:
        log("\n[runlab] 中断: 已完成 %d/%d 格, summary 已落 %s" % (done, total, summary_path))
    return rows


def run_cell(job, rep, provider_get, out_dir, sb_root):
    """跑一格: 独立沙箱 + 会话 + trace + loop, 摘因变量."""
    jid = str(job.get("id") or "job")
    cell = "%s_r%d" % (jid, rep)
    sb = os.path.join(sb_root, cell)
    shutil.rmtree(sb, ignore_errors=True)
    os.makedirs(sb)

    p = provider_get(job.get("provider") or "")
    if job.get("model"):
        p.model = job["model"]

    sess = session_mod.Session.new(cwd=sb)
    trace_path = os.path.join(out_dir, cell + ".trace.jsonl")
    bus = instr.EventBus("lab_" + cell,
                         [instr.raw_store_sink(), instr.jsonl_sink(trace_path)])
    perms = perms_mod.Perms(auto="allow" if job.get("yes") else "deny", rules={})  # M23: 实验自变量, 不吃用户规则
    # M14: 批跑排除 spawn —— 研究自变量是 model/knobs, 格里的 agent 偷偷派分身换模型
    # 会毁掉整批数据的可比性(将来想研究跨族委派, 再加 job 字段开的口子).
    registry = (build_registry(exclude=("spawn",)) if job.get("tools", True)
                else build_registry([]))
    loop = agent.AgentLoop(p, registry, bus, sysprompt=job.get("sysprompt", ""),
                           cwd=sb, session=sess, perms=perms,
                           knobs=dict(job.get("knobs") or {}))
    t0 = time.time()
    try:
        summary = loop.run_turn(job.get("prompt", ""))
        wall = time.time() - t0
        iterations = summary.iterations
        usage = summary.usage_total
        aborted, error, final = summary.aborted, summary.error, summary.final_text
    except Exception as ex:               # 单格崩不烧整批
        wall = time.time() - t0
        iterations, usage = 0, {}
        aborted, final = False, ""
        error = "%s: %s" % (type(ex).__name__, ex)

    knob_record = {}
    try:
        with open(trace_path, encoding="utf-8") as f:
            for ln in f:
                ev = json.loads(ln)
                if ev.get("type") == "llm_request":
                    knob_record = ev["data"].get("knobs") or {}
                    break
    except OSError:
        pass
    return {
        "job": jid, "rep": rep, "provider": p.name, "model": p.model,
        "knobs": job.get("knobs") or {},
        "iterations": iterations,
        "prompt_tokens": usage.get("prompt_tokens", 0),
        "completion_tokens": usage.get("completion_tokens", 0),
        "wall_s": round(wall, 2), "aborted": aborted,
        "error": error, "final_head": (final or "")[:120],
        "knob_record": knob_record,
    }


# ------ CLI ------
def main(argv=None):
    argv = argv or sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    jobs_path = argv[0]
    limit = 0
    if "--limit" in argv:
        limit = int(argv[argv.index("--limit") + 1])

    import provider as provider_mod
    jobs = load_jobs(jobs_path)
    if limit:
        # 试跑: 按格截断(reps 展开前截 job 数不够准, 这里按格数切)
        cut, kept = 0, []
        for j in jobs:
            reps = max(1, int(j.get("reps", 1)))
            take = max(0, min(reps, limit - cut))
            if take <= 0:
                break
            kept.append({**j, "reps": take})
            cut += take
        jobs = kept

    providers = provider_mod.load_providers()

    def provider_get(name):
        if name and name in providers:
            return providers[name]
        for p in providers.values():
            if p.available:
                return p
        print("[runlab] 没有可用 provider(先设 key)")
        raise SystemExit(2)

    stamp = time.strftime("%Y%m%d_%H%M%S")
    out_dir = os.path.join(BASE, "run", "lab", stamp)
    sb_root = os.path.join(out_dir, "sb")
    print("[runlab] %d 个任务, 输出 %s" % (len(jobs), out_dir))
    rows = run_batch(jobs, provider_get, out_dir, sb_root)
    if not rows:
        return 1

    print("\n== 汇总(%d 格) ==" % len(rows))
    print("%-14s %-3s %-10s %-14s %5s %7s %7s %7s"
          % ("job", "rep", "provider", "knobs", "iters", "in", "out", "wall"))
    for r in rows:
        print("%-14s %-3d %-10s %-14s %5d %7d %7d %6.1fs"
              % (r["job"], r["rep"], r["provider"],
                 json.dumps(r["knobs"], ensure_ascii=False),
                 r["iterations"], r["prompt_tokens"], r["completion_tokens"],
                 r["wall_s"]))
    print("summary: %s" % os.path.join(out_dir, "summary.jsonl"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

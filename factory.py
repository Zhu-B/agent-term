# -*- coding: utf-8 -*-
"""factory.py — 组装厂(M10): agent 的可视化拼接编辑器(节点 / 连线 / prompt 接口).

数据模型(FlowModel, 纯逻辑可单测) + FactoryEditor(tk.Canvas 节点编辑器):
  节点 = 一个激活的 agent 块, 自带 入口prompt(进这个 agent 的话怎么改写) /
        出口prompt(它的输出交给下游前怎么改写) / 备注;
  连线 = 上游出口 → 下游入口, 线上可带 prompt(数据过线时的改写指令).
执行是下一个模块的事; 这里先把图存对: ~/.agent-term/factory/*.json
(仓库外, AT_FACTORY_DIR 测试缝). 下划线开头的键是画布私有状态, 落盘前剥掉
(与 instr.py 的 _raw 同一约定).
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import sys
import threading
import time

import tkinter as tk
from tkinter import messagebox

FLOW_DIR = os.environ.get("AT_FACTORY_DIR") or os.path.join(
    os.path.expanduser("~"), ".agent-term", "factory")
_BAD = re.compile(r'[\\/:*?"<>|\r\n\t]')
NODE_W, NODE_H = 176, 64
# M18.1 连线调色板: 每条连线按序取色(同一个节点分出去的多条线各不一样,
# 一眼看得出哪根去哪); 线上标签=prompt 头(≤14 字)
EDGE_COLORS = ("#0ea5e9", "#f59e0b", "#8b5cf6", "#10b981", "#ef4444",
               "#ec4899", "#6366f1", "#14b8a6")


def _safe_name(name: str) -> str:
    return _BAD.sub("", (name or "").strip())


def list_flows() -> list:
    """已存流水线: [{name, mtime}], 新→旧."""
    out = []
    try:
        names = os.listdir(FLOW_DIR)
    except OSError:
        return out
    for nm in names:
        p = os.path.join(FLOW_DIR, nm)
        try:
            if not nm.endswith(".json") or not os.path.isfile(p):
                continue
            out.append({"name": nm[:-5], "mtime": os.path.getmtime(p)})
        except OSError:
            continue
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def save_flow(fm: "FlowModel") -> str:
    """落盘(覆写留 .bak). 返回安全名; 名字清洗后为空返回 ''."""
    t = _safe_name(fm.name)
    if not t:
        return ""
    os.makedirs(FLOW_DIR, exist_ok=True)
    p = os.path.join(FLOW_DIR, t + ".json")
    if os.path.exists(p):
        try:
            bak, n = p + ".bak", 1
            while os.path.exists(bak):
                n += 1
                bak = "%s.bak-%d" % (p, n)
            os.replace(p, bak)
        except OSError:
            pass
    with open(p, "w", encoding="utf-8") as f:
        json.dump(fm.to_dict(), f, ensure_ascii=False, indent=1)
    return t


def load_flow(name: str):
    """读一条流水线; 没有/坏了返回 None."""
    try:
        with open(os.path.join(FLOW_DIR, _safe_name(name) + ".json"),
                  encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return None
    fm = FlowModel()
    fm.load_dict(d)
    return fm


def _round_rect_pts(x, y, w, h, r):
    """圆角矩形 16 点序列(Tk 8.6 无 create_round_rect; smooth=True 抹圆角)."""
    r = min(int(r), w // 2, h // 2)
    return [x, y + r, x + r, y,
            x + w - r, y, x + w, y + r,
            x + w, y + h - r, x + w - r, y + h,
            x + r, y + h, x, y + h - r]


def is_diagram(fm: "FlowModel") -> bool:
    """纯图示判定(M20): 没有任何可执行块(input/agent/output)且至少有一个节点
    —— 画的是流程图, 不参与体检/真跑, 允许环."""
    kinds = {n.get("kind", "agent") for n in fm.nodes}
    return bool(fm.nodes) and not (kinds & {"input", "agent", "output"})


# ---- M20 图示导出(与画布同一套布局) ----
_EXP_STYLE = {"input": ("#f0fdf4", "#16a34a", "rect"),
              "output": ("#fffbeb", "#a16207", "rect"),
              "decision": ("#fff7ed", "#d97706", "diamond"),
              "store": ("#eff6ff", "#2563eb", "cyl"),
              "event": ("#ecfdf5", "#059669", "round"),
              "note": ("#fefce8", "#ca8a04", "rect")}


def _exp_style(kind):
    return _EXP_STYLE.get(kind, ("#ffffff", "#d0d5dd", "rect"))


def _exp_esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _exp_bbox(fm):
    xs = [n["x"] for n in fm.nodes] or [0]
    ys = [n["y"] for n in fm.nodes] or [0]
    return min(xs), min(ys), max(xs), max(ys)


def flow_to_svg(fm: "FlowModel", path: str) -> tuple:
    """导出手绘 SVG(纯 stdlib, 零依赖): 与画布同一套布局与配色.
    返回 (ok, err)."""
    S = 2.0                     # 模型坐标 → SVG 像素倍率
    if not fm.nodes:
        return False, "画布是空的"
    minx, miny, maxx, maxy = _exp_bbox(fm)
    m = 40
    minx, miny = minx - m, miny - m
    W = (maxx - minx) * S + 2 * m + NODE_W * S
    H = (maxy - miny) * S + 2 * m + NODE_H * S

    def px(v):
        return (v - minx) * S

    def py(v):
        return (v - miny) * S

    parts = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" '
             'font-family="Microsoft YaHei, PingFang SC, sans-serif">' % (W, H),
             '<defs><marker id="arw" viewBox="0 0 10 10" refX="9" refY="5" '
             'markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
             '<path d="M0,0 L10,5 L0,10 z" fill="context-stroke"/></marker>'
             '</defs>']
    for i, e in enumerate(fm.edges):
        a, b = fm.node(e["from"]), fm.node(e["to"])
        if a is None or b is None:
            continue
        col = EDGE_COLORS[i % len(EDGE_COLORS)]
        x1, y1 = px(a["x"] + NODE_W), py(a["y"]) + NODE_H * S / 2
        x2, y2 = px(b["x"]), py(b["y"]) + NODE_H * S / 2
        parts.append('<path d="M%d,%d C%d,%d %d,%d %d,%d" fill="none" '
                     'stroke="%s" stroke-width="2" marker-end="url(#arw)"/>'
                     % (x1, y1, x1 + 44 * S, y1, x2 - 44 * S, y2, x2, y2, col))
        head = (e.get("prompt") or "").strip()
        if head:
            label = head[:14] + ("…" if len(head) > 14 else "")
            parts.append('<text x="%d" y="%d" font-size="11" fill="%s" '
                         'text-anchor="middle">%s</text>'
                         % ((x1 + x2) / 2, (y1 + y2) / 2 - 8, col, _exp_esc(label)))
    for n in fm.nodes:
        x, y, w, h = px(n["x"]), py(n["y"]), NODE_W * S, NODE_H * S
        fill, border, shape = _exp_style(n.get("kind", "agent"))
        title = n.get("label") or n.get("agent") or n.get("kind", "")
        sub = (n.get("text") or "").strip()
        if shape == "diamond":
            parts.append('<polygon points="%d,%d %d,%d %d,%d %d,%d" fill="%s" '
                         'stroke="%s" stroke-width="2"/>'
                         % (x + w / 2, y, x + w, y + h / 2, x + w / 2, y + h,
                            x, y + h / 2, fill, border))
            parts.append('<text x="%d" y="%d" font-size="13" font-weight="bold" '
                         'text-anchor="middle">%s</text>'
                         % (x + w / 2, y + h / 2 - (8 if sub else 0),
                            _exp_esc(title[:20])))
            if sub:
                parts.append('<text x="%d" y="%d" font-size="10" fill="#71767f" '
                             'text-anchor="middle">%s</text>'
                             % (x + w / 2, y + h / 2 + 12, _exp_esc(sub[:20])))
        elif shape == "cyl":
            parts.append('<ellipse cx="%d" cy="%d" rx="%d" ry="8" fill="%s" '
                         'stroke="%s" stroke-width="2"/>'
                         % (x + w / 2, y + 8, w / 2 - 2, fill, border))
            parts.append('<rect x="%d" y="%d" width="%d" height="%d" fill="%s" '
                         'stroke="%s" stroke-width="2"/>'
                         % (x + 2, y + 8, w - 4, h - 16, fill, border))
            parts.append('<path d="M%d,%d A%d,8 0 0 0 %d,%d" fill="none" '
                         'stroke="%s" stroke-width="2"/>'
                         % (x + 2, y + h - 8, w / 2 - 2, x + w - 2, y + h - 8,
                            border))
            parts.append('<text x="%d" y="%d" font-size="13" font-weight="bold" '
                         'text-anchor="start">%s</text>'
                         % (x + 14, y + 22, _exp_esc(title[:18])))
            if sub:
                parts.append('<text x="%d" y="%d" font-size="10" fill="#71767f" '
                             'text-anchor="start">%s</text>'
                             % (x + 14, y + 42, _exp_esc(sub[:22])))
        elif shape == "round":
            parts.append('<rect x="%d" y="%d" width="%d" height="%d" rx="14" '
                         'fill="%s" stroke="%s" stroke-width="2"/>'
                         % (x, y, w, h, fill, border))
            parts.append('<text x="%d" y="%d" font-size="13" font-weight="bold" '
                         'text-anchor="start">%s</text>'
                         % (x + 14, y + 20, _exp_esc(title[:18])))
            if sub:
                parts.append('<text x="%d" y="%d" font-size="10" fill="#71767f" '
                             'text-anchor="start">%s</text>'
                             % (x + 14, y + 40, _exp_esc(sub[:26])))
        else:
            parts.append('<rect x="%d" y="%d" width="%d" height="%d" fill="%s" '
                         'stroke="%s" stroke-width="2"/>'
                         % (x, y, w, h, fill, border))
            parts.append('<text x="%d" y="%d" font-size="13" font-weight="bold" '
                         'text-anchor="start">%s</text>'
                         % (x + 14, y + 20, _exp_esc(title[:18])))
            if sub:
                parts.append('<text x="%d" y="%d" font-size="10" fill="#71767f" '
                             'text-anchor="start">%s</text>'
                             % (x + 14, y + 40, _exp_esc(sub[:26])))
    parts.append('</svg>')
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(parts))
        return True, ""
    except OSError as ex:
        return False, "写 SVG 失败: %s" % ex


def _exp_cjk_font():
    """导出用中文字体(Windows 雅黑 / Mac 苹方), 都缺回退默认."""
    import matplotlib.font_manager as fm
    for cand in (r"C:\Windows\Fonts\msyh.ttc",
                 "/System/Library/Fonts/PingFang.ttc"):
        if os.path.exists(cand):
            return fm.FontProperties(fname=cand)
    return None


def flow_to_png(fm: "FlowModel", path: str) -> tuple:
    """导出 PNG(matplotlib 渲染; 没装 matplotlib 报 err 优雅降级 —— 核心零依赖
    不变). 返回 (ok, err)."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Polygon, Rectangle, FancyBboxPatch, \
            FancyArrowPatch
    except Exception as ex:
        return False, "本机没有 matplotlib(可选依赖) —— 先导出 SVG: %s" % ex
    if not fm.nodes:
        return False, "画布是空的"
    S = 2.0
    minx, miny, maxx, maxy = _exp_bbox(fm)
    m = 40
    minx, miny = minx - m, miny - m
    W = (maxx - minx) * S + 2 * m + NODE_W * S
    H = (maxy - miny) * S + 2 * m + NODE_H * S
    font = _exp_cjk_font()

    def px(v):
        return (v - minx) * S

    def py(v):
        return (v - miny) * S

    fig = plt.figure(figsize=(W / 100, H / 100), dpi=150)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, W)
    ax.set_ylim(H, 0)               # 画布系: y 向下
    ax.axis("off")
    for i, e in enumerate(fm.edges):
        a, b = fm.node(e["from"]), fm.node(e["to"])
        if a is None or b is None:
            continue
        col = EDGE_COLORS[i % len(EDGE_COLORS)]
        x1, y1 = px(a["x"] + NODE_W), py(a["y"]) + NODE_H * S / 2
        x2, y2 = px(b["x"]), py(b["y"]) + NODE_H * S / 2
        ax.add_patch(FancyArrowPatch((x1, y1), (x2, y2),
                                     connectionstyle="arc3,rad=0.08",
                                     arrowstyle="-|>", mutation_scale=14,
                                     linewidth=1.6, color=col))
        head = (e.get("prompt") or "").strip()
        if head:
            label = head[:14] + ("…" if len(head) > 14 else "")
            ax.text((x1 + x2) / 2, (y1 + y2) / 2 - 10, label, ha="center",
                    fontsize=8, color=col, fontproperties=font)
    for n in fm.nodes:
        x, y, w, h = px(n["x"]), py(n["y"]), NODE_W * S, NODE_H * S
        fill, border, shape = _exp_style(n.get("kind", "agent"))
        title = n.get("label") or n.get("agent") or n.get("kind", "")
        sub = (n.get("text") or "").strip()
        if shape == "diamond":
            ax.add_patch(Polygon(
                [(x + w / 2, y), (x + w, y + h / 2), (x + w / 2, y + h),
                 (x, y + h / 2)], closed=True, facecolor=fill,
                edgecolor=border, linewidth=1.6))
            ax.text(x + w / 2, y + h / 2 - (8 if sub else 0), title[:20],
                    ha="center", va="center", fontsize=10, fontweight="bold",
                    fontproperties=font)
            if sub:
                ax.text(x + w / 2, y + h / 2 + 12, sub[:20], ha="center",
                        va="center", fontsize=7.5, color="#71767f",
                        fontproperties=font)
        elif shape == "cyl":
            from matplotlib.patches import Ellipse
            ax.add_patch(Rectangle((x + 2, y + 8), w - 4, h - 16, facecolor=fill,
                                   edgecolor="none"))
            ax.add_patch(Ellipse((x + w / 2, y + 8), w - 4, 16, facecolor=fill,
                                 edgecolor=border, linewidth=1.6))
            ax.add_patch(Ellipse((x + w / 2, y + h - 8), w - 4, 16,
                                 facecolor=fill, edgecolor=border, linewidth=1.6))
            ax.text(x + 14, y + 22, title[:18], ha="left", fontsize=10,
                    fontweight="bold", fontproperties=font)
            if sub:
                ax.text(x + 14, y + 42, sub[:22], ha="left", fontsize=7.5,
                        color="#71767f", fontproperties=font)
        elif shape == "round":
            ax.add_patch(FancyBboxPatch((x, y), w, h,
                                        boxstyle="round,pad=0,rounding_size=14",
                                        facecolor=fill, edgecolor=border,
                                        linewidth=1.6))
            ax.text(x + 14, y + 20, title[:18], ha="left", fontsize=10,
                    fontweight="bold", fontproperties=font)
            if sub:
                ax.text(x + 14, y + 40, sub[:26], ha="left", fontsize=7.5,
                        color="#71767f", fontproperties=font)
        else:
            ax.add_patch(Rectangle((x, y), w, h, facecolor=fill,
                                   edgecolor=border, linewidth=1.6))
            ax.text(x + 14, y + 20, title[:18], ha="left", fontsize=10,
                    fontweight="bold", fontproperties=font)
            if sub:
                ax.text(x + 14, y + 40, sub[:26], ha="left", fontsize=7.5,
                        color="#71767f", fontproperties=font)
    try:
        fig.savefig(path, facecolor="white")
        plt.close(fig)
        return True, ""
    except Exception as ex:
        plt.close(fig)
        return False, "写 PNG 失败: %s" % ex


def flow_waves(fm: "FlowModel") -> dict:
    """拓扑分层(Kahn 层号, 0 起): 同层节点互不依赖 —— 开扇出并行时同层齐跑.
    环里的节点给个兜底层号(体检反正会拦环). 返回 {nid: 层号}."""
    indeg = {n["id"]: 0 for n in fm.nodes}
    for e in fm.edges:
        indeg[e["to"]] = indeg.get(e["to"], 0) + 1
    waves = {}
    frontier = [n["id"] for n in fm.nodes if indeg.get(n["id"], 0) == 0]
    level = 0
    while frontier:
        nxt = []
        for nid in frontier:
            waves[nid] = level
            for e in fm.edges:
                if e["from"] == nid:
                    indeg[e["to"]] -= 1
                    if indeg[e["to"]] == 0:
                        nxt.append(e["to"])
        frontier = nxt
        level += 1
    for n in fm.nodes:                     # 环残留: 给个号免得徽章缺角
        if n["id"] not in waves:
            waves[n["id"]] = level
    return waves


def delete_flow(name: str) -> tuple:
    """删一条流水线(M18): 主文件连同 .bak 历史一起移入 FLOW_DIR/.trash/
    (不真删, 可手工找回). 撞名加 -2/-3 后缀(与 save_flow 的 .bak 轮转同款).
    返回 (ok, 人话说明)."""
    safe = _safe_name(name)
    if not safe:
        return False, "名字不可用"
    try:
        cands = sorted(n for n in os.listdir(FLOW_DIR)
                       if n == safe + ".json" or n.startswith(safe + ".json.bak"))
    except OSError:
        return False, "目录读不了"
    if not cands:
        return False, "没有这条流水线"
    trash = os.path.join(FLOW_DIR, ".trash")
    os.makedirs(trash, exist_ok=True)
    try:
        for n in cands:
            dst = os.path.join(trash, n)
            i = 2
            while os.path.exists(dst):
                dst = os.path.join(trash, "%s-%d" % (n, i))
                i += 1
            shutil.move(os.path.join(FLOW_DIR, n), dst)
    except OSError:
        return False, "移入回收区失败"
    return True, "已挪进回收区(.trash), 可手工找回"


def check_flow(fm: "FlowModel", available_labels: list) -> tuple:
    """流水线体检(M18): 零花费结构校验 → (errors, warnings) 两列人话问题.
    errors 拦真跑; warnings 提示但不拦. available_labels = 当前可用 agent 标签
    (家/型号, 跑前现场取 —— key 库可能变过)."""
    errors, warnings = [], []
    if is_diagram(fm):                 # M20: 纯图示零报(有环/缺块都是图, 不是病)
        return errors, warnings
    inputs = [n for n in fm.nodes if n.get("kind", "agent") == "input"]
    outputs = [n for n in fm.nodes if n.get("kind", "agent") == "output"]
    agents = [n for n in fm.nodes if n.get("kind", "agent") == "agent"]
    ids = {n["id"] for n in fm.nodes}
    cyc = fm.find_cycle()
    if cyc:
        names = [fm.node(i)["label"] or fm.node(i)["agent"] or i for i in cyc
                 if fm.node(i)]
        errors.append("有环(会死循环): %s" % " → ".join(names))
    for e in fm.edges:                          # 悬空端点(手改 JSON 可能出现)
        if e["from"] not in ids or e["to"] not in ids:
            errors.append("连线端点悬空: %s → %s" % (e["from"], e["to"]))
            continue
        if fm.node(e["from"]).get("kind", "agent") == "output" or \
           fm.node(e["to"]).get("kind", "agent") == "input":
            errors.append("端口违规(输出块只进不出/输入块只出不进): %s → %s"
                          % (e["from"], e["to"]))
    if not inputs:
        errors.append("没有输入块(▶ 输入, 流水线起点)")
    elif not any(n["text"].strip() for n in inputs):
        errors.append("输入块是空的(没有起点文本)")
    if len(inputs) > 1:
        warnings.append("有 %d 个输入块, 只用第一个" % len(inputs))
    if not outputs:
        errors.append("没有输出块(■ 输出, 结果汇点)")
    if len(outputs) > 1:
        warnings.append("有 %d 个输出块, 只用第一个" % len(outputs))
    if not agents:
        errors.append("没有 agent 块(中间干活的全没有)")
    known = set(available_labels or [])
    for n in agents:
        if (n.get("agent") or "") not in known:
            errors.append("节点 %s 的 agent 现在不可用: %r(去模型页查/换节点)"
                          % (n["label"] or n["id"], n.get("agent")))
    # 可达性: 从输入块出发, 输出块不可达 = 白跑; 不可达 agent = 永不执行
    if inputs:
        seen = set()
        stack = [n["id"] for n in inputs]
        while stack:
            nid = stack.pop()
            if nid in seen:
                continue
            seen.add(nid)
            stack.extend(e["to"] for e in fm.edges if e["from"] == nid)
        if outputs and not (seen & {n["id"] for n in outputs}):
            errors.append("输出块从输入块不可达(连不上)")
        for n in agents:
            if n["id"] not in seen:
                warnings.append("节点 %s 从输入不可达(永不执行)"
                                % (n["label"] or n["id"]))
    indeg = {n["id"]: 0 for n in fm.nodes}
    outdeg = {n["id"]: 0 for n in fm.nodes}
    for e in fm.edges:
        indeg[e["to"]] = indeg.get(e["to"], 0) + 1
        outdeg[e["from"]] = outdeg.get(e["from"], 0) + 1
    for n in agents:
        if indeg.get(n["id"], 0) == 0 and outdeg.get(n["id"], 0) == 0:
            warnings.append("节点 %s 孤立(无入边也无出边)"
                            % (n["label"] or n["id"]))
        elif indeg.get(n["id"], 0) == 0:
            warnings.append("节点 %s 没有入边(空输入照跑)"
                            % (n["label"] or n["id"]))
    return errors, warnings


# ------ 数据模型(纯逻辑) ------
# 全局运行设置(执行模块消费; 存进流水线 JSON)
DEFAULT_SETTINGS = {"rounds": 3, "time_limit_s": 300, "node_max_iters": 8,
                    "parallel": False}


class FlowModel:
    def __init__(self, name="未命名流水线"):
        self.name = name
        self.nodes = []    # {id, kind(agent/input/output), agent, x, y, label备注,
        #                    in_p, out_p, text(输入块内容)} + _私有
        self.edges = []    # {id, from, to, prompt} + _私有
        self.settings = dict(DEFAULT_SETTINGS)
        self._seq = 0

    def _next(self, p):
        self._seq += 1
        return "%s%d" % (p, self._seq)

    def add_node(self, agent, x, y, label="", in_p="", out_p="", kind="agent",
                 text=""):
        n = {"id": self._next("n"), "kind": kind, "agent": agent, "x": int(x),
             "y": int(y), "label": label, "in_p": in_p, "out_p": out_p,
             "text": text}
        self.nodes.append(n)
        return n

    def add_edge(self, from_id, to_id, prompt=""):
        if from_id == to_id:
            return None
        a, b = self.node(from_id), self.node(to_id)
        if (a is not None and a.get("kind", "agent") == "output") or \
           (b is not None and b.get("kind", "agent") == "input"):
            return None        # 输出块只进不出, 输入块只出不进
        for e in self.edges:
            if e["from"] == from_id and e["to"] == to_id:
                return None                     # 同向连线去重
        e = {"id": self._next("e"), "from": from_id, "to": to_id, "prompt": prompt}
        self.edges.append(e)
        return e

    def remove_node(self, nid):
        self.nodes = [n for n in self.nodes if n["id"] != nid]
        self.edges = [e for e in self.edges if nid not in (e["from"], e["to"])]

    def remove_edge(self, eid):
        self.edges = [e for e in self.edges if e["id"] != eid]

    def node(self, nid):
        return next((n for n in self.nodes if n["id"] == nid), None)

    def find_cycle(self) -> list:
        """DFS 找环(返回环上节点 id; 空=无环). 执行语义在试车场定, 这里只提示."""
        adj = {}
        for e in self.edges:
            adj.setdefault(e["from"], []).append(e["to"])
        state, stack = {}, []

        def dfs(u):
            state[u] = 1
            stack.append(u)
            for v in adj.get(u, []):
                if state.get(v) == 1:
                    return stack[stack.index(v):]
                if state.get(v, 0) == 0:
                    r = dfs(v)
                    if r:
                        return r
            stack.pop()
            state[u] = 2
            return None

        for n in self.nodes:
            if state.get(n["id"], 0) == 0:
                r = dfs(n["id"])
                if r:
                    return r
        return []

    def to_dict(self):
        return {"name": self.name,
                "nodes": [{k: v for k, v in n.items() if not k.startswith("_")}
                          for n in self.nodes],
                "edges": [{k: v for k, v in e.items() if not k.startswith("_")}
                          for e in self.edges],
                "settings": self.settings,
                "seq": self._seq}

    def load_dict(self, d):
        self.name = d.get("name") or "未命名流水线"
        self.nodes = [dict(n) for n in d.get("nodes") or []]
        for n in self.nodes:
            n.setdefault("kind", "agent")       # 旧档节点默认是 agent 块
        self.edges = [dict(e) for e in d.get("edges") or []]
        self.settings = dict(DEFAULT_SETTINGS, **(d.get("settings") or {}))
        try:
            self._seq = int(d.get("seq") or
                            max([int(n["id"][1:]) for n in self.nodes] +
                                [int(e["id"][1:]) for e in self.edges] + [0]))
        except (KeyError, ValueError):
            self._seq = 0


# ------ 智能组装厂(M11.1, 原试车场): prompt → 产线生成器(纯逻辑, 可单测) ------
# 与自进化大方向的第一块砖: agent 生产工件(流水线 JSON), 人审后进组装厂。
# 模型输出不可全信 → flow_from_spec 层自愈(补缺/丢坏/截超), notes 如实上报。
GEN_MAX_NODES = 12
GEN_MAX_EDGES = 20


def build_gen_messages(user_prompt, agent_labels, feedback=""):
    """生成器的消息对: system = spec 约定 + 可用 agent 清单; user = 需求。

    spec 故意比 FlowModel 原生格式简单: 节点用数组下标当 id, 坐标不劳模型
    烦心(layout_flow 统一排)。feedback 非空 = 解析失败后的重试轮。"""
    labels = "\n".join("- " + str(a) for a in agent_labels) or "- (无可用 agent)"
    sys_text = (
        "你是流水线生成器: 按用户需求, 产出一条 agent 流水线的 JSON。\n"
        "只输出一个 JSON 对象, 不要任何别的文字。\n\n"
        "格式(nodes 按执行顺序排, 用下标 0,1,2… 当 id):\n"
        '{"name": "流水线名(短)",\n'
        ' "nodes": [\n'
        '  {"kind": "input",  "label": "输入", "text": "起点文本(用户没给就空串"},\n'
        '  {"kind": "agent",  "agent": "必须从清单里原样选", "label": "块的备注名",\n'
        '   "in_p": "入口prompt: 进这个 agent 的话怎么改写", "out_p": "出口prompt: 它的输出交给下游前怎么改写"},\n'
        '  {"kind": "output", "label": "输出"}],\n'
        ' "edges": [{"from": "0", "to": "1", "prompt": "过线改写指令(可空串)"}]}\n\n'
        "规则:\n"
        "1. 恰好一个 kind=input 在最前, 恰好一个 kind=output 在最后, 中间是 agent 块。\n"
        "2. edges 的 from/to 用 nodes 下标的字符串。\n"
        "3. agent 字段必须从可用清单里原样选, 一个都不能自造。\n"
        "4. 可以分叉, 但不许成环。\n"
        "5. prompt 全中文, 写具体可执行的指令(如\"把收到的中文翻译成英文, 只回译文\")。\n"
        "6. 节点不超过 %d 个。\n\n可用 agent:\n%s" % (GEN_MAX_NODES, labels))
    user_text = user_prompt
    if feedback:
        user_text = ("%s\n\n你上一次的输出解析不了(%s)。重来: 这次只回一个合法的 "
                     "JSON 对象。" % (user_prompt, feedback))
    return [{"role": "system", "content": sys_text},
            {"role": "user", "content": user_text}]


def parse_flow_json(text):
    """模型回复 → spec dict. 两路抠取: ①```json 围栏 ②首个配对平衡的 {} 块
    (跳过字符串字面量里的花括号)。失败返 (None, 人话原因)。"""
    if not text or not text.strip():
        return None, "回复是空的"
    t = text.strip()
    m = re.search(r"```(?:json)?\s*(.+?)```", t, re.S)
    if m:
        t = m.group(1).strip()
    i = t.find("{")
    if i < 0:
        return None, "回复里没有 JSON"
    t = t[i:]
    depth, end, in_str, esc = 0, -1, False, False
    for j, ch in enumerate(t):
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = True
        elif ch == '"':
            in_str = not in_str
        elif not in_str:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = j
                    break
    if end < 0:
        return None, "JSON 没闭合"
    try:
        d = json.loads(t[:end + 1])
    except Exception as ex:
        return None, "JSON 解析失败: %s" % str(ex)[:80]
    if not isinstance(d, dict) or not isinstance(d.get("nodes"), list):
        return None, "JSON 里没有 nodes 数组"
    return d, ""


def layout_flow(fm):
    """Kahn 拓扑分层排布(就地改坐标): 层=列(x), 列内 y 堆叠。环上节点永远
    拿不到深度 → 落最右列 —— 天然无死循环(别改回 BFS 松弛: 环上会无限更新)。"""
    from collections import deque
    indeg = {n["id"]: 0 for n in fm.nodes}
    adj = {}
    for e in fm.edges:
        adj.setdefault(e["from"], []).append(e["to"])
        indeg[e["to"]] = indeg.get(e["to"], 0) + 1
    depth = {}
    q = deque(nid for nid, d in indeg.items() if d == 0)
    for nid in q:
        depth[nid] = 0
    while q:
        u = q.popleft()
        for v in adj.get(u, []):
            indeg[v] -= 1
            if indeg[v] == 0:
                depth[v] = depth[u] + 1
                q.append(v)
    maxd = max(depth.values()) if depth else 0
    cols = {}
    for n in fm.nodes:                     # 没深度的(环上/不可达) → 最右列+1
        d = depth.get(n["id"])
        if d is None:
            maxd += 1
            d = maxd
        cols.setdefault(d, []).append(n)
    for d, nodes in cols.items():
        for i, n in enumerate(nodes):
            n["x"] = 40 + d * 210
            n["y"] = 60 + i * 96


def flow_from_spec(spec, agent_labels, default_agent):
    """spec(下标 id) → (FlowModel, notes[]). 自愈规则: 恰好一个 input/一个
    output(缺了补/多了丢)、agent 名无效换默认、坏边丢、有环破环、超上限截断。"""
    import time as _t
    notes = []
    labels = [str(a) for a in (agent_labels or [])]
    fm = FlowModel()
    fm.name = _safe_name(str(spec.get("name") or "")) or (
        "生成-" + _t.strftime("%H%M"))
    nodes = [n for n in spec.get("nodes") or [] if isinstance(n, dict)]
    if len(nodes) > GEN_MAX_NODES:
        notes.append("节点超上限, 只留前 %d 个" % GEN_MAX_NODES)
        nodes = nodes[:GEN_MAX_NODES]

    def kind_of(n):
        return n.get("kind") if n.get("kind") in ("input", "output", "agent") \
            else "agent"                      # 未知 kind 当 agent 块(不丢, 好过缺)

    keep, seen_in, seen_out = [], False, False
    for src_idx, n in enumerate(nodes):       # 带 spec 原下标: edges 引用它
        k = kind_of(n)
        if k == "input":
            if seen_in:
                notes.append("多余的输入块已丢弃")
                continue
            seen_in = True
        if k == "output":
            if seen_out:
                notes.append("多余的输出块已丢弃")
                continue
            seen_out = True
        keep.append((src_idx, n, k))
    if not seen_in:
        keep.insert(0, (-1, {"kind": "input", "label": "输入", "text": ""}, "input"))
        notes.append("缺输入块, 已自动补")
    if not seen_out:
        keep.append((-2, {"kind": "output", "label": "输出"}, "output"))
        notes.append("缺输出块, 已自动补")

    id_map = {}                              # spec 原下标 → FlowModel 节点 id
    bad_agent = 0
    for src_idx, n, k in keep:
        if k == "agent":
            ag = str(n.get("agent") or "")
            if ag not in labels:
                ag = default_agent
                bad_agent += 1
            nid = fm.add_node(ag, 0, 0, label=str(n.get("label") or ""),
                              in_p=str(n.get("in_p") or ""),
                              out_p=str(n.get("out_p") or ""))["id"]
        elif k == "input":
            nid = fm.add_node("", 0, 0, kind="input",
                              label=str(n.get("label") or "输入"),
                              text=str(n.get("text") or ""))["id"]
        else:
            nid = fm.add_node("", 0, 0, kind="output",
                              label=str(n.get("label") or "输出"))["id"]
        id_map[str(src_idx)] = nid
    if bad_agent:
        notes.append("%d 个 agent 名无效, 已换成 %s" % (bad_agent, default_agent))

    edges = [e for e in spec.get("edges") or [] if isinstance(e, dict)]
    if len(edges) > GEN_MAX_EDGES:
        notes.append("连线超上限, 只留前 %d 条" % GEN_MAX_EDGES)
        edges = edges[:GEN_MAX_EDGES]
    dropped = 0
    for e in edges:
        f, t = id_map.get(str(e.get("from"))), id_map.get(str(e.get("to")))
        if not f or not t:
            dropped += 1
            continue
        if fm.add_edge(f, t, prompt=str(e.get("prompt") or "")) is None:
            dropped += 1                      # 自环/重复/口方向错
    if dropped:
        notes.append("%d 条无效连线已丢弃" % dropped)
    cyc = fm.find_cycle()
    if cyc:
        closing = [e for e in fm.edges        # 丢环的"回边"(末节点→首节点)
                   if e["from"] == cyc[-1] and e["to"] == cyc[0]]
        if not closing:                       # 兜底: 环上任意一条
            closing = [e for e in fm.edges
                       if e["from"] in cyc and e["to"] in cyc]
        if closing:
            fm.remove_edge(closing[0]["id"])
        notes.append("图里有环, 已断开一条边")
    layout_flow(fm)
    return fm, notes


def generate_flow(provider, user_prompt, agent_labels, default_agent):
    """prompt → (FlowModel|None, notes, err). 一次生成; 解析失败带反馈重试一次。"""
    msgs = build_gen_messages(user_prompt, agent_labels)
    last_err = ""
    for attempt in range(2):
        if attempt:
            msgs = build_gen_messages(user_prompt, agent_labels, feedback=last_err)
        r = provider.send(provider.build_payload(msgs))
        if r is None:
            return None, [], "生成请求失败: %s" % (provider.last_error or "未知")
        spec, err = parse_flow_json((r.message.get("content") or ""))
        if spec is None:
            last_err = err
            continue
        fm, notes = flow_from_spec(spec, agent_labels, default_agent)
        if not any(n.get("kind") == "agent" for n in fm.nodes):
            return None, [], "生成的流水线里没有 agent 块, 换个说法再试"
        return fm, notes, ""
    return None, [], "模型没回出可解析的 JSON(%s), 换个说法再试" % last_err


# ------ 编辑器 ------
def _tag_id(tags, prefix):
    for t in tags:
        if t.startswith(prefix + ":"):
            return t[len(prefix) + 1:]
    return None


class AgentBar(tk.Frame):
    """激活 agent 条(通用件): 「名字＋＋按钮」格子按条宽贪心换行, 行数超
    max_rows 收起+悬停展开. 组装厂与会话页共用(10-10 抽出).

    用法: 先构造(内部已首摆), 再把按钮/标签等 lead 控件 pack(side="left")
    进来, 最后再 reflow() 一次. on_pick(label) = ＋ 的回调.

    10-10 三层坑的家: ①行必须是格子的亲爹(in_= 摆进后创建的兄弟=被
    不透明行整片盖住, winfo 全 mapped 而像素全空) ②不 pack 的控件
    winfo_reqwidth 恒 1 → 量宽走 Font.measure ③重排内零事件处理
    (update_idletasks 会就地执行排队 after_idle=嵌套重排全灭)."""

    def __init__(self, master, agents_fn, on_pick, C, F, lab_size=9,
                 max_rows=2):
        tk.Frame.__init__(self, master, bg=C["bg"])
        self.C, self.F, self._ls = C, F, lab_size
        self.agents_fn, self.on_pick = agents_fn, on_pick
        self._max_rows = max_rows
        self.cells = []                  # 全部格子(测试锚)
        self.rows = []
        self.btns = {}                   # label → ＋按钮(测试锚)
        self.expanded = False
        self._w_cache = -1
        self._w_hist = []                # 近期宽度(自激振荡抑制)
        self._after = None
        self._f_lab = None               # 量宽字体(懒建)
        self._more = tk.Label(self, text="… 还有更多 agent, 鼠标悬停展开",
                              bg=C["bg"], fg=C["dim"], font=F(8))
        self.bind("<Configure>", self._on_config)
        self.bind("<Enter>", lambda e: self.set_rows(True))
        self.bind("<Leave>", self._leave)
        self.reflow()

    # lead = 除行/more 外已 pack 的孩子(消费方摆的按钮+标签)
    def _lead_w(self):
        excl = {id(r) for r in self.rows} | {id(self._more)}
        return sum(ch.winfo_reqwidth() + 14 for ch in self.winfo_children()
                   if ch.winfo_manager() == "pack" and id(ch) not in excl) + 14

    def _cell_w(self, label):
        import tkinter.font as tkfont
        if self._f_lab is None:
            self._f_lab = tkfont.Font(self, font=self.F(self._ls))
            self._f_plus = tkfont.Font(self, font=self.F(10, "bold"))
        return (min(self._f_lab.measure(label), 190)      # 与 wraplength 对齐
                + self._f_plus.measure("＋") + 14 + 5 + 4 + 12)

    def _make_cell(self, parent, label):
        C, F = self.C, self.F
        cell = tk.Frame(parent, bg=C["bg"])
        tk.Label(cell, text=label, bg=C["bg"], fg=C["text"], font=F(self._ls),
                 wraplength=190, justify="left").pack(side="left")
        from frontend import FlatBtn           # Mac 平替按钮同款(局部 import 免循环)
        b = FlatBtn(cell, text="＋", relief="flat", borderwidth=0,
                    highlightthickness=0, font=F(10, "bold"), padx=7, pady=0,
                    cursor="hand2", bg=C["accent"], fg="#ffffff",
                    activebackground=C["accent2"], activeforeground="#ffffff",
                      command=lambda lab=label: self.on_pick(lab))
        b.pack(side="left", padx=(5, 0))
        return cell, b

    def _on_config(self, e):
        if e.width == self._w_cache:
            return
        if e.width in self._w_hist:
            # 宽度跳回近期见过的值 = 自激振荡(自家重排改了请求宽 → 容器自调
            # 大小 → 又触发重排; 自动定尺寸的根窗口上实测 284↔195 死循环)。
            # 忽略之, 让几何收敛; 代价只是布局略保守, 格子一颗不丢。
            return
        self._w_hist.append(e.width)     # 连环 Configure 合并成一次重排
        if len(self._w_hist) > 8:
            self._w_hist.pop(0)
        self._w_cache = e.width
        if self._after is not None:
            try:
                self.after_cancel(self._after)
            except Exception:
                pass
        self._after = self.after_idle(self.reflow)

    def reflow(self):
        """按当前条宽重排全部格子(装不下换行); 行连格子销毁重建, 格子无状态."""
        self._after = None
        if not self.winfo_exists():
            return
        try:
            models = self.agents_fn() or []
            w = self.winfo_width()
            if w <= 1:
                w = 760
            avail = max(w - self._lead_w(), 140)
            for r in self.rows:          # 行销毁 = 行内格子全灭
                r.destroy()
            self.rows = []
            self.cells = []
            self.btns = {}
            row = tk.Frame(self, bg=self.C["bg"])
            row.pack(anchor="w")
            self.rows.append(row)
            x = 0
            for m in models:
                cw = self._cell_w(m["label"])
                if x + cw > avail and x > 0:
                    row = tk.Frame(self, bg=self.C["bg"])
                    row.pack(anchor="w")
                    self.rows.append(row)
                    x = 0
                cell, b = self._make_cell(row, m["label"])
                cell.pack(side="left", padx=(0, 12))
                self.cells.append(cell)
                self.btns[m["label"]] = b
                x += cw
            self.set_rows(self.expanded)
        except tk.TclError:
            pass

    def set_rows(self, expand):
        """折叠态: 最多露 max_rows 行, 悬停展开全部(行数不超时不折叠)."""
        self.expanded = expand
        for i, r in enumerate(self.rows):
            keep = expand or i < self._max_rows
            if keep and not r.winfo_manager():
                r.pack(anchor="w")
            elif not keep and r.winfo_manager():
                r.pack_forget()
        show_more = (not expand) and len(self.rows) > self._max_rows
        if show_more and not self._more.winfo_manager():
            self._more.pack(anchor="w")
        elif not show_more and self._more.winfo_manager():
            self._more.pack_forget()

    def _leave(self, e):
        # 移到子控件也触发父的 Leave(Tk Inferior 语义): 查指针真离开条区才收
        try:
            w = self.winfo_containing(e.x_root, e.y_root)
        except tk.TclError:
            w = None
        while w is not None and w is not self:
            w = w.master
        if w is not self:
            self.set_rows(False)


class GenDrawer(tk.Frame):
    """组装厂底部的「智能组装」抽屉(M11.1): 手柄点一下开/收, 按住往上拉调高.

    内容 = prompt→产线生成器(说句话让 agent 替你拼流水线), 生成结果
    「放进画布」直接换成编辑器当前档 —— 生成与手工调整同一张画布,
    生成器不再是独立模块(2026-10-12 用户拍板并入). 生成走一次性小调用
    (无工具无 loop), 直连 provider 不走事件总线; 产线落盘覆写留 .bak."""

    def __init__(self, master, theme, shell, on_load):
        C, F = theme["C"], theme["F"]
        super().__init__(master, bg=C["bg"], height=30)
        self.pack_propagate(False)          # 高度自己说了算(拖拽调), 不随内容撑
        self.C, self.F = C, F
        self.shell, self.on_load = shell, on_load
        self.MIN_H = 46                     # 只露手柄 = 收起
        self._open_h = 300
        self._drag = None
        self.q = queue.Queue()
        self._fm = None                     # 最近一次生成结果(「放进画布」用)
        self._busy = False
        self.on_done = None                 # 一次性完成回调(fm|None, notes, err); 桥用
        self._labels = []
        self._menu = None
        # 内容区(手柄上方; 收起时整个不 pack)
        self.content = tk.Frame(self, bg=C["bg"])
        self._build_gen()
        # 手柄(贴底, 常驻): 实心蓝底白字加粗 —— 主行动条样式, 用户嫌过
        # "太小太不显眼"(2026-10-12), 别改回浅灰细条
        self.handle = tk.Frame(self, bg=C["accent"], height=self.MIN_H,
                               cursor="sb_v_double_arrow")
        self.handle.pack(side="bottom", fill="x")
        self.handle.pack_propagate(False)
        self.hlabel = tk.Label(
            self.handle, bg=C["accent"], fg="#ffffff", font=F(10, "bold"),
            text="⌃ 智能组装 —— 说句话, 让 agent 替你拼流水线(点一下, 或按住往上拉)")
        self.hlabel.pack(fill="x")
        for w in (self.handle, self.hlabel):
            w.bind("<Button-1>", self._press)
            w.bind("<B1-Motion>", self._motion)
            w.bind("<ButtonRelease-1>", self._release)
        self.after(200, self._drain)

    # ---- 手柄: 点击开/收, 拖拽调高 ----
    def _press(self, ev):
        self._drag = {"y": ev.y_root, "h": self.winfo_height(), "moved": False}

    def _motion(self, ev):
        d = self._drag
        if d is None:
            return
        dy = ev.y_root - d["y"]
        if abs(dy) > 4:
            d["moved"] = True
        if not d["moved"]:
            return
        if not self.content.winfo_manager():     # 收起态开拉: 内容先回位
            self.content.pack(side="top", fill="both", expand=True)
        h = int(d["h"] - dy)                     # 往上拉(dy<0)=变高
        h = max(self.MIN_H, min(h, int(self.master.winfo_height() * 0.7)))
        self.configure(height=h)
        self.hlabel.configure(text="⌄ 智能组装 —— 松手定格, 拉到底边即收起")

    def _release(self, ev):
        d, self._drag = self._drag, None
        if d is None:
            return
        if not d["moved"]:                       # 纯点击 = 开/收
            if self.content.winfo_manager():
                self._collapse()
            else:
                self._set_open(self._open_h)
            return
        h = self.winfo_height()
        if h < self.MIN_H + 56:                  # 拉太矮 = 收起
            self._collapse()
        else:
            self._open_h = h

    def _set_open(self, h):
        self._open_h = h
        self.content.pack(side="top", fill="both", expand=True)
        self.configure(height=h)
        self.hlabel.configure(text="⌄ 智能组装 —— 按住手柄可调高矮, 点一下收起")

    def _collapse(self):
        self.content.pack_forget()
        self.configure(height=self.MIN_H)
        self.hlabel.configure(
            text="⌃ 智能组装 —— 说句话, 让 agent 替你拼流水线(点一下, 或按住往上拉)")

    # ---- 生成器内容 ----
    def _build_gen(self):
        from frontend import mk_btn
        C, F = self.C, self.F
        models = self.shell.available_models()
        if not models:
            tk.Label(self.content, text="还没有可用的 agent —— 去「模型」页导入 key 后回来",
                     bg=C["bg"], fg=C["yellow"], font=F(9)
                     ).pack(anchor="w", padx=16, pady=10)
            return
        top = tk.Frame(self.content, bg=C["bg"])
        top.pack(fill="x", padx=16, pady=(8, 2))
        tk.Label(top, text="生成用", bg=C["bg"], fg=C["dim"],
                 font=F(9)).pack(side="left")
        pick = self.shell._pick()
        self._labels = [m["label"] for m in models]
        default = next((m["label"] for m in models
                        if pick is not None and m["name"] == pick.name
                        and m["model"] == pick.model), self._labels[0])
        # 自绘下拉: 原生 OptionMenu 的立体边框对不上页面风格 —— 扁平按钮+白底蓝高亮
        self.model_var = tk.StringVar(value=default)
        self.btn_model = mk_btn(top, default + "  ▾", self._pick_model)
        self.btn_model.configure(font=F(9), padx=10, pady=3)
        self.btn_model.pack(side="left", padx=(8, 0))
        self.model_var.trace_add("write", lambda *a: self.btn_model.configure(
            text=self.model_var.get() + "  ▾"))
        self.stat = tk.Label(top, text="", bg=C["bg"], fg=C["dim"], font=F(9),
                             wraplength=300, justify="left")
        self.stat.pack(side="right", padx=10)
        self.btn_gen = mk_btn(top, "生成产线", self.on_generate, "accent")
        self.btn_gen.configure(font=F(10, "bold"), padx=18, pady=4)
        self.btn_gen.pack(side="right")
        mid = tk.Frame(self.content, bg=C["bg"])
        mid.pack(fill="x", padx=16, pady=(4, 2))
        self.prompt = tk.Text(mid, bg=C["input"], fg=C["text"],
                              insertbackground=C["text"], relief="flat",
                              font=F(10), padx=10, pady=8, height=2, wrap="word",
                              highlightthickness=1, highlightbackground=C["border"],
                              highlightcolor=C["accent"])
        self.prompt.pack(side="left", fill="both", expand=True)
        tk.Label(mid, text="例: 三步流水线——中译英 → 润色 → 一句话总结",
                 bg=C["bg"], fg=C["dim"], font=F(8), wraplength=150,
                 justify="left").pack(side="left", padx=(10, 0))
        self.result = tk.Frame(self.content, bg=C["bg"])

    def _pick_model(self):
        """弹出模型选择菜单(白底/蓝高亮/扁平, 与页面配色一致)."""
        if self._menu is not None:                 # 上一只菜单收掉(防累积)
            try:
                self._menu.destroy()
            except tk.TclError:
                pass
        menu = tk.Menu(self.btn_model, tearoff=0, bg="#ffffff", fg=self.C["text"],
                       activebackground=self.C["accent"],
                       activeforeground="#ffffff", font=self.F(10), bd=0,
                       relief="flat", activeborderwidth=0)
        for lab in self._labels:
            menu.add_radiobutton(label=lab, variable=self.model_var)
        self._menu = menu
        try:
            menu.tk_popup(self.btn_model.winfo_rootx(),
                          self.btn_model.winfo_rooty()
                          + self.btn_model.winfo_height())
        finally:
            menu.grab_release()

    # ---- 生成(后台线程只 queue.put) ----
    def on_generate(self):
        if self._busy:
            return
        text = self.prompt.get("1.0", "end").strip()
        if not text:
            self.stat.configure(text="先说说要什么样的流水线", fg=self.C["yellow"])
            return
        label = self.model_var.get()
        pc = self.shell._provider_for(label)
        if pc is None:
            self.stat.configure(text="这个模型现在不可用(没 key)", fg=self.C["yellow"])
            return
        agents = list(self._labels)
        self._busy = True
        self.btn_gen.configure(state="disabled")
        self.stat.configure(text="◷ %s 生成中…(几十秒, 看模型)" % label,
                            fg=self.C["dim"])
        threading.Thread(target=self._run, args=(pc, text, agents, label),
                         daemon=True).start()

    def _run(self, pc, text, agents, default_agent):
        try:
            fm, notes, err = generate_flow(pc, text, agents, default_agent)
        except Exception as ex:
            self.q.put({"kind": "err", "err": "%s: %s" % (type(ex).__name__, ex)})
            return
        if fm is None:
            self.q.put({"kind": "err", "err": err or "生成失败"})
            return
        name = save_flow(fm)
        if not name:                      # 名字清洗后空 → 兜底名再存一次
            fm.name = "生成-" + time.strftime("%H%M%S")
            name = save_flow(fm)
        self.q.put({"kind": "ok", "fm": fm, "name": name, "notes": notes or []})

    def _fire_done(self, fm, notes, err):
        """一次性完成回调(platform 桥用): 触发即摘, 防用户后续手动生成串线."""
        cb, self.on_done = self.on_done, None
        if cb is None:
            return
        try:
            cb(fm, notes, err)
        except Exception:
            pass        # 回调崩了不伤抽屉主流程

    # ---- UI 线程 ----
    def _drain(self):
        try:
            if not self.winfo_exists():
                return                  # 页已销毁: 停表, 不留僵尸定时器
        except tk.TclError:
            return
        try:
            while True:
                msg = self.q.get_nowait()
                if msg.get("kind") == "ok":
                    self._busy = False
                    self.btn_gen.configure(state="normal")
                    self._fm = msg["fm"]
                    self.stat.configure(text="", fg=self.C["dim"])
                    self._render_result(msg["fm"], msg["name"],
                                        msg.get("notes") or [])
                    self._fire_done(msg["fm"], msg.get("notes") or [], "")
                elif msg.get("kind") == "err":
                    self._busy = False
                    self.btn_gen.configure(state="normal")
                    self.stat.configure(text="✗ %s" % msg.get("err"),
                                        fg=self.C["red"])
                    self._fire_done(None, [], msg.get("err") or "生成失败")
        except queue.Empty:
            pass
        self.after(200, self._drain)

    def _render_result(self, fm, name, notes):
        from frontend import mk_btn
        C = self.C
        for w in self.result.winfo_children():
            w.destroy()
        self.result.pack(fill="x", padx=16, pady=(2, 6))
        card = tk.Frame(self.result, bg=C["asstbg"])
        card.pack(fill="x")
        tk.Label(card, text="✓ 已生成: %s(已存档)" % name, bg=C["asstbg"],
                 fg=C["green"], font=self.F(9, "bold")
                 ).pack(anchor="w", padx=12, pady=(6, 1))
        order = sorted(fm.nodes, key=lambda n: (n["x"], n["y"]))
        chain = " → ".join((n["label"] or n["agent"] or n["kind"]) for n in order)
        tk.Label(card, text=chain, bg=C["asstbg"], fg=C["text"], font=self.F(9),
                 wraplength=640, justify="left").pack(anchor="w", padx=12)
        if notes:
            tk.Label(card, text="· " + "\n· ".join(notes), bg=C["asstbg"],
                     fg=C["yellow"], font=self.F(8), wraplength=640,
                     justify="left").pack(anchor="w", padx=12, pady=(1, 0))
        row = tk.Frame(card, bg=C["asstbg"])
        row.pack(anchor="e", padx=12, pady=(4, 8))
        mk_btn(row, "放进画布", self._load_into_editor, "accent").pack(side="right")
        mk_btn(row, "重新生成", self.on_generate).pack(side="right", padx=(0, 6))

    def _load_into_editor(self):
        if self._fm is not None:
            self.on_load(self._fm)               # 编辑器换档(FactoryEditor._load_fm)


class FactoryEditor(tk.Frame):
    """组装厂页主体: 顶部激活 agent 条 + 节点画布 + 右侧属性面板.

    theme = {"C": 配色dict, "F": 字体工厂} —— frontend 的 C/F 注入(免循环 import)."""

    def __init__(self, parent, agents_fn, theme, shell=None):
        super().__init__(parent, bg=theme["C"]["bg"])
        self.pack(fill="both", expand=True)     # 自己是 Frame, 得把自己挂上(实测坑)
        self.C, self.F = theme["C"], theme["F"]
        self.agents_fn = agents_fn
        self.shell = shell          # 主壳(智能组装抽屉要拿 available_models/_provider_for)
        self.fm = FlowModel()
        self.sel = None            # ("node", id) | ("edge", id) | None
        self._drag = None          # 节点拖动
        self._wire = None          # 连线拖动 {from, item}
        self._zk = 1.0             # 画布缩放系数(只影响渲染, 模型坐标不变)
        self._run_busy = False     # M18: 真跑进行中(顶栏按钮禁用/状态行保护)
        self._run_abort = None     # M18: 本轮 run 级中断旗(agent.AbortFlag)
        self.run_q = queue.Queue() # M18: worker/事件总线 → UI 线程队列
        self._build()
        self._render_all()
        self.after(200, self._drain_run)   # M18: 运行事件轮询(GenDrawer 同款)

    # ---- 布局 ----
    def _build(self):
        C, F = self.C, self.F
        head = tk.Frame(self, bg=C["bg"])
        head.pack(fill="x", padx=24, pady=(20, 2))
        tk.Label(head, text="组装厂", bg=C["bg"], fg=C["text"],
                 font=F(15, "bold")).pack(side="left")
        self.name_var = tk.StringVar(value=self.fm.name)
        self.name_var.trace_add("write", lambda *a: setattr(self.fm, "name",
                                                            self.name_var.get()))
        ent = tk.Entry(head, textvariable=self.name_var, bg=C["input"], fg=C["text"],
                       insertbackground=C["text"], relief="flat", font=F(10),
                       width=22, highlightthickness=1,
                       highlightbackground=C["border"], highlightcolor=C["accent"])
        ent.pack(side="left", padx=(14, 0), ipady=4, ipadx=6)
        from frontend import mk_btn            # 同款按钮(局部 import 免循环)
        self.btn_save = mk_btn(head, "保存", self._save, "accent")
        self.btn_save.pack(side="right", padx=3)
        self.btn_open = mk_btn(head, "打开", self._open)
        self.btn_open.pack(side="right", padx=3)
        self.btn_del = mk_btn(head, "删除当前", self._delete_current, "danger")
        self.btn_del.pack(side="right", padx=3)
        self.btn_new = mk_btn(head, "新建", self._new)
        self.btn_new.pack(side="right", padx=3)
        self.btn_settings = mk_btn(head, "⚙ 设置", self._settings)
        self.btn_settings.pack(side="right", padx=3)
        self.btn_check = mk_btn(head, "体检", self._checkup)
        self.btn_check.pack(side="right", padx=3)
        self.btn_export = mk_btn(head, "导出", self._export_dlg)   # M20: PNG/SVG
        self.btn_export.pack(side="right", padx=3)
        self.btn_run = mk_btn(head, "▶ 真跑", self._run_click, "accent")
        self.btn_run.pack(side="right", padx=3)
        # M20 修: 单键双态(换 text/command/配色) —— 不搞 pack_forget/pack 换身:
        # 在 after 回调里先 forget 再 pack 会把按钮窗口留在 unmapped(2026-10-14
        # 实锤: 收工按钮"还原"后 winfo_ismapped 恒 0, smoke §18 全红).
        self._run_on = False
        self.btn_run.bind("<Enter>",
                          lambda e: self.btn_run.configure(bg=self._run_hover()))
        self.btn_run.bind("<Leave>",
                          lambda e: self.btn_run.configure(bg=self._run_bg()))
        self.status = tk.Label(head, text="", bg=C["bg"], fg=C["green"], font=F(9))
        self.status.pack(side="right", padx=8)

        # 节点按钮与 agent 条分两排(2026-10-15 用户拍板"给agent换个行"):
        # 六颗＋按钮原先和 agent chips 同排, 把 AgentBar 的可用宽吃掉大半,
        # chips 折得太碎 —— 按钮一排管"造节点", agent 一排管"选脑子".
        tools = tk.Frame(self, bg=C["bg"])
        tools.pack(fill="x", padx=24, pady=(6, 0))
        # 输入/输出接口块: 流水线的起点文本与结果汇点; M20 图示四类(流程图用)
        mk_btn(tools, "＋ 输入", self._add_input_node).pack(side="left", padx=(0, 6))
        mk_btn(tools, "＋ 输出", self._add_output_node).pack(side="left", padx=(0, 6))
        mk_btn(tools, "＋ 决策", lambda: self._add_diagram_node("decision")
               ).pack(side="left", padx=(0, 6))
        mk_btn(tools, "＋ 存储", lambda: self._add_diagram_node("store")
               ).pack(side="left", padx=(0, 6))
        mk_btn(tools, "＋ 事件", lambda: self._add_diagram_node("event")
               ).pack(side="left", padx=(0, 6))
        mk_btn(tools, "＋ 注释", lambda: self._add_diagram_node("note")
               ).pack(side="left", padx=(0, 14))
        # 激活 agent 条 = 通用件 AgentBar(与前端会话页共用; 换行/折叠/像素
        # 可见性一脉), lead = 标签
        bar = self.bar = AgentBar(self, self.agents_fn, self._add_agent_node,
                                  C, F)
        bar.pack(fill="x", padx=24, pady=(2, 2))
        tk.Label(bar, text="激活的 agent", bg=C["bg"], fg=C["dim"],
                 font=F(9)).pack(side="left", padx=(0, 8))
        bar.reflow()                     # lead 摆完再排一遍(avail 扣掉 lead)

        # 智能组装抽屉(M11.1): 底部手柄, 点击/上拉展开生成器 —— 生成与手工
        # 调整同一张画布(独立模块版已并回, 2026-10-12 用户拍板). 先于 body pack
        # 占底(缩窗保命的同款 pack 顺序纪律).
        if self.shell is not None:
            self.drawer = GenDrawer(self, {"C": C, "F": F}, self.shell,
                                    self._load_fm)
            self.drawer.pack(side="bottom", fill="x")

        body = tk.Frame(self, bg=C["bg"])
        body.pack(fill="both", expand=True, padx=24, pady=(8, 20))
        # 画布区(带滚动)
        cwrap = tk.Frame(body, bg=C["bg"])
        cwrap.pack(side="left", fill="both", expand=True)
        self.cv = tk.Canvas(cwrap, bg="#fbfcfd", highlightthickness=1,
                            highlightbackground=C["border"], cursor="arrow")
        self.xsb = tk.Scrollbar(cwrap, orient="horizontal", command=self.cv.xview)
        self.ysb = tk.Scrollbar(cwrap, orient="vertical", command=self.cv.yview)
        self.cv.configure(xscrollcommand=self.xsb.set, yscrollcommand=self.ysb.set,
                          scrollregion=(0, 0, 2400, 1600))
        self.xsb.pack(side="bottom", fill="x")
        self.ysb.pack(side="right", fill="y")
        self.cv.pack(fill="both", expand=True)
        self.cv.bind("<Button-1>", self._on_press)
        self.cv.bind("<B1-Motion>", self._on_motion)
        self.cv.bind("<ButtonRelease-1>", self._on_release)
        self.cv.bind("<Motion>", self._on_hover)       # M18.1: 悬停认线
        self.cv.bind_all("<MouseWheel>",
                         lambda e: self._wheel(e), add="+")
        # 属性面板
        side = self.side = tk.Frame(body, bg=C["bg"], width=264)
        side.pack(side="left", fill="y", padx=(12, 0))
        side.pack_propagate(False)

    def _mods(self, e):
        """物理 Ctrl/Alt 是否按住. IME 会给 event.state 乱打 Alt 位(10-10 Enter
        事故同款教训), Windows 上用 GetAsyncKeyState 查键盘实况; 非 Windows
        才信 event.state 的位."""
        if sys.platform == "win32":
            try:
                import ctypes
                u = ctypes.windll.user32
                return (bool(u.GetAsyncKeyState(0x11) & 0x8000),
                        bool(u.GetAsyncKeyState(0x12) & 0x8000))
            except Exception:
                pass
        return bool(e.state & 0x0004), bool(e.state & 0x0008)

    def _wheel(self, e):
        try:
            w = self.cv.winfo_containing(e.x_root, e.y_root)
        except tk.TclError:
            return
        while w is not None and w is not self.cv:
            w = w.master
        if w is not self.cv:
            return                  # 指针不在画布上: 放行(别处自己滚)
        d = -1 if e.delta > 0 else 1
        ctrl, alt = self._mods(e)
        if ctrl:                    # Ctrl+滚轮: 缩放(滚轮向上=放大, 同浏览器惯例)
            self._zoom(1.15 if d < 0 else 1 / 1.15)
        elif alt:                   # Alt+滚轮: 左右翻
            self.cv.xview_scroll(d * 3, "units")
        else:                       # 裸滚轮: 上下翻
            self.cv.yview_scroll(d * 3, "units")

    def _sx(self, v):
        """模型坐标 → 画布像素(缩放系数只作用在渲染层)."""
        return int(v * self._zk)

    def _f(self, size, weight="normal"):
        return self.F(max(6, int(size * self._zk)), weight)

    def _zoom(self, factor):
        k2 = min(2.0, max(0.5, self._zk * factor))
        if k2 == self._zk:
            return
        # 记住视野中心的模型坐标, 缩放后滚回原位(锚定不跳)
        vw, vh = self.cv.winfo_width(), self.cv.winfo_height()
        mx = self.cv.canvasx(vw / 2) / self._zk
        my = self.cv.canvasy(vh / 2) / self._zk
        self._zk = k2
        self._render_all()
        try:
            self.cv.update_idletasks()
            reg = self.cv.bbox("all") or (0, 0, 1, 1)
            px, py = mx * self._zk, my * self._zk
            fx = (px - vw / 2 - reg[0]) / max(1, reg[2] - reg[0])
            fy = (py - vh / 2 - reg[1]) / max(1, reg[3] - reg[1])
            self.cv.xview_moveto(min(1.0, max(0.0, fx)))
            self.cv.yview_moveto(min(1.0, max(0.0, fy)))
        except tk.TclError:
            pass


    # ---- 画布渲染 ----
    def _render_all(self):
        self.cv.delete("all")
        self._wire = None
        self._hover_edge = None
        self._waves = flow_waves(self.fm)   # M18.1: 拓扑层(徽章+同层并行提示)
        for n in self.fm.nodes:
            self._draw_node(n)
        for e in self.fm.edges:
            self._draw_edge(e)
        self.cv.tag_raise("portoval")   # 端口浮到连线之上: 同端口拉第二根时按下判定不被既有线抢(2026-10-13)
        reg = self.cv.bbox("all")
        self.cv.configure(scrollregion=(reg[0] - 40, reg[1] - 40, reg[2] + 200,
                                        reg[3] + 160) if reg else (0, 0, 2400, 1600))
        self._render_side()

    def _draw_node(self, n):
        C = self.C
        nid = n["id"]
        kind = n.get("kind", "agent")
        sel = self.sel == ("node", nid)
        x, y = self._sx(n["x"]), self._sx(n["y"])
        w, h = self._sx(NODE_W), self._sx(NODE_H)
        # 输入块=绿(只出不进), 输出块=琥珀(只进不出), agent=白;
        # M20 图示四类: 决策=菱形琥珀, 存储=圆柱蓝, 事件=圆角绿, 注释=便签黄(无端口)
        style = {"input": ("#f0fdf4", "#16a34a", "▶ 输入", "输入源·流水线起点"),
                 "output": ("#fffbeb", "#a16207", "■ 输出", "输出汇·结果落点"),
                 "decision": ("#fff7ed", "#d97706", "◇ 决策", ""),
                 "store": ("#eff6ff", "#2563eb", "▭ 存储", ""),
                 "event": ("#ecfdf5", "#059669", "◈ 事件", ""),
                 "note": ("#fefce8", "#ca8a04", "✎ 注释", "")}.get(
                     kind, ("#ffffff", None, None, None))
        bg = style[0]
        border = style[1] or ("#d0d5dd" if not sel else C["accent"])
        if sel:
            border = C["accent"]
        # M18 运行描边: 跑中=蓝, 完成=绿, 失败=红(不落盘: to_dict 剥 _ 键)
        run = n.get("_run")
        if run == "run":
            border = C["accent"]
        elif run == "done":
            border = "#16a34a"
        elif run == "error":
            border = C["red"]
        title = (n["label"] or (style[2].split(" ", 1)[-1] if style[2] else n["agent"])
                 ) if kind != "agent" else (n["label"] or n["agent"])
        # 图示节点有 label 时不加"◇决策"前缀(形状自己会说话, 流程图标题要干净)
        prefix = (style[2].split(" ")[0] + " ") if style[2] and not (
            kind in ("decision", "store", "event", "note") and n["label"]) else ""
        sub = ((n.get("text") or "").strip() or
               (style[3] if kind != "agent" else n["agent"]))
        w2 = 2 if (sel or run) else 1
        items = []
        if kind == "decision":                         # 菱形
            items.append(self.cv.create_polygon(
                x + w // 2, y, x + w, y + h // 2, x + w // 2, y + h, x, y + h // 2,
                fill=bg, outline=border, width=w2, tags=("node:%s" % nid,)))
            items.append(self.cv.create_text(
                x + w // 2, y + h // 2 - (self._sx(8) if sub else 0),
                font=self._f(9, "bold"), fill=C["text"], justify="center",
                width=w - self._sx(30), text=(prefix + title)[:20],
                tags=("node:%s" % nid,)))
            if sub:
                items.append(self.cv.create_text(
                    x + w // 2, y + h // 2 + self._sx(10), font=self._f(8),
                    fill=C["dim"], justify="center", width=w - self._sx(30),
                    text=sub[:20], tags=("node:%s" % nid,)))
        elif kind == "store":                          # 圆柱(顶弧+身+底弧)
            r = self._sx(10)
            for pts, st in (((x + 2, y, x + w - 2, y + r * 2), (0, 180)),
                            ((x + 2, y + h - r * 2, x + w - 2, y + h), (180, 180))):
                items.append(self.cv.create_arc(
                    *pts, start=st[0], extent=st[1], style=tk.CHORD, fill=bg,
                    outline=border, width=w2, tags=("node:%s" % nid,)))
            items.append(self.cv.create_rectangle(
                x + 2, y + r, x + w - 2, y + h - r, fill=bg, outline=border,
                width=w2, tags=("node:%s" % nid,)))
            items.append(self.cv.create_text(
                x + self._sx(14), y + self._sx(12), anchor="nw",
                font=self._f(10, "bold"), fill=C["text"],
                text=(prefix + title)[:18], tags=("node:%s" % nid,)))
            if sub:
                items.append(self.cv.create_text(
                    x + self._sx(14), y + self._sx(34), anchor="nw",
                    font=self._f(8), fill=C["dim"], text=sub[:22],
                    tags=("node:%s" % nid,)))
        elif kind == "event":                          # 圆角(16 点 + smooth)
            items.append(self.cv.create_polygon(
                *_round_rect_pts(x, y, w, h, self._sx(12)), smooth=True,
                fill=bg, outline=border, width=w2, tags=("node:%s" % nid,)))
            items.append(self.cv.create_text(
                x + self._sx(14), y + self._sx(10), anchor="nw",
                font=self._f(10, "bold"), fill=C["text"],
                text=(prefix + title)[:18], tags=("node:%s" % nid,)))
            if sub:
                items.append(self.cv.create_text(
                    x + self._sx(14), y + self._sx(32), anchor="nw",
                    font=self._f(8), fill=C["dim"], text=sub[:26],
                    tags=("node:%s" % nid,)))
        elif kind == "note":                           # 便签(无端口)
            items.append(self.cv.create_rectangle(
                x, y, x + w, y + h, fill=bg, outline=border, width=w2,
                tags=("node:%s" % nid,)))
            items.append(self.cv.create_text(
                x + self._sx(14), y + self._sx(10), anchor="nw",
                font=self._f(10, "bold"), fill=C["text"],
                text=(prefix + title)[:18], tags=("node:%s" % nid,)))
            if sub:
                items.append(self.cv.create_text(
                    x + self._sx(14), y + self._sx(32), anchor="nw",
                    font=self._f(8), fill=C["dim"], text=sub[:26],
                    tags=("node:%s" % nid,)))
        else:                                          # 白块(input/output/agent)
            items.append(self.cv.create_rectangle(
                x, y, x + w, y + h, fill=bg, outline=border, width=w2,
                tags=("node:%s" % nid,)))
            items.append(self.cv.create_text(
                x + self._sx(14), y + self._sx(10), anchor="nw",
                font=self._f(10, "bold"), fill=C["text"],
                text=(prefix + title)[:18], tags=("node:%s" % nid,)))
            items.append(self.cv.create_text(
                x + self._sx(14), y + self._sx(32), anchor="nw", font=self._f(8),
                fill=C["dim"], text=(sub or "")[:26], tags=("node:%s" % nid,)))
        if kind == "agent" and (n["in_p"] or n["out_p"] or n["label"]):
            items.append(self.cv.create_oval(          # prompt 标记点
                x + w - self._sx(15), y + self._sx(8), x + w - self._sx(7),
                y + self._sx(16), fill=C["accent"], outline="",
                tags=("node:%s" % nid,)))
        if kind != "input" and kind != "note":         # 输入口(左): 输入块/注释没有
            items.append(self.cv.create_oval(
                x - 5, y + h // 2 - 5, x + 5, y + h // 2 + 5,
                fill="#ffffff", outline=border if style[1] else C["accent"],
                width=2, tags=("node:%s" % nid, "port_in:%s" % nid, "portoval")))
        if kind != "output" and kind != "note":        # 出口(右): 输出块/注释没有
            items.append(self.cv.create_oval(
                x + w - 5, y + h // 2 - 5, x + w + 5, y + h // 2 + 5,
                fill=C["accent"], outline=C["accent"],
                tags=("node:%s" % nid, "port_out:%s" % nid, "portoval")))
        wv = (self._waves or {}).get(nid)              # M18.1: 拓扑层徽章(只给可执行块)
        if wv is not None and kind in ("input", "agent", "output"):
            items.append(self.cv.create_text(
                x + w - self._sx(6), y + h - self._sx(6), anchor="se",
                font=self._f(9, "bold"), fill="#94a3b8",
                text=("⓪①②③④⑤⑥⑦⑧⑨⑩"[wv] if wv < 11 else str(wv)),
                tags=("node:%s" % nid,)))
        n["_items"] = items

    def _edge_geom(self, e):
        a, b = self.fm.node(e["from"]), self.fm.node(e["to"])
        return (self._sx(a["x"] + NODE_W),
                self._sx(a["y"]) + self._sx(NODE_H) // 2,
                self._sx(b["x"]), self._sx(b["y"]) + self._sx(NODE_H) // 2)

    def _draw_edge(self, e):
        C = self.C
        eid = e["id"]
        x1, y1, x2, y2 = self._edge_geom(e)
        sel = self.sel == ("edge", eid)
        hover = getattr(self, "_hover_edge", None) == eid
        idx = next((i for i, x in enumerate(self.fm.edges) if x["id"] == eid), 0)
        col = EDGE_COLORS[idx % len(EDGE_COLORS)]       # M18.1: 每条线自己的颜色
        items = [self.cv.create_line(
            x1, y1, x1 + self._sx(44), y1, x2 - self._sx(44), y2, x2, y2,
            smooth=True, splinesteps=12,
            width=3 if (sel or hover) else 2,
            fill=C["accent"] if sel else col, arrow=tk.LAST,
            tags=("edge:%s" % eid,))]
        mx, my = (x1 + x2) // 2, (y1 + y2) // 2
        items.append(self.cv.create_oval(          # 连线中点把手(点击选中)
            mx - 6, my - 6, mx + 6, my + 6,
            fill=C["accent"] if sel else col, outline="#ffffff",
            width=1, tags=("edge:%s" % eid,)))
        head = (e.get("prompt") or "").strip()
        if head:                                    # M18.1: 线上标签=prompt 头
            items.append(self.cv.create_text(
                mx, my - 12, text=head[:14] + ("…" if len(head) > 14 else ""),
                font=self._f(8), fill=col, anchor="s", tags=("edge:%s" % eid,)))
        e["_items"] = items

    def _redraw_edges_of(self, nid):
        for e in self.fm.edges:
            if nid in (e["from"], e["to"]):
                for it in e.get("_items") or []:
                    self.cv.delete(it)
                self._draw_edge(e)

    def _on_hover(self, ev):
        """M18.1: 鼠标悬停连线 → 加粗 + 状态行报"从谁 → 到谁 + prompt". 拖拽中不动."""
        if self._drag is not None or self._wire is not None:
            return
        try:
            cur = self.cv.find_withtag("current")
        except tk.TclError:
            return
        tags = self.cv.gettags(cur[0]) if cur else ()
        eid = _tag_id(tags, "edge")
        if eid == self._hover_edge:
            return
        if self._hover_edge:                # 还原旧悬停线
            old = next((x for x in self.fm.edges if x["id"] == self._hover_edge),
                       None)
            if old is not None:
                for it in old.get("_items") or []:
                    self.cv.delete(it)
                self._draw_edge(old)
        self._hover_edge = eid
        if eid:
            e = next((x for x in self.fm.edges if x["id"] == eid), None)
            if e is not None:
                for it in e.get("_items") or []:
                    self.cv.delete(it)
                self._draw_edge(e)
                a, b = self.fm.node(e["from"]), self.fm.node(e["to"])
                head = (e.get("prompt") or "").strip()
                self.status.configure(
                    text="连线: %s → %s%s" % (
                        (a["label"] or a["agent"] or "?") if a else "?",
                        (b["label"] or b["agent"] or "?") if b else "?",
                        (" · " + head[:30] + ("…" if len(head) > 30 else ""))
                        if head else ""),
                    fg=self.C["dim"])
        else:
            self._clear_status()

    # ---- 交互 ----
    def _on_press(self, ev):
        self.cv.focus_set()
        cur = self.cv.find_withtag("current")
        tags = self.cv.gettags(cur[0]) if cur else ()
        nid = _tag_id(tags, "port_out")
        if nid:                                    # 从出口起线
            self._wire = {"from": nid, "item": None}
            return
        eid = _tag_id(tags, "edge")
        if eid:
            self._select(("edge", eid))
            return
        nid = _tag_id(tags, "node")
        if nid:
            self._select(("node", nid))
            n = self.fm.node(nid)
            self._drag = {"id": nid, "x": ev.x, "y": ev.y}
            return
        self._select(None)                         # 点空白: 取消选中

    def _on_motion(self, ev):
        if self._drag is not None:
            n = self.fm.node(self._drag["id"])
            dx, dy = ev.x - self._drag["x"], ev.y - self._drag["y"]
            n["x"] = int(n["x"] + dx / self._zk)    # 像素位移换算回模型坐标
            n["y"] = int(n["y"] + dy / self._zk)
            for it in n.get("_items") or []:
                self.cv.move(it, dx, dy)
            self._redraw_edges_of(n["id"])
            self._drag.update(x=ev.x, y=ev.y)
        elif self._wire is not None:
            # 鼠标在窗口坐标里, 预览线在画布坐标里 —— 必须 canvasx/canvasy 换算,
            # 否则画布一滚动/缩放, 线就"不跟鼠标"(2026-10-13 用户实测: 同端口
            # 拉第二根起明显往下歪 = 视图滚过后窗口/画布坐标错位)
            cx, cy = self.cv.canvasx(ev.x), self.cv.canvasy(ev.y)
            if self._wire["item"] is None:
                a = self.fm.node(self._wire["from"])
                self._wire["item"] = self.cv.create_line(
                    self._sx(a["x"] + NODE_W),
                    self._sx(a["y"]) + self._sx(NODE_H) // 2, cx, cy,
                    width=2, fill=self.C["accent"], dash=(4, 3), arrow=tk.LAST)
            else:
                x1, y1, _, _ = self.cv.coords(self._wire["item"])
                self.cv.coords(self._wire["item"], x1, y1, cx, cy)

    def _on_release(self, ev):
        if self._wire is not None:
            if self._wire["item"] is not None:
                self.cv.delete(self._wire["item"])
            cx, cy = self.cv.canvasx(ev.x), self.cv.canvasy(ev.y)   # 同预览: 换算画布坐标
            hits = self.cv.find_overlapping(cx - 2, cy - 2, cx + 2, cy + 2)
            target = None
            for it in hits:
                nid = _tag_id(self.cv.gettags(it), "node")
                if nid and nid != self._wire["from"]:
                    target = nid
                    break
            if target:
                e = self.fm.add_edge(self._wire["from"], target)
                if e is not None:
                    self._draw_edge(e)
                    self._select(("edge", e["id"]))
            self._wire = None
        self._drag = None

    def _select(self, sel):
        self.sel = sel
        self._render_all()                         # 重画选中态 + 属性面板

    # ---- 兼容锚: 测试/诊断一直直摸这些名字, 实体在 self.bar(AgentBar) ----
    @property
    def _bar_cells(self):
        return self.bar.cells

    @property
    def _bar_rows(self):
        return self.bar.rows

    @property
    def _bar_more(self):
        return self.bar._more

    @property
    def _bar_expanded(self):
        return self.bar.expanded

    def _set_bar_rows(self, expand):
        self.bar.set_rows(expand)

    def _add_agent_node(self, agent_label):
        n = len(self.fm.nodes)
        self.fm.add_node(agent_label, 60 + (n % 5) * 210, 60 + (n % 6) * 96)
        self._render_all()

    def _add_input_node(self):
        n = len(self.fm.nodes)
        self.fm.add_node("", 30, 60 + (n % 6) * 96, kind="input",
                         label="输入%d" % (1 + sum(1 for x in self.fm.nodes
                                                   if x.get("kind") == "input")))
        self._render_all()

    def _add_diagram_node(self, kind):
        """M20: 图示节点(决策/存储/事件/注释) —— 画流程图用, 不参与执行."""
        names = {"decision": "决策", "store": "存储", "event": "事件",
                 "note": "注释"}
        n = len(self.fm.nodes)
        self.fm.add_node("", 700, 60 + (n % 6) * 96, kind=kind,
                         label="%s%d" % (names.get(kind, kind),
                                         1 + sum(1 for x in self.fm.nodes
                                                 if x.get("kind") == kind)))
        self._render_all()

    def _add_output_node(self):
        n = len(self.fm.nodes)
        self.fm.add_node("", 1500, 60 + (n % 6) * 96, kind="output",
                         label="输出%d" % (1 + sum(1 for x in self.fm.nodes
                                                    if x.get("kind") == "output")))
        self._render_all()

    def _settings(self):
        """全局运行设置(执行模块消费): 轮数/时限/单节点迭代上限/扇出并行."""
        from frontend import mk_btn
        C, F = self.C, self.F
        s = self.fm.settings
        box = tk.Toplevel(self)
        box.title("全局设置")
        box.configure(bg=C["panel"], padx=16, pady=14)
        box.transient(self)
        try:
            box.update_idletasks()
            x = self.winfo_rootx() + (self.winfo_width() - box.winfo_width()) // 2
            y = self.winfo_rooty() + (self.winfo_height() - box.winfo_height()) // 2
            box.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        tk.Label(box, text="全局设置", bg=C["panel"], fg=C["text"],
                 font=("default", 11, "bold")).pack(anchor="w")
        tk.Label(box, text="执行语义在执行模块定; 这里先存参数.", bg=C["panel"],
                 fg=C["dim"], font=F(9)).pack(anchor="w", pady=(2, 8))
        vars_ = {}

        def num_row(key, name, note):
            row = tk.Frame(box, bg=C["panel"])
            row.pack(fill="x", pady=3)
            v = tk.StringVar(value=str(s.get(key)))
            vars_[key] = v
            tk.Label(row, text=name, bg=C["panel"], fg=C["text"], font=F(10),
                     width=14, anchor="w").pack(side="left")
            tk.Entry(row, textvariable=v, bg=C["input"], fg=C["text"], width=10,
                     relief="flat", font=F(10), highlightthickness=1,
                     highlightbackground=C["border"],
                     highlightcolor=C["accent"]).pack(side="left", ipady=3, ipadx=4)
            tk.Label(row, text=note, bg=C["panel"], fg=C["dim"], font=F(8)
                     ).pack(side="left", padx=(8, 0))

        num_row("rounds", "跑几轮", "整条流水线的循环轮数(0=跑到满足为止, 慎用)")
        num_row("time_limit_s", "时限(秒)", "超时即停(0=不限)")
        num_row("node_max_iters", "单节点最大迭代", "一个 agent 块内最多跑几轮工具循环")
        par = tk.BooleanVar(value=bool(s.get("parallel")))
        vars_["parallel"] = par
        prow = tk.Frame(box, bg=C["panel"])
        prow.pack(fill="x", pady=3)
        tk.Checkbutton(prow, text="扇出并行", variable=par, bg=C["panel"],
                       fg=C["text"], font=F(10), activebackground=C["panel"]
                       ).pack(side="left")
        tk.Label(prow, text="一分多路的下游块同时跑(否则按连线顺序)", bg=C["panel"],
                 fg=C["dim"], font=F(8)).pack(side="left", padx=(8, 0))

        def do_save():
            for key in ("rounds", "time_limit_s", "node_max_iters"):
                try:
                    s[key] = max(0, int(vars_[key].get()))
                except ValueError:
                    pass
            s["parallel"] = bool(par.get())
            box.destroy()
            self.status.configure(text="✓ 设置已存(随流水线保存)", fg=C["green"])
            self.after(2500, self._clear_status)

        row = tk.Frame(box, bg=C["bg"])
        row.pack(anchor="e", pady=(10, 0))
        mk_btn(row, "取消", box.destroy).pack(side="left", padx=4)
        mk_btn(row, "保存", do_save, "accent").pack(side="left", padx=4)

    # ---- 属性面板 ----
    def _render_side(self):
        C, F = self.C, self.F
        for w in self.side.winfo_children():
            w.destroy()
        if self.sel is None:
            tk.Label(self.side, text="属性\n\n点节点 / 连线看它的输入输出与 prompt",
                     bg=C["bg"], fg=C["dim"], font=F(10), justify="left"
                     ).pack(anchor="w", padx=6, pady=10)
            return
        kind, kid = self.sel
        from frontend import mk_btn
        if kind == "node":
            n = self.fm.node(kid)
            if n is None:
                return
            nkind = n.get("kind", "agent")
            if nkind == "input":
                tk.Label(self.side, text="输入块", bg=C["bg"], fg=C["green"],
                         font=F(11, "bold")).pack(anchor="w", padx=6, pady=(10, 6))
                var = tk.StringVar(value=n["label"])
                var.trace_add("write", lambda *a: n.__setitem__("label", var.get()))
                tk.Label(self.side, text="备注(块上显示名)", bg=C["bg"], fg=C["dim"],
                         font=F(9)).pack(anchor="w", padx=6)
                tk.Entry(self.side, textvariable=var, bg=C["input"], fg=C["text"],
                         insertbackground=C["text"], relief="flat", font=F(10),
                         highlightthickness=1, highlightbackground=C["border"],
                         highlightcolor=C["accent"]).pack(fill="x", padx=6, ipady=4)
                tk.Label(self.side, text="输入内容(流水线的起点文本)", bg=C["bg"],
                         fg=C["dim"], font=F(9), wraplength=240,
                         justify="left").pack(anchor="w", padx=6, pady=(8, 2))
                txt = tk.Text(self.side, bg=C["input"], fg=C["text"],
                              insertbackground=C["text"], relief="flat", font=F(9),
                              height=8, wrap="word", highlightthickness=1,
                              highlightbackground=C["border"],
                              highlightcolor=C["accent"])
                txt.insert("1.0", n.get("text") or "")
                txt.bind("<KeyRelease>", lambda e, n=n, t=txt:
                         n.__setitem__("text", t.get("1.0", "end").rstrip("\n")))
                txt.pack(fill="x", padx=6)
                mk_btn(self.side, "删除节点", lambda: self._del_node(kid), "danger"
                       ).pack(anchor="w", padx=6, pady=12)
                return
            if nkind == "output":
                tk.Label(self.side, text="输出块", bg=C["bg"], fg=C["yellow"],
                         font=F(11, "bold")).pack(anchor="w", padx=6, pady=(10, 6))
                if n.get("_result"):        # M18: 上次真跑的结果
                    tk.Label(self.side, text="上次真跑结果", bg=C["bg"], fg=C["dim"],
                             font=F(9)).pack(anchor="w", padx=6, pady=(0, 4))
                    rt = tk.Text(self.side, bg=C["asstbg"], fg=C["text"],
                                 relief="flat", font=F(9), height=8, wrap="word")
                    rt.pack(fill="x", padx=6)
                    rt.insert("1.0", n["_result"])
                    rt.configure(state="disabled")
                else:
                    tk.Label(self.side, text="真跑的结果会汇到这个块.", bg=C["bg"],
                             fg=C["dim"], font=F(9), wraplength=240,
                             justify="left").pack(anchor="w", padx=6)
                var = tk.StringVar(value=n["label"])
                var.trace_add("write", lambda *a: n.__setitem__("label", var.get()))
                tk.Label(self.side, text="备注(块上显示名)", bg=C["bg"], fg=C["dim"],
                         font=F(9)).pack(anchor="w", padx=6, pady=(8, 0))
                tk.Entry(self.side, textvariable=var, bg=C["input"], fg=C["text"],
                         insertbackground=C["text"], relief="flat", font=F(10),
                         highlightthickness=1, highlightbackground=C["border"],
                         highlightcolor=C["accent"]).pack(fill="x", padx=6, ipady=4)
                mk_btn(self.side, "删除节点", lambda: self._del_node(kid), "danger"
                       ).pack(anchor="w", padx=6, pady=12)
                return
            if nkind in ("decision", "store", "event", "note"):
                # M20 图示节点: 备注 + 说明(画布上显示) + 删除
                names = {"decision": "决策", "store": "存储", "event": "事件",
                         "note": "注释"}
                tk.Label(self.side, text="%s块" % names[nkind], bg=C["bg"],
                         fg=C["text"], font=F(11, "bold")
                         ).pack(anchor="w", padx=6, pady=(10, 6))
                var = tk.StringVar(value=n["label"])
                var.trace_add("write", lambda *a: n.__setitem__("label", var.get()))
                tk.Label(self.side, text="标题(块上显示)", bg=C["bg"], fg=C["dim"],
                         font=F(9)).pack(anchor="w", padx=6)
                tk.Entry(self.side, textvariable=var, bg=C["input"], fg=C["text"],
                         insertbackground=C["text"], relief="flat", font=F(10),
                         highlightthickness=1, highlightbackground=C["border"],
                         highlightcolor=C["accent"]).pack(fill="x", padx=6, ipady=4)
                tk.Label(self.side, text="说明(第二行, 可写机制注)", bg=C["bg"],
                         fg=C["dim"], font=F(9)).pack(anchor="w", padx=6, pady=(8, 0))
                txt = tk.Text(self.side, bg=C["input"], fg=C["text"],
                              insertbackground=C["text"], relief="flat", font=F(9),
                              height=4, wrap="word", highlightthickness=1,
                              highlightbackground=C["border"],
                              highlightcolor=C["accent"])
                txt.insert("1.0", n.get("text") or "")
                txt.bind("<KeyRelease>", lambda ev, n=n, t=txt:
                         n.__setitem__("text", t.get("1.0", "end").rstrip("\n")))
                txt.pack(fill="x", padx=6)
                tk.Label(self.side, text="纯图示节点: 不参与真跑, 连线只表达流向.",
                         bg=C["bg"], fg=C["dim"], font=F(8), wraplength=240,
                         justify="left").pack(anchor="w", padx=6, pady=(6, 0))
                mk_btn(self.side, "删除节点", lambda: self._del_node(kid), "danger"
                       ).pack(anchor="w", padx=6, pady=12)
                return
            tk.Label(self.side, text="节点 · %s" % n["agent"], bg=C["bg"],
                     fg=C["text"], font=F(11, "bold"), wraplength=240,
                     justify="left").pack(anchor="w", padx=6, pady=(10, 6))
            wv = (self._waves or {}).get(kid)          # M18.1: 拓扑层说明
            if wv is not None:
                peers = sum(1 for x in self.fm.nodes
                            if (self._waves or {}).get(x["id"]) == wv) - 1
                tk.Label(self.side,
                         text=("第 %d 层%s" % (wv + 1, " · 开⚙「扇出并行」时与同层"
                               " %d 个节点齐跑" % peers if peers else "")),
                         bg=C["bg"], fg=C["dim"], font=F(8)
                         ).pack(anchor="w", padx=6, pady=(0, 4))
            var = tk.StringVar(value=n["label"])
            var.trace_add("write", lambda *a: n.__setitem__("label", var.get()))
            tk.Label(self.side, text="备注(块上显示名)", bg=C["bg"], fg=C["dim"],
                     font=F(9)).pack(anchor="w", padx=6)
            tk.Entry(self.side, textvariable=var, bg=C["input"], fg=C["text"],
                     insertbackground=C["text"], relief="flat", font=F(10),
                     highlightthickness=1, highlightbackground=C["border"],
                     highlightcolor=C["accent"]).pack(fill="x", padx=6, ipady=4)
            for key, name in (("in_p", "入口 prompt(进这个 agent 的话怎么改写)"),
                              ("out_p", "出口 prompt(输出交给下游前怎么改写)")):
                tk.Label(self.side, text=name, bg=C["bg"], fg=C["dim"],
                         font=F(9), wraplength=240, justify="left"
                         ).pack(anchor="w", padx=6, pady=(8, 2))
                txt = tk.Text(self.side, bg=C["input"], fg=C["text"],
                              insertbackground=C["text"], relief="flat", font=F(9),
                              height=4, wrap="word", highlightthickness=1,
                              highlightbackground=C["border"],
                              highlightcolor=C["accent"])
                txt.insert("1.0", n.get(key) or "")
                txt.bind("<KeyRelease>", lambda e, n=n, k=key, t=txt:
                         n.__setitem__(k, t.get("1.0", "end").rstrip("\n")))
                txt.pack(fill="x", padx=6)
            mk_btn(self.side, "删除节点", lambda: self._del_node(kid), "danger"
                   ).pack(anchor="w", padx=6, pady=12)
        else:
            e = next((x for x in self.fm.edges if x["id"] == kid), None)
            if e is None:
                return
            a, b = self.fm.node(e["from"]), self.fm.node(e["to"])
            tk.Label(self.side, text="连线\n%s → %s"
                     % ((a["label"] or a["agent"]) if a else "?",
                        (b["label"] or b["agent"]) if b else "?"),
                     bg=C["bg"], fg=C["text"], font=F(11, "bold"),
                     justify="left").pack(anchor="w", padx=6, pady=(10, 6))
            tk.Label(self.side, text="连线 prompt(数据过这条线时的改写指令)",
                     bg=C["bg"], fg=C["dim"], font=F(9), wraplength=240,
                     justify="left").pack(anchor="w", padx=6)
            txt = tk.Text(self.side, bg=C["input"], fg=C["text"],
                          insertbackground=C["text"], relief="flat", font=F(9),
                          height=6, wrap="word", highlightthickness=1,
                          highlightbackground=C["border"], highlightcolor=C["accent"])
            txt.insert("1.0", e.get("prompt") or "")
            txt.bind("<KeyRelease>", lambda ev, e=e, t=txt:
                     e.__setitem__("prompt", t.get("1.0", "end").rstrip("\n")))
            txt.pack(fill="x", padx=6)
            mk_btn(self.side, "删除连线", lambda: self._del_edge(kid), "danger"
                   ).pack(anchor="w", padx=6, pady=12)

    def _del_node(self, nid):
        self.fm.remove_node(nid)
        self._select(None)

    def _del_edge(self, eid):
        self.fm.remove_edge(eid)
        self._select(None)

    # ---- 文件 ----
    def _save(self):
        cyc = self.fm.find_cycle()
        if cyc and not is_diagram(self.fm):        # M20: 纯图示有环天经地义, 不拦
            names = [self.fm.node(i)["agent"] if self.fm.node(i) else i for i in cyc]
            if not messagebox.askokcancel(
                    "有环", "图里有环: %s\n真跑会拒绝执行(体检报错). 仍保存?"
                    % " → ".join(names)):
                return
        t = save_flow(self.fm)
        self.status.configure(text="✓ 已保存" if t else "✗ 名字不可用", fg=self.C["green"])
        self.after(2500, self._clear_status)

    def _clear_status(self):
        if self._run_busy:
            return                      # M18: 定时清空不许冲掉运行状态行
        try:
            if self.status.winfo_exists():
                self.status.configure(text="")
        except tk.TclError:
            pass

    def _new(self):
        self.fm = FlowModel()
        self.name_var.set(self.fm.name)
        self._select(None)

    def _load_fm(self, fm):
        """抽屉「放进画布」: 生成的流水线换成当前档(与 _open 的 do_open 同款三行)."""
        self.fm = fm
        self.name_var.set(fm.name)
        self._select(None)

    # ---- M18: 体检 / 真跑 / 删除当前 ----
    def _checkup(self):
        """免费体检: 结构校验(环/悬空/端口/缺块/agent 可用性/空输入), 零花费."""
        if is_diagram(self.fm):                    # M20: 纯图示不体检
            self.status.configure(text="✓ 纯图示(流程图), 不参与真跑",
                                  fg=self.C["green"])
            return True
        errors, warnings = check_flow(self.fm,
                                      [m["label"] for m in self.agents_fn()])
        if errors:
            messagebox.showerror("体检: 有错误",
                                 "\n".join("- " + x for x in errors))
            self.status.configure(text="✗ 体检不过: %d 处错误" % len(errors),
                                  fg=self.C["red"])
            return False
        if warnings:
            messagebox.showinfo("体检: 通过(有提醒)",
                                "\n".join("- " + x for x in warnings))
            self.status.configure(text="体检通过, %d 条提醒(不拦真跑)" % len(warnings),
                                  fg=self.C["yellow"])
            return True
        self.status.configure(text="✓ 体检通过, 可以真跑", fg=self.C["green"])
        return True

    def _run_click(self):
        if self._run_busy:
            return
        if is_diagram(self.fm):                    # M20: 纯图示没有可跑的块
            self.status.configure(text="这是纯图示(流程图), 没有可跑的 agent 块 —— "
                                       "用「导出」存成图片",
                                  fg=self.C["yellow"])
            return
        errors, warnings = check_flow(self.fm,
                                      [m["label"] for m in self.agents_fn()])
        if errors:
            messagebox.showerror("不能真跑", "\n".join("- " + x for x in errors))
            return
        if warnings and not messagebox.askokcancel(
                "体检提醒", "\n".join("- " + x for x in warnings) + "\n\n仍要真跑?"):
            return
        self._run_dialog()

    def _run_dialog(self):
        s = self.fm.settings or {}
        rounds = int(s.get("rounds") or 0)
        box = tk.Toplevel(self)
        box.title("真跑流水线")
        box.configure(bg=self.C["panel"], padx=16, pady=14)
        box.transient(self)
        try:
            box.update_idletasks()
            x = self.winfo_rootx() + (self.winfo_width() - box.winfo_width()) // 2
            y = self.winfo_rooty() + (self.winfo_height() - box.winfo_height()) // 2
            box.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        agents = [n for n in self.fm.nodes if n.get("kind", "agent") == "agent"]
        summary = "%d 个节点 × %s · 扇出并行%s · 单节点最多 %d 轮工具循环 · 时限 %ss" % (
            len(agents),
            ("%d 轮" % rounds) if rounds > 0 else "收敛模式(输出不变即停, 顶 10 轮)",
            "开" if s.get("parallel") else "关",
            max(1, int(s.get("node_max_iters") or 1)),
            int(s.get("time_limit_s") or 300))
        # M18.1: 图里有可并行分支时把话说破(画布上同层徽章同号 = 开并行齐跑)
        waves = flow_waves(self.fm)
        forks = sum(1 for wv in set(waves.values())
                    if sum(1 for x in self.fm.nodes
                           if waves.get(x["id"]) == wv) > 1)
        if forks:
            summary += ("\n此图有 %d 处可并行分支(画布上同号徽章=同层) —— "
                        % forks
                        + ("扇出并行已开: 同层节点会齐跑." if s.get("parallel")
                           else "扇出并行现为关: 会串行跑, 开⚙「扇出并行」可同时跑."))
        tk.Label(box, text=summary, bg=self.C["panel"], fg=self.C["text"],
                 font=("default", 10, "bold"), wraplength=380,
                 justify="left").pack(anchor="w", pady=(0, 6))
        tk.Label(box, text="真跑花真 key; 轮数/时限/并行在「⚙ 设置」里调.",
                 bg=self.C["panel"], fg=self.C["dim"], font=("default", 9)
                 ).pack(anchor="w", pady=(0, 8))
        var_write = tk.BooleanVar(value=False)
        tk.Checkbutton(box, text="允许节点写文件/执行命令(本session, 默认只读)",
                       variable=var_write, bg=self.C["panel"], fg=self.C["text"],
                       selectcolor=self.C["panel"], activebackground=self.C["panel"],
                       activeforeground=self.C["text"], font=("default", 9)
                       ).pack(anchor="w")
        var_spawn = tk.BooleanVar(value=False)
        tk.Checkbutton(box, text="允许节点派分身(成本倍增, 默认关)",
                       variable=var_spawn, bg=self.C["panel"], fg=self.C["text"],
                       selectcolor=self.C["panel"], activebackground=self.C["panel"],
                       activeforeground=self.C["text"], font=("default", 9)
                       ).pack(anchor="w", pady=(2, 0))

        def start():
            box.destroy()
            self._start_run(var_write.get(), var_spawn.get())

        row = tk.Frame(box, bg=self.C["panel"])
        row.pack(anchor="e", pady=(10, 0))
        from frontend import mk_btn
        mk_btn(row, "取消", box.destroy).pack(side="left", padx=4)
        mk_btn(row, "开始", start, "accent").pack(side="left", padx=4)
        box._start = start
        return box

    def _start_run(self, allow_write, allow_spawn):
        # P6: UI 线程一次预解析 label→Provider; 缺 key 直接拦(不花一分钱)
        resolve = {}
        for n in self.fm.nodes:
            if n.get("kind", "agent") == "agent" and self.shell is not None:
                pc = self.shell._provider_for(n["agent"])
                if pc is None:
                    self.status.configure(
                        text="✗ 节点 %s 的 agent 现在不可用(没 key)"
                             % (n["label"] or n["id"]), fg=self.C["red"])
                    return
                resolve[n["agent"]] = pc
        # P1: UI 线程快照(worker 只读快照; 画布再改不炸它)
        snap = FlowModel()
        snap.load_dict(self.fm.to_dict())
        import agent as agent_mod
        self._run_abort = agent_mod.AbortFlag()
        for n in self.fm.nodes:
            n.pop("_run", None)
            n.pop("_result", None)
        self._render_all()
        self._run_busy = True
        for b in (self.btn_save, self.btn_open, self.btn_del, self.btn_new,
                  self.btn_settings, self.btn_check, self.btn_export):
            b.configure(state="disabled")
        self._set_run_btn(running=True)
        self.status.configure(text="◷ 真跑准备中…", fg=self.C["dim"])
        threading.Thread(target=self._run_worker,
                         args=(snap, resolve, allow_write, allow_spawn),
                         daemon=True).start()

    def _run_worker(self, snap, resolve, allow_write, allow_spawn):
        """worker 线程: 只 put 队列, 绝不碰控件(前端铁律)."""
        import runflow
        import perms as perms_mod
        import instr

        def flow_ask(tool, args):
            name = tool.get("name", "?")
            if name == "ledger_score":
                return "allow"          # M21: 分包评分是环A自己的账, 恒放行
            return "allow" if allow_write else "deny"

        bus = instr.EventBus("flow:%s" % _safe_name(snap.name or "未命名"),
                             [self._flow_sink])
        try:
            d = runflow.run_flow(
                snap, resolve.get, bus, abort=self._run_abort,
                cwd=(self.shell.args.cwd or os.getcwd())
                if self.shell is not None else os.getcwd(),
                perms=perms_mod.Perms(ask_fn=flow_ask, rules={}),   # M23: 每跑独立勾选, 不吃持久规则
                allow_spawn=allow_spawn,
                # M21: 节点内的 spawn 挑模型三件(与聊天窗同款接线)
                sub_provider_fn=(self.shell._sub_provider_for
                                 if self.shell is not None else None),
                sub_models=(lambda: [x["label"] for x in self.shell.available_models()]
                            if self.shell is not None else []),
                sub_allow_other=(lambda: bool(
                    (provider_mod.load_settings().get("chat") or {})
                    .get("sub_allow_other", False))))
            self.run_q.put({"kind": "done", "d": d})
        except Exception as ex:
            self.run_q.put({"kind": "err",
                            "err": "%s: %s" % (type(ex).__name__, ex)})

    def _flow_sink(self, ev):
        self.run_q.put(ev)          # 事件总线回调(worker 线程) → UI 队列

    def _drain_run(self):
        try:
            if not self.winfo_exists():
                return
            while True:
                try:
                    item = self.run_q.get_nowait()
                except queue.Empty:
                    break
                self._handle_run_item(item)
        finally:
            try:
                self.after(200, self._drain_run)
            except tk.TclError:
                pass

    def _handle_run_item(self, item):
        if item.get("type") == "flow_node_start":
            d = item.get("data") or {}
            n = self.fm.node(d.get("nid"))
            if n is not None:
                n["_run"] = "run"
            self.status.configure(text="◷ 运行中 · 第%d轮 · %s"
                                       % (d.get("pass_no", 1),
                                          d.get("label") or d.get("nid")),
                                  fg=self.C["dim"])
            self._render_all()
        elif item.get("type") == "flow_node_finish":
            d = item.get("data") or {}
            n = self.fm.node(d.get("nid"))
            if n is not None:
                n["_run"] = "error" if not d.get("ok") else "done"
            self._render_all()
        elif item.get("kind") == "done":
            # 收工只认 worker 的权威汇总(flow_run_end 事件不管: 防双弹结果框)
            self._finish_run(item.get("d") or {})
        elif item.get("kind") == "err":
            self._finish_run({"errors": [("run", "执行器", item.get("err") or "")]})

    def _run_bg(self):
        return "#fdecec" if self._run_on else self.C["accent"]

    def _run_hover(self):
        return "#f8d7d7" if self._run_on else self.C["accent2"]

    def _set_run_btn(self, running):
        self._run_on = running
        self.btn_run.configure(
            state="normal",
            text=("■ 中止" if running else "▶ 真跑"),
            command=(self._abort_run if running else self._run_click),
            bg=self._run_bg(), fg=(self.C["red"] if running else "#ffffff"),
            activebackground=self._run_hover(),
            activeforeground=(self.C["red"] if running else "#ffffff"))

    def _abort_run(self):
        if self._run_abort is not None:
            self._run_abort.set()
        self.status.configure(text="◷ 中止中…(在飞节点后台收尾)", fg=self.C["yellow"])
        self.btn_run.configure(state="disabled")

    def _finish_run(self, d):
        self._run_busy = False
        for b in (self.btn_save, self.btn_open, self.btn_del, self.btn_new,
                  self.btn_settings, self.btn_check, self.btn_export):
            b.configure(state="normal")
        self._set_run_btn(running=False)
        out_node = next((n for n in self.fm.nodes
                         if n.get("kind", "agent") == "output"), None)
        if out_node is not None and d.get("output"):
            out_node["_result"] = d["output"]
        tot = sum(u.get("total_tokens", 0) or 0
                  for u in (d.get("usage_by_node") or {}).values())
        if d.get("aborted"):
            self.status.configure(text="◼ 已中止 · %d 轮 · %d tokens"
                                       % (d.get("passes_done", 0), tot),
                                  fg=self.C["yellow"])
        elif d.get("timed_out"):
            self.status.configure(text="✗ 超时 · %d 轮 · %d tokens"
                                       % (d.get("passes_done", 0), tot),
                                  fg=self.C["red"])
        elif d.get("errors"):
            first = (d["errors"][0][2] if d["errors"] and len(d["errors"][0]) > 2
                     else "执行失败")
            self.status.configure(text="✗ 失败: %s" % str(first)[:40],
                                  fg=self.C["red"])
        else:
            self.status.configure(text="✓ 完成 · %d 轮 · %d tokens · %.1fs"
                                       % (d.get("passes_done", 0), tot,
                                          d.get("wall_s", 0)),
                                  fg=self.C["green"])
        self._render_all()
        self._show_result(d)

    def _show_result(self, d):
        box = tk.Toplevel(self)
        box.title("运行结果 · %s" % self.name_var.get())
        box.configure(bg=self.C["panel"], padx=14, pady=12)
        box.transient(self)
        try:
            box.update_idletasks()
            x = self.winfo_rootx() + (self.winfo_width() - box.winfo_width()) // 2
            y = self.winfo_rooty() + (self.winfo_height() - box.winfo_height()) // 2
            box.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        state = ("◼ 已中止" if d.get("aborted") else "⏱ 超时"
                 if d.get("timed_out") else "✗ 失败" if d.get("errors")
                 else "✓ 完成")
        head = "%s · %d 轮 · %.1fs · 共 %d tokens" % (
            state, d.get("passes_done", 0), d.get("wall_s", 0), sum(
                u.get("total_tokens", 0) or 0
                for u in (d.get("usage_by_node") or {}).values()))
        tk.Label(box, text=head, bg=self.C["panel"], fg=self.C["text"],
                 font=("default", 11, "bold")).pack(anchor="w")
        txt = tk.Text(box, bg="#ffffff", fg=self.C["text"], relief="flat",
                      font=self.F(9), width=72, height=20, wrap="word",
                      highlightthickness=1, highlightbackground=self.C["border"])
        txt.pack(fill="both", expand=True, pady=8)
        lines = []
        if d.get("output"):
            lines.append("── 最终输出 ──\n" + d["output"])
        lines.append("\n── 各节点用量 ──")
        for nid, u in sorted((d.get("usage_by_node") or {}).items()):
            n = self.fm.node(nid)
            label = (n["label"] or n["agent"] or nid) if n else nid
            lines.append("- %s: in %s / out %s / total %s" % (
                label, u.get("prompt_tokens", 0), u.get("completion_tokens", 0),
                u.get("total_tokens", 0)))
        if d.get("errors"):
            lines.append("\n── 错误 ──")
            for e in d["errors"]:
                lines.append("- %s: %s" % (e[1] if len(e) > 1 else "?",
                                           e[2] if len(e) > 2 else str(e)))
        txt.insert("1.0", "\n".join(lines))
        txt.configure(state="disabled")
        from frontend import mk_btn
        mk_btn(box, "关闭", box.destroy, "accent").pack(anchor="e", pady=(8, 0))
        box._txt = txt
        return box

    def _export_dlg(self):
        """M20: 导出 PNG/SVG(默认存桌面, 文件名=流水线名)."""
        from tkinter import filedialog
        name = _safe_name(self.name_var.get()) or "流水线"
        box = tk.Toplevel(self)
        box.title("导出图示")
        box.configure(bg=self.C["panel"], padx=16, pady=14)
        box.transient(self)
        fmt_var = tk.StringVar(value="png")
        tk.Label(box, text="格式", bg=self.C["panel"], fg=self.C["text"],
                 font=("default", 10, "bold")).pack(anchor="w")
        for val, lab in (("png", "PNG(微信可发/入 Word, 需本机有 matplotlib)"),
                         ("svg", "SVG(纯向量, 可无限放大入报告)")):
            tk.Radiobutton(box, text=lab, value=val, variable=fmt_var,
                           bg=self.C["panel"], fg=self.C["text"],
                           selectcolor=self.C["panel"],
                           activebackground=self.C["panel"],
                           activeforeground=self.C["text"], font=("default", 9)
                           ).pack(anchor="w")

        def do():
            fmt = fmt_var.get()
            path = filedialog.asksaveasfilename(
                initialdir=os.path.join(os.path.expanduser("~"), "Desktop"),
                initialfile="%s.%s" % (name, fmt),
                defaultextension="." + fmt,
                filetypes=[("PNG 图片", "*.png"), ("SVG 矢量图", "*.svg")])
            if not path:
                return
            ok, err = (flow_to_png if fmt == "png" else flow_to_svg)(self.fm,
                                                                     path)
            box.destroy()
            self.status.configure(text=("✓ 已导出 %s" % path) if ok
                                  else "✗ %s" % err,
                                  fg=self.C["green"] if ok else self.C["red"])

        row = tk.Frame(box, bg=self.C["panel"])
        row.pack(anchor="e", pady=(10, 0))
        from frontend import mk_btn
        mk_btn(row, "取消", box.destroy).pack(side="left", padx=4)
        mk_btn(row, "导出", do, "accent").pack(side="left", padx=4)
        box._do, box._fmt = do, fmt_var
        return box

    def _delete_current(self):
        name = self.name_var.get().strip()
        if not name:
            self.status.configure(text="先给流水线起个名字", fg=self.C["yellow"])
            return
        if not messagebox.askokcancel(
                "删除流水线", "把「%s」从流水线库移入回收区(.trash)? "
                "画布还是草稿, 不受影响." % name):
            return
        ok, note = delete_flow(name)
        self.status.configure(
            text=("✓ %s(画布仍是草稿, 保存会重新落盘)" % note) if ok
            else "✗ %s" % note,
            fg=self.C["green"] if ok else self.C["red"])

    def _open(self):
        flows = list_flows()
        if not flows:
            self.status.configure(text="还没有存过流水线", fg=self.C["yellow"])
            return
        import time as _t
        box = tk.Toplevel(self)
        box.title("打开流水线")
        box.configure(bg=self.C["panel"], padx=14, pady=12)
        box.transient(self)
        try:
            box.update_idletasks()
            x = self.winfo_rootx() + (self.winfo_width() - box.winfo_width()) // 2
            y = self.winfo_rooty() + (self.winfo_height() - box.winfo_height()) // 2
            box.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        tk.Label(box, text="选一条流水线", bg=self.C["panel"], fg=self.C["text"],
                 font=("default", 11, "bold")).pack(anchor="w")
        lb = tk.Listbox(box, bg="#ffffff", fg=self.C["text"], relief="flat",
                        font=self.F(10), width=36, height=min(10, len(flows)),
                        highlightthickness=1, highlightbackground=self.C["border"])
        for fl in flows:
            lb.insert("end", "%s  (%s)" % (fl["name"],
                                           _t.strftime("%m-%d %H:%M", _t.localtime(fl["mtime"]))))
        lb.pack(fill="both", padx=6, pady=8)
        lb.selection_set(0)

        def do_open():
            sel = lb.curselection()
            if not sel:
                return
            fm = load_flow(flows[sel[0]]["name"])
            box.destroy()
            if fm is None:
                self.status.configure(text="✗ 读失败", fg=self.C["red"])
                return
            self.fm = fm
            self.name_var.set(fm.name)
            self._select(None)

        def do_delete():
            sel = lb.curselection()
            if not sel:
                return
            name = flows[sel[0]]["name"]
            if not messagebox.askokcancel("删除流水线",
                                          "把「%s」移入回收区(.trash)? 可手工找回." % name):
                return
            ok, note = delete_flow(name)
            if not ok:
                messagebox.showerror("删除流水线", note)
                return
            flows[:] = list_flows()
            lb.delete(0, "end")                     # 原地重建列表
            for fl in flows:
                lb.insert("end", "%s  (%s)" % (fl["name"], _t.strftime(
                    "%m-%d %H:%M", _t.localtime(fl["mtime"]))))
            if flows:
                lb.selection_set(min(sel[0], len(flows) - 1))
            else:
                box.destroy()
            self.status.configure(text="✓ 已删除「%s」(在 .trash)" % name,
                                  fg=self.C["green"])

        from frontend import mk_btn
        row = tk.Frame(box, bg=self.C["bg"])
        row.pack(anchor="e")
        mk_btn(row, "取消", box.destroy).pack(side="left", padx=4)
        mk_btn(row, "🗑 删除", do_delete, "danger").pack(side="left", padx=4)
        mk_btn(row, "打开", do_open, "accent").pack(side="left", padx=4)
        lb.bind("<Double-Button-1>", lambda e: do_open())

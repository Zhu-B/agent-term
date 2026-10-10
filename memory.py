# -*- coding: utf-8 -*-
"""memory.py — 跨会话记忆卡(M9): 共享记忆库的存储层.

定位: 所有聊天窗口/所有 agent 共用的一叠"记忆卡" —— 每张卡 = 一个 .md 文件,
文件名(去后缀)= 卡名. 内容是给 agent 看的持久事实/偏好/项目背景, 注入会话
即被该会话的 agent 读到(不可撤销: 上下文只能越压越实, 没有"吐回去").

与 AGENT.md 的分工: AGENT.md = 每任务自动注入的静态约定; 记忆卡 = 按需手动/
工具注入的动态事实. 谁在什么时候读了哪张卡, 走 memory_read 事件落 trace
(研究口径: 记忆消费行为可回放).

家法: 目录在 ~/.agent-term/memory/(仓库外); AT_MEMORY_DIR 可重定向(测试缝).

分区(M9.1 忆库): 留档区 archive = MEM_DIR 根; 遗忘区 forget = MEM_DIR/forget/.
两区**都随时可读**(聊天窗卡列 / agent 的 memory 工具) —— 区别只在遗忘区的卡
每逢周末自动清理(用户 10-10 拍板: 遗忘≠不可读, 只是会过期).
"""
from __future__ import annotations

import os
import re
import time

MEM_DIR = os.environ.get("AT_MEMORY_DIR") or os.path.join(
    os.path.expanduser("~"), ".agent-term", "memory")

TITLE_MAX = 40          # 卡名长度上限(列宽有限, 超长截断显示, 存储仍全名)
CONTENT_CAP = 8000      # 单卡读取注入上限(防爆上下文; 文件本体不截)
_BAD = re.compile(r'[\\/:*?"<>|\r\n\t]')


def _zone_dir(zone: str = "archive") -> str:
    return MEM_DIR if zone == "archive" else os.path.join(MEM_DIR, "forget")


def _safe_title(title: str) -> str:
    """卡名 → 安全文件名词: 去非法字符/首尾空白, 空结果返回 ''."""
    return _BAD.sub("", (title or "").strip())


def list_cards(zone: str = "all") -> list:
    """卡片清单: [{title, mtime, size, head, zone}], 按修改时间倒序(新卡在前).
    zone = "all"(默认: 两区合并, 每张带 zone 标) | "archive" | "forget"."""
    out = []
    for z in (("archive", "forget") if zone == "all" else (zone,)):
        d = _zone_dir(z)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            if not name.endswith(".md"):
                continue
            path = os.path.join(d, name)
            try:
                if not os.path.isfile(path):
                    continue
                stat = os.stat(path)
                with open(path, encoding="utf-8", errors="replace") as f:
                    head = (f.read(120) or "").strip().replace("\n", " ")
            except OSError:
                continue
            out.append({"title": name[:-3], "mtime": stat.st_mtime,
                        "size": stat.st_size, "head": head, "zone": z})
    out.sort(key=lambda c: c["mtime"], reverse=True)
    return out


def find_zone(title: str) -> str:
    """这张卡在哪区: "archive" | "forget" | ""(没有)."""
    t = _safe_title(title)
    for z in ("archive", "forget"):
        if t and os.path.isfile(os.path.join(_zone_dir(z), t + ".md")):
            return z
    return ""


def read_card(title: str, zone: str = "") -> str:
    """读一张卡(整卡文本, 超 CONTENT_CAP 截断加标记). zone 空=两区都找(留档优先);
    没有这张卡返回 ''."""
    t = _safe_title(title)
    if not t:
        return ""
    for z in ("archive", "forget") if not zone else (zone,):
        try:
            with open(os.path.join(_zone_dir(z), t + ".md"), encoding="utf-8",
                      errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        if len(text) > CONTENT_CAP:
            text = text[:CONTENT_CAP] + "\n…(该卡超 %d 字符已截断)" % CONTENT_CAP
        return text
    return ""


def card_exists(title: str, zone: str = "") -> bool:
    """卡是否存在. zone 空=两区任一存在(默认); 指定 zone=只看那区."""
    t = _safe_title(title)
    if not t:
        return False
    zs = ("archive", "forget") if not zone else (zone,)
    return any(os.path.isfile(os.path.join(_zone_dir(z), t + ".md")) for z in zs)


def write_card(title: str, content: str, zone: str = "archive") -> str:
    """新建/覆写一张卡(覆写前留 .bak, 与 write 工具同规矩). 返回安全卡名,
    名字非法/为空返回 ''."""
    t = _safe_title(title)
    if not t:
        return ""
    d = _zone_dir(zone)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, t + ".md")
    if os.path.exists(path):                 # 覆写留底: 记忆被改也可追溯
        try:
            bak = path + ".bak"
            n = 1
            while os.path.exists(bak):
                n += 1
                bak = "%s.bak-%d" % (path, n)
            os.replace(path, bak)
        except OSError:
            pass
    with open(path, "w", encoding="utf-8") as f:
        f.write(content or "")
    return t


def move_zone(title: str, src: str, dst: str) -> str:
    """卡换区(留档↔遗忘). 目标区同名卡不覆盖(加序号). 返回落位卡名, 失败 ''."""
    t = _safe_title(title)
    if not t or src == dst:
        return ""
    sp = os.path.join(_zone_dir(src), t + ".md")
    if not os.path.isfile(sp):
        return ""
    os.makedirs(_zone_dir(dst), exist_ok=True)
    final, dp = t, os.path.join(_zone_dir(dst), t + ".md")
    n = 1
    while os.path.exists(dp):
        n += 1
        final = "%s-%d" % (t, n)
        dp = os.path.join(_zone_dir(dst), final + ".md")
    try:
        os.replace(sp, dp)
    except OSError:
        return ""
    return final


def delete_card(title: str, zone: str = "archive") -> bool:
    """彻底删除: 直接消失 —— 不进遗忘区; 连同覆写历史(.bak*)一并扫掉."""
    t = _safe_title(title)
    if not t:
        return False
    d = _zone_dir(zone)
    p = os.path.join(d, t + ".md")
    if not os.path.exists(p):
        return False
    try:
        os.remove(p)
    except OSError:
        return False
    import glob as _g
    for tail in _g.glob(os.path.join(d, t + ".md.bak*")):
        try:
            os.remove(tail)
        except OSError:
            pass
    return True


def purge_forget() -> int:
    """清空遗忘区(硬删全部 .md). 返回清掉的卡数."""
    d = _zone_dir("forget")
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    n = 0
    for name in names:
        if name.endswith(".md"):
            try:
                os.remove(os.path.join(d, name))
                n += 1
            except OSError:
                pass
    return n


def weekend_purge(today=None) -> str:
    """周末自动清理遗忘区: 周六/周日调用才动手, 每个 ISO 周最多一次
    (标记 .last_purge). 非周末调用=不动. 返回结果一句话(today 参数供测试)."""
    import datetime
    d = today or datetime.date.today()
    if d.weekday() < 5:
        return "非周末, 遗忘区不动"
    os.makedirs(MEM_DIR, exist_ok=True)
    marker = os.path.join(MEM_DIR, ".last_purge")
    iso = d.isocalendar()
    week = "%04d-W%02d" % (iso[0], iso[1])
    try:
        with open(marker, encoding="utf-8") as f:
            if f.read().strip() == week:
                return "本周已清过, 遗忘区不动"
    except OSError:
        pass
    n = purge_forget()
    try:
        with open(marker, "w", encoding="utf-8") as f:
            f.write(week)
    except OSError:
        pass
    return "周末清理: 遗忘区清掉 %d 张" % n


def fmt_mtime(ts: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts))

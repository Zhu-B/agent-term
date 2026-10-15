# -*- coding: utf-8 -*-
"""version.py — M12a 客制化与回滚: 软件自身的版本快照 / 事无巨细日志 / 一键回滚.

定位: 未来「客制化」(agent 改软件/自进化)的保险 —— 先建保险再上刀枪.
被跟踪对象 = agent-term 仓库根的源码文件(全量二进制备份, ~780KB/版, 不做增量:
简单=可靠). 记录对标 GitHub: 每版逐文件 +新增行/−删除行 + 完整 diff, 落在
manifest.md(人读, 事无巨细).
命令行逃生口(M12b): python version.py list · python version.py rollback vNNNN
—— 界面被客制化改崩也能在终端查版本、回滚(兜底防线).

安全底线(结构性保证, 不是规则约定):
  - 回滚**只覆盖、永不删除** —— 快照里没有的新文件原样保留(关键系统不能被删);
  - 回滚前强制自动快照 → 回滚本身可再回滚;
  - 快照与还原全走二进制复制, 编码/换行零损耗.

存储: ~/.agent-term/versions/ (AT_VERSIONS_DIR 测试缝)
  manifest.md   版本日志(每版一节)
  vNNNN/        快照(扁平镜像) + meta.json
WATCH_BASE 是模块变量(默认=仓库根), 测试指到临时目录 —— 冒烟绝不碰真仓库.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import sys
import time

WATCH_BASE = os.path.dirname(os.path.abspath(__file__))   # 测试缝: 指向临时目录
VERSION_DIR = os.environ.get("AT_VERSIONS_DIR") or os.path.join(
    os.path.expanduser("~"), ".agent-term", "versions")
# 跟踪范围: 仓库根一层(非递归). providers.json/mcp.json(本地配置)、run/tmp/
# wechat-eye(子模块) 天然不在内.
_EXTRA = ("README.md", "start.bat", "start-gui.bat",
          "providers.example.json", "mcp.example.json")

# ------ 客制化防护(M12b): agent 改软件的"绝不能碰"清单 ------
# 铁律来源=用户拍板"一定不能改动回滚功能和其他核心的功能". 行为层(提示词点名)+
# 结构层(check_protected 收工自动还原)双保险; 新建文件不受限(会照常入版).
PROTECTED = frozenset([
    "version.py",    # 回滚本体 —— 它没了保险就没了
    # 核心机械(agent loop/权限/工具/总线/会话/记忆/MCP/入口/批跑/底层件/视觉管道)
    "agent.py", "driver.py", "provider.py", "tools.py", "instr.py", "perms.py",
    "session.py", "memory.py", "mcpclient.py", "at.py", "tui.py", "usage.py",
    "knobs.py", "runlab.py", "dropfiles.py", "extract_pdf.py", "vision.py",
    "skills.py",     # 技能包存储层(M17)
    "runflow.py",    # 流水线执行器(M18)
    "ledger.py",     # 分包账本(M19)
    "web.py",        # 联网工具后端(M22)
    "hooks.py",      # 工具前后钩子(M25)
    "bgtask.py",     # 后台任务(M26)
    "sched.py",      # 定时任务(M27)
    "mcpserver.py",  # MCP server 模式(M29)
])
# 可改白名单 = 其余被跟踪文件(frontend/factory/voice/prompts/测试/README/start.bat)


def is_protected(path: str) -> bool:
    """该路径是否受保护. 按 basename 归一判定(正反斜杠/绝对相对/大小写一律)
    —— agent 用什么姿势写都拦得住; 子目录里的同名文件不误伤(取 basename 后
    仍要求路径不在子目录? v1 从宽: 只看文件名, 保护从严不误放)."""
    if not path:
        return False
    name = os.path.basename(str(path).replace("\\", "/")).lower()
    return name in PROTECTED


_VSTORE_PAT = re.compile(r"(^|[/\\\s\"'$])versions([/\\\s\"')]|$)")


def guard_bash_command(cmd: str) -> str:
    """客制化流程的 bash 硬防线(2026-10-13 用户拍板): 命令串命中版本库/应用数据
    目录 → 硬拒(不弹框, deny 回喂自纠). 防 bash 绕道删掉"回滚保险"本身 ——
    ~/.agent-term(版本库/记忆/钥匙所在)与裸 versions 路径段一律禁碰.
    返回 "" = 放行; 否则为拒绝原因(人话). 纯函数, 可无 tk 单测."""
    s = str(cmd or "")
    if ".agent-term" in s:
        return ("命令涉及 ~/.agent-term(版本库/记忆/钥匙所在) —— 客制化不该碰用户"
                "数据目录; 要改软件请直接 write/edit 仓库文件")
    if _VSTORE_PAT.search(s):
        return "命令里出现 versions 目录 —— 版本库是回滚保险, 客制化流程禁止触碰"
    return ""


def check_protected(pre_vid: str):
    """收工完整性校验: 受保护文件当前 sha1 与 pre_vid 版比对, 有偏差(改了/删了)
    的从该版快照**自动还原**(防 bash/git 绕道偷改). 返回被还原的文件名列表."""
    meta = _read_meta(pre_vid) if pre_vid else None
    if meta is None:
        return []
    vdir = os.path.join(VERSION_DIR, pre_vid)
    fixed = []
    for name in meta.get("files") or {}:
        if not is_protected(name):
            continue
        cur = os.path.join(WATCH_BASE, name)
        try:
            if os.path.exists(cur) and _sha(cur) == meta["files"][name]:
                continue
            shutil.copyfile(os.path.join(vdir, name), cur)
            fixed.append(name)
        except OSError:
            continue
    return fixed


def watched_files() -> list:
    """被跟踪的文件名(仓库根一层, 排序稳定)."""
    try:
        names = os.listdir(WATCH_BASE)
    except OSError:
        return []
    out = [n for n in names
           if os.path.isfile(os.path.join(WATCH_BASE, n))
           and (n.endswith(".py") or n in _EXTRA)]
    return sorted(out)


def _sha(path: str) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_text(path: str) -> str:
    """快照文件 → 文本(diff/显示用; 解码失败替换, 原件永不动)."""
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _diff_stats(old: str, new: str):
    """行级 (+新增, −删除) 计数(replace 拆两头)."""
    sm = difflib.SequenceMatcher(a=old.splitlines(), b=new.splitlines(),
                                 autojunk=False)
    add = rem = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        rem += i2 - i1
        add += j2 - j1
    return add, rem


def _unified(old: str, new: str, name: str) -> str:
    lines = list(difflib.unified_diff(
        old.splitlines(), new.splitlines(), fromfile="旧/" + name,
        tofile="新/" + name, lineterm=""))
    return "\n".join(lines)


def _read_meta(vid: str):
    try:
        with open(os.path.join(VERSION_DIR, vid, "meta.json"),
                  encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def list_versions() -> list:
    """全部版本, 新→旧: [{id, ts, source, note, nfiles, add, del, parent, nchg}]."""
    out = []
    try:
        names = os.listdir(VERSION_DIR)
    except OSError:
        return out
    for n in names:
        if not (n.startswith("v") and n[1:].isdigit()):
            continue
        meta = _read_meta(n)
        if meta is None:
            continue
        chg = meta.get("changes") or {}
        out.append({"id": n, "ts": meta.get("ts") or 0,
                    "source": meta.get("source") or "", "note": meta.get("note") or "",
                    "parent": meta.get("parent") or "",
                    "nfiles": len(meta.get("files") or {}),
                    "add": sum(v[0] for v in chg.values() if v and v[1] is not None),
                    "del": sum(v[1] for v in chg.values() if v and v[1] is not None),
                    "nchg": len(chg)})
    out.sort(key=lambda x: (x["ts"], x["id"]), reverse=True)
    return out


def create_version(source: str = "手动", note: str = "", force: bool = False):
    """把当前被跟踪文件全量入档. 与上一版完全一致且非 force → (None, 原因)不落空版.

    force=True = 用户明确要标记当前状态(起了名字), 内容没变也照建 —— 空版
    噪音防的是误点, 防不了也不该防有意标记."""
    files = watched_files()
    if not files:
        return None, "没有可跟踪的文件"
    hashes = {}
    for n in files:
        try:
            hashes[n] = _sha(os.path.join(WATCH_BASE, n))
        except OSError:
            pass                            # 读不了的文件不入档(不炸)
    versions = list_versions()
    last_meta = _read_meta(versions[0]["id"]) if versions else None
    if last_meta is not None and last_meta.get("files") == hashes and not force:
        return None, "内容与 %s 完全一致, 没有变化" % last_meta["id"]
    # 编号高水位(含 trash): 删过的号不回收 —— 与窗口序号"永不回收"同款家法,
    # 防"删 v0003 后再建又出 v0003"让 manifest 历史里两个 v0003 打架
    vid = "v%04d" % (max(_used_numbers() or {0}) + 1)
    vdir = os.path.join(VERSION_DIR, vid)
    os.makedirs(vdir, exist_ok=True)
    for n in hashes:
        shutil.copyfile(os.path.join(WATCH_BASE, n), os.path.join(vdir, n))
    # 与父版的逐文件 +/− (含"父版有、现在没有"=已删除, 记 [0, None] 特标)
    changes = {}
    if last_meta is not None:
        pdir = os.path.join(VERSION_DIR, last_meta["id"])
        for n, h in hashes.items():
            if last_meta["files"].get(n) == h:
                continue
            old = _read_text(os.path.join(pdir, n)) if n in last_meta["files"] else ""
            a, r = _diff_stats(old, _read_text(os.path.join(vdir, n)))
            changes[n] = [a, r]
        for n in last_meta["files"]:
            if n not in hashes:
                changes[n] = [0, None]      # None = 文件已不在(回滚也不会删它)
    meta = {"id": vid, "ts": time.time(), "source": source, "note": note,
            "parent": last_meta["id"] if last_meta else "",
            "files": hashes, "changes": changes}
    with open(os.path.join(vdir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    _append_manifest(meta, vdir,
                     os.path.join(VERSION_DIR, last_meta["id"])
                     if last_meta else "")
    return vid, ""


def _used_numbers() -> set:
    """已在用的版本号(vNNNN): 主目录 + trash/ 一起数 —— 删过的号不回收."""
    nums = set()
    for d in (VERSION_DIR, os.path.join(VERSION_DIR, "trash")):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            m = re.match(r"v(\d+)", n)
            if m:
                nums.add(int(m.group(1)))
    return nums


def _manifest_note(line: str) -> None:
    """往 manifest 追加一行流水注记(删除等操作; 不改既有小节)."""
    try:
        os.makedirs(VERSION_DIR, exist_ok=True)
        with open(os.path.join(VERSION_DIR, "manifest.md"), "a",
                  encoding="utf-8", newline="\n") as f:
            f.write("\n> %s · %s\n" % (line, time.strftime("%Y-%m-%d %H:%M")))
    except OSError:
        pass


def delete_version(vid: str):
    """删除一个版本(挪走不真删, 家法): 回滚后不想要的旧记录从主列表清出去.

    快照整体挪到 versions/trash/<vid>_<时间戳>/ —— 后悔药留在文件系统里,
    主列表/回滚不再看它; 当前软件文件与 manifest 日志不受影响.
    **纪元基线(首版/定型版, parent 为空)绝不可删** —— 它是整条回滚链的根,
    删了要命; 判定看结构(parent 字段)不认名字(source 文本, 用户也能起名"定型").
    返回 (ok, 说明)."""
    versions = list_versions()
    if not any(v["id"] == vid for v in versions):
        return False, "没有这个版本"
    meta = _read_meta(vid) or {}
    if not meta.get("parent"):
        # 结构判定: 无父版 = 本纪元基线(首版或定型版). 名字别信 —— source/note
        # 是自由文本, "定型"二字也可能出现在用户自己的备注里.
        return False, ("%s 是本纪元的基线版本(首版/定型), 整条回滚链的根 —— "
                       "不能删除; 想清历史请用「定型」重开纪元" % vid)
    if len(versions) <= 1:
        return False, "这是仅存的一个版本 —— 删了就没有可回滚的快照了(先建新版本再删)"
    vdir = os.path.join(VERSION_DIR, vid)
    trash = os.path.join(VERSION_DIR, "trash")
    try:
        os.makedirs(trash, exist_ok=True)
        dst = os.path.join(trash, "%s_%s" % (vid, time.strftime("%Y%m%d-%H%M%S")))
        shutil.move(vdir, dst)
    except OSError as ex:
        return False, "删除失败: %s" % ex
    _manifest_note("🗑 %s 已删除(快照挪至 trash/, 手工可找回)" % vid)
    return True, "已删除 %s(快照挪到 versions/trash/, 以后想找回可手工取)" % vid


def diff_text(vid: str, name: str) -> str:
    """某版本某文件对父版的 unified diff(从两份快照现算, 随时可复现)."""
    meta = _read_meta(vid)
    if meta is None:
        return ""
    new = _read_text(os.path.join(VERSION_DIR, vid, name))
    if not meta.get("parent"):
        return "(初始版本, 无对比基准)"
    old = _read_text(os.path.join(VERSION_DIR, meta["parent"], name))
    return _unified(old, new, name)


def rollback_to(vid: str) -> dict:
    """一键回滚: 先存"回滚前自动快照"(可再滚回), 再把该版文件逐个覆盖回去.

    只覆盖、永不删除 —— 该版之后新增的文件原样保留."""
    meta = _read_meta(vid)
    if meta is None:
        return {"error": "没有这个版本"}
    pre_id, _why = create_version(source="回滚前自动快照",
                                   note="回滚到 %s 前的现场" % vid)
    vdir = os.path.join(VERSION_DIR, vid)
    restored = []
    for n in meta.get("files") or {}:
        src = os.path.join(vdir, n)
        if os.path.exists(src):
            try:
                shutil.copyfile(src, os.path.join(WATCH_BASE, n))
                restored.append(n)
            except OSError:
                pass
    untouched = sorted(set(watched_files()) - set(meta.get("files") or {}))
    return {"restored": restored, "untouched": untouched, "pre_id": pre_id}


def finalize(note: str = ""):
    """合并改动(定型): 当前版本视为最终版 —— 旧版本与日志整体**归档**(挪进
    archive/<时间戳>/, 不删除), 纪元重开: 当前状态建成新基线 v0001.

    定型后旧版本不再出现在列表、不可再回退(这正是定型的含义); 归档目录
    留了后悔药(手工可救). 返回 (新基线id, 归档路径, err)."""
    versions = list_versions()
    if not versions:
        return None, "", "还没有任何版本, 无从定型"
    if len(versions) == 1 and not versions[0]["parent"]:
        return None, "", "只有一个基线版本, 没有改动可合并"
    arch = os.path.join(VERSION_DIR, "archive",
                        time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(arch, exist_ok=True)
    for v in versions:
        src = os.path.join(VERSION_DIR, v["id"])
        if os.path.isdir(src):
            try:
                shutil.move(src, os.path.join(arch, v["id"]))
            except OSError:
                pass
    mp = os.path.join(VERSION_DIR, "manifest.md")
    if os.path.exists(mp):
        try:
            shutil.move(mp, os.path.join(arch, "manifest.md"))
        except OSError:
            pass
    tp = os.path.join(VERSION_DIR, "trash")        # 删过的版本也随纪元归档 ——
    if os.path.isdir(tp):                          # 否则高水位跨纪元会顶掉新基线 v0001
        try:
            shutil.move(tp, os.path.join(arch, "trash"))
        except OSError:
            pass
    vid, why = create_version("定型", note or "当前版本定型", force=True)
    return vid, arch, "" if vid else why


def _append_manifest(meta: dict, vdir: str, parent_dir: str) -> None:
    """版本日志(人读, 事无巨细): 每版一节, 逐文件统计 + 完整 diff."""
    os.makedirs(VERSION_DIR, exist_ok=True)
    path = os.path.join(VERSION_DIR, "manifest.md")
    head = ""
    if not os.path.exists(path):
        head = ("# agent-term 版本日志(客制化与回滚)\n\n"
                "由「客制化与回滚」模块维护 —— 事无细记每版改了什么, 是一键回滚的依据.\n"
                "快照在同目录 vNNNN/ 下; 回滚只覆盖、永不删除; 回滚前自动存快照.\n\n")
    lines = [head] if head else []
    ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(meta["ts"]))
    chg = meta.get("changes") or {}
    if not meta.get("parent"):
        lines.append("## %s · %s · %s%s\n" % (
            meta["id"], ts, meta["source"],
            (" · " + meta["note"]) if meta["note"] else ""))
        lines.append("初始快照: %d 个文件入档(无对比基准). 清单:\n"
                     % len(meta["files"]))
        lines.append("\n".join("- " + n for n in sorted(meta["files"])) + "\n")
    else:
        tot_a = sum(v[0] for v in chg.values() if v and v[1] is not None)
        tot_d = sum(v[1] for v in chg.values() if v and v[1] is not None)
        lines.append("## %s · %s · %s%s\n" % (
            meta["id"], ts, meta["source"],
            (" · " + meta["note"]) if meta["note"] else ""))
        if not chg:
            lines.append("基于 %s · 跟踪 %d 文件 · 内容与上版完全一致(标记版)\n"
                         % (meta["parent"], len(meta["files"])))
        else:
            lines.append("基于 %s · 跟踪 %d 文件 · 变更 %d (+%d −%d)\n"
                         % (meta["parent"], len(meta["files"]), len(chg),
                            tot_a, tot_d))
        for n in sorted(chg):
            a, r = chg[n]
            if r is None:
                lines.append("### %s —— 已删除(回滚不会删文件)\n" % n)
                continue
            lines.append("### %s (+%d −%d)\n" % (n, a, r))
            lines.append("```diff")
            lines.append(_unified(_read_text(os.path.join(parent_dir, n)),
                                  _read_text(os.path.join(vdir, n)), n))
            lines.append("```\n")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main(argv=None):
    """命令行逃生口(M12b): 界面被客制化改崩了, 终端也救得回来.

        python version.py list                 # 版本清单(新→旧)
        python version.py rollback v0002       # 回滚(自动存回滚前快照)
        python version.py delete v0003         # 删版本(快照挪 trash/, 可手工找回)"""
    # 管道/重定向下 stdout 是 GBK 严格码(本命令不 import at, 没有它的 utf-8 待遇)
    # —— 显式改 utf-8: 逃生口在任何终端/重定向下都必须能跑(− 这类字符 GBK 编不出).
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(
        prog="version.py",
        description="agent-term 版本快照/一键回滚(终端逃生口)")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("list", help="列出版本: id/时间/来源/备注/变更量")
    rb = sub.add_parser("rollback", help="回滚到指定版本(自动存回滚前快照)")
    rb.add_argument("vid", help="目标版本 id, 如 v0002")
    dl = sub.add_parser("delete", help="删除一个版本(快照挪到 trash/, 可手工找回)")
    dl.add_argument("vid", help="要删除的版本 id, 如 v0003")
    args = ap.parse_args(argv)
    if args.cmd == "list":
        versions = list_versions()
        if not versions:
            print("还没有任何版本(界面里建立, 或在「客制化」跑过一次)")
            return 0
        for v in versions:
            ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(v["ts"]))
            chg = ("初始快照 %d 文件" % v["nfiles"] if not v["parent"] else
                   "无变化(标记版)" if not v["nchg"] else
                   "改 %d 文件 (+%d −%d)" % (v["nchg"], v["add"], v["del"]))
            print("%s · %s · %s%s · %s"
                  % (v["id"], ts, v["source"] or "?",
                     (" · " + v["note"]) if v["note"] else "", chg))
        print("\n回滚: python version.py rollback vNNNN · 删除: python version.py delete vNNNN")
        return 0
    if args.cmd == "rollback":
        rep = rollback_to(args.vid)
        if rep.get("error"):
            print("回滚失败: %s(用 list 看有哪些版本)" % rep["error"])
            return 1
        names = ", ".join(rep["restored"][:10])
        print("已回滚到 %s: 还原 %d 个文件%s"
              % (args.vid, len(rep["restored"]),
                 ("(%s%s)" % (names, " …" if len(rep["restored"]) > 10 else ""))
                 if names else ""))
        if rep.get("untouched"):
            print("未动(该版之后新增的 %d 个文件): %s%s"
                  % (len(rep["untouched"]), ", ".join(rep["untouched"][:12]),
                     " …" if len(rep["untouched"]) > 12 else ""))
        if rep.get("pre_id"):
            print("回滚前快照已存: %s(滚错了用它再滚回来)" % rep["pre_id"])
        return 0
    if args.cmd == "delete":
        ok, why = delete_version(args.vid)
        print(("✓ " if ok else "删除失败: ") + why)
        return 0 if ok else 1
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

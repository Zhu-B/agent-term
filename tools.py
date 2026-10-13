# -*- coding: utf-8 -*-
"""tools.py — 工具注册表 + 内置工具(M0 范围: bash / read; write/edit/grep/glob/todo
是 M2/M5 的活, 挂进 BUILTIN 列表即可).

铁律(从 wechat-eye/server.py 原样搬, 血泪教训):
  bash 的子进程必须 stdin=DEVNULL —— 子进程若继承我们的 stdin, 会吃掉待读的通道输入.
  (M4 的 MCP client 用 stdin=PIPE 与此不矛盾: 那是我们主动喂的协议通道, 这里防的是意外继承.)

工具错误处理约定:
  一律返回 error ToolRet(ok=False, content=错误说明) 回喂模型 —— 模型看到错误后通常
  自己换姿势重试, 这是 agent 自纠能力的来源; 绝不向上抛异常炸掉整轮.
"""
from __future__ import annotations

import fnmatch
import glob as globmod
import json
import os
import re
import shutil
import subprocess
import time


# ------ Types ------
class ToolRet:
    def __init__(self, ok, content, truncated=False, images=None):
        self.ok = ok
        self.content = content        # 恒为字符串(全仓按 str 消费: len/sha1/splitlines)
        self.truncated = truncated
        self.images = images          # M15: [ref{mime,sha1,bytes,path}] 图像引用(本体在
                                      # run/media); 附不附图由模型能力在回填缝决定


class ToolCtx:
    """工具执行的上下文. session/perms 等字段后续里程碑陆续启用, M0 只用 cwd."""

    def __init__(self, cwd, bus=None, abort=None, session=None, perms=None,
                 ask_user=None, platform=None, memory_overwrite=None,
                 spawn=None, sub=False, sub_provider_fn=None, sub_models=None,
                 sub_allow_other=None, image_gen=None):
        self.cwd = cwd
        self.bus = bus
        self.abort = abort
        self.session = session
        self.perms = perms
        self.ask_user = ask_user   # (question, header, options)->选择; None=无选择界面
        self.platform = platform   # (action, **params)->{"ok","result"/"err"}; None=无界面
        self.memory_overwrite = memory_overwrite   # "ask"/"keep"/"auto" 或 callable; 设置页
        self.spawn = spawn   # M14: loop 注入的绑方法 (prompt,label,model)->ToolRet; None=未启用分身
        self.sub = sub   # M14: 本 ctx 属于分身子代理(深度守卫: 子不能再派)
        self.sub_provider_fn = sub_provider_fn   # M14: label("家/型号")->Provider; None=无解析器
        self.sub_models = sub_models   # M14: 可调用清单(list 或 callable)——给 spawn 报错时
                                       # 回喂候选名, 模型看清单自纠(写错名不用猜)
        self.sub_allow_other = sub_allow_other   # M14: 设置页「分身是否允许用非当前对话模型」
                                       # (bool 或 callable, 实时) —— 关时 spawn 点名 model 直接
                                       # 拒(回喂原因); 开时由模型自己按任务挑
        self.image_gen = image_gen   # M15: loop 注入绑方法 (prompt,image,model)->ToolRet;
                                     # None=本环境没配画图档(工具层报错指路)
        self.todos = []   # M5: todo 工具的会话内任务清单状态


class ToolRegistry:
    """ToolDef = dict(name/description/input_schema/risk/run) —— 对齐 wechat-eye
    的 TOOLS 家法, MCP 工具(M4)转成同构 dict 挂进来即可一视同仁."""

    def __init__(self):
        self.tools = {}

    def register(self, tool):
        self.tools[tool["name"]] = tool

    def get(self, name):
        return self.tools.get(name)

    def view_of(self, exclude=()):
        """M14: 共享 tool dict 的浅视图(注册表本身无状态) —— 子代理视图排掉 spawn,
        否则 schemas()/工具清单会把 spawn 发给子模型(深度守卫只在 dispatch 层, 白烧一轮)."""
        v = ToolRegistry()
        v.tools = {k: t for k, t in self.tools.items() if k not in exclude}
        return v

    def schemas(self):
        """转 OpenAI tools 参数. 调用方注意: 返回空列表时整键不发(见 provider.build_payload)."""
        return [{"type": "function",
                 "function": {"name": t["name"],
                              "description": t["description"],
                              "parameters": t["input_schema"]}}
                for t in self.tools.values()]

    def dispatch(self, name, args_raw, ctx):
        """按名分发. arguments 宽容解析: 坏 JSON → error ToolRet 回喂自纠, 绝不崩."""
        tool = self.tools.get(name)
        if tool is None:
            return ToolRet(False, "unknown tool: %s (可用工具: %s)"
                           % (name, ", ".join(sorted(self.tools))))
        ok, args = parse_args(args_raw)
        if not ok:
            return ToolRet(False, "arguments 不是合法 JSON 对象: %r" % args_raw[:200])
        try:
            return tool["run"](args, ctx)
        except Exception as ex:
            return ToolRet(False, "tool crashed: %s: %s" % (type(ex).__name__, ex))


def parse_args(args_raw):
    """宽容解析工具 arguments → (ok, dict). agent 层问权限也用它拿 args 做展示."""
    if isinstance(args_raw, str):
        s = args_raw.strip()
        try:
            args = json.loads(s) if s else {}
        except Exception:
            return False, {}
    elif isinstance(args_raw, dict):
        args = args_raw
    else:
        args = {}
    if isinstance(args, dict):
        return True, args
    return False, {}


# ------ Helpers ------
def _clip(text, head=30, tail=10, max_chars=16000):
    """超长输出截断: head N 行 + …(还有 X 行) + tail M 行, 再按字符数封顶."""
    lines = text.splitlines()
    out, truncated = text, False
    if len(lines) > head + tail + 2:
        out = "\n".join(lines[:head] + ["…(还有 %d 行)" % (len(lines) - head - tail)]
                        + lines[-tail:])
        truncated = True
    if len(out) > max_chars:
        out = out[:max_chars] + "\n…(超出 %d 字符截断)" % max_chars
        truncated = True
    return out, truncated


def _resolve(ctx, path):
    return os.path.abspath(os.path.join(ctx.cwd, path)) if path else ""


# ------ Tool: bash ------
def _decode_console(b: bytes) -> str:
    """子进程输出解码: utf-8 严格优先(python/现代工具), 失败回退 gb18030(cmd.exe 的
    dir 等在中文 Windows 上输出 GBK, 按 utf-8 解会乱码 —— E2E 实测的坑)."""
    if not b:
        return ""
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode(os.environ.get("AT_FALLBACK_ENCODING", "gb18030"), "replace")


# WSL 启动器所在的目录名: 那个 bash.exe 是 WSL 的入口, 活在另一个文件系统世界,
# 且启动时往 stderr 吐 UTF-16 的 WSL 警告(如 localhost 代理提示), 会污染每次工具
# 输出(同事机器实测: echo 9B 变 145B, 回归网 DIFF 抓获) —— 选 bash 时跳过
WSL_LAUNCHER_DIRS = {"windowsapps", "system32", "syswow64", "wsl"}


def _find_bash():
    """PATH 顺序找真 bash(优先 Git Bash), 跳过 WSL 启动器; 找不到返回 None.

    WSL 启动器两条判据: ①目录名在名单里(WindowsApps/System32/SysWOW64/WSL);
    ②同目录躺着 wsl.exe(Store 版 WSL 装在 Program Files\\WSL, 目录名不一定在
    名单里). 同事机实测漏网后果: bash 工具整个跑进 /mnt 世界, 与 Windows 侧的
    cwd/路径互相不可达, powershell 也不在 WSL PATH —— 宁可退 cmd.exe 也不用它."""
    if os.name != "nt":     # macOS/Linux: PATH 里的 bash 就是真 bash(无 .exe 后缀)
        return shutil.which("bash") or shutil.which("sh")
    for dir_ in os.environ.get("PATH", "").split(os.pathsep):
        if not dir_:
            continue
        cand = os.path.join(dir_, "bash.exe")
        if not os.path.isfile(cand):
            continue
        if os.path.basename(os.path.normpath(dir_)).lower() in WSL_LAUNCHER_DIRS:
            continue
        if os.path.isfile(os.path.join(dir_, "wsl.exe")):
            continue  # bash 与 wsl 同目录 = WSL 入口, 不是真 bash
        return cand
    return None


def _bash_argv(cmd):
    """有 Git Bash 就走它(POSIX 语法+通配符展开, Claude Code 在 Windows 同款做法);
    argv 直传不经 shell, 免 cmd.exe 的引号/通配符两层坑. 只有 WSL 启动器或啥都
    没有时才退回 cmd.exe."""
    bash = _find_bash()
    if bash:
        return [bash, "-c", cmd], False
    return cmd, True  # shell=True → cmd.exe


# C:\ 式 Windows 路径 → bash 模式下要给模型加提示(E2E 实测坑: 反斜杠被当转义符吃掉)
_WIN_BACKSLASH_PATH = re.compile(r"[A-Za-z]:\\")


def run_bash(args, ctx):
    cmd = args.get("command") or args.get("cmd") or ""
    if not isinstance(cmd, str) or not cmd.strip():
        return ToolRet(False, "missing 'command' (string)")
    try:
        timeout = int(args.get("timeout", 120))
    except (TypeError, ValueError):
        timeout = 120
    timeout = max(5, min(timeout, 600))
    if _cites_secret_store(cmd):
        return ToolRet(False, "命令里提到本地 key/配置存储(.agent-term / keys.json / "
                              "providers.json / models.json) —— 硬拒: key 绝不进对话"
                              "(防随请求外泄给中转通道); 要看配置请在界面里操作.")
    argv, use_shell = _bash_argv(cmd)
    try:
        # stdin=DEVNULL 是铁律: 见模块 docstring / wechat-eye 的血泪注释
        r = subprocess.run(argv, shell=use_shell, capture_output=True, timeout=timeout,
                           cwd=ctx.cwd, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return ToolRet(False, "timeout after %ds: %s" % (timeout, cmd[:200]))
    out = _decode_console(r.stdout or b"")
    err = _decode_console(r.stderr or b"")
    # 行尾统一: cmd.exe 输出 CRLF, bash 是 LF —— 归一成 LF, 跨机器输出才一致
    out = out.replace("\r\n", "\n")
    err = err.replace("\r\n", "\n")
    if not use_shell and _WIN_BACKSLASH_PATH.search(cmd):
        # 给模型的纠错信号(E2E 实测: glm 拿 C:\Users 喂 bash -c, 反斜杠被当转义符吃掉)
        out += "\n(hint: 这台机器的 bash 会把反斜杠当转义符吃掉, Windows 路径请用" \
               "正斜杠 C:/Users/... 或 /c/Users/...; dir /s /b 等 cmd 语法也不可用, 用 ls/find)"
    text = out.rstrip("\n")
    if err.strip():
        text += ("\n[stderr]\n" if text else "") + err.rstrip("\n")
    if not text:
        text = "(no output, exit code %d)" % r.returncode
    elif r.returncode != 0:
        text += "\n(exit code %d)" % r.returncode
    clipped, truncated = _clip(text)
    return ToolRet(True, clipped, truncated)


BASH = {
    "name": "bash",
    "description": ("执行一条 shell 命令并返回 stdout+stderr. 走 bash(Git Bash): 用 POSIX 语法 "
                    "(ls/wc/grep/find/cat, 通配符正常展开, dir/type 等 cmd 语法不可用). "
                    "Windows 路径必须用正斜杠: C:/Users/... 或 /c/Users/... (反斜杠会被 bash 转义吃掉). "
                    "用于列目录、跑脚本、查进程、git 等一切命令行活. "
                    "输出超长自动截断(头30行+尾10行), 默认 120 秒超时. "
                    "命令收不到交互输入, 不要发会等待输入的命令."),
    "input_schema": {
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "要执行的命令, POSIX/bash 语法"},
            "timeout": {"type": "integer", "description": "超时秒数, 5-600, 默认 120"},
        },
        "required": ["command"],
    },
    "risk": "exec",
    "run": run_bash,
}


# ------ Tool: read ------
def run_read(args, ctx):
    path = args.get("path") or args.get("file_path") or ""
    full = _resolve(ctx, path)
    if not full:
        return ToolRet(False, "missing 'path'")
    if _is_secret_store(full):
        return ToolRet(False, "不许读本地存储(keys/模型库/配置) —— 防 key 经对话"
                              "外泄给中转通道; 要看配置请在界面里操作.")
    if not os.path.exists(full):
        return ToolRet(False, "no such file: %s (cwd=%s)" % (full, ctx.cwd))
    if os.path.isdir(full):
        names = sorted(os.listdir(full))
        clipped, truncated = _clip("\n".join(names) or "(空目录)")
        return ToolRet(True, clipped, truncated)
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError as ex:
        return ToolRet(False, "read failed: %s" % ex)
    try:
        offset = max(1, int(args.get("offset", 1)))
    except (TypeError, ValueError):
        offset = 1
    try:
        limit = int(args.get("limit", 2000))
    except (TypeError, ValueError):
        limit = 2000
    limit = max(1, min(limit, 2000))
    sel = lines[offset - 1:offset - 1 + limit]
    body = "\n".join("%6d\t%s" % (offset + i, ln) for i, ln in enumerate(sel))
    if not body:
        body = "(空文件或 offset 超出范围, 共 %d 行)" % len(lines)
    truncated = offset > 1 or offset - 1 + limit < len(lines)
    clipped, c2 = _clip(body, head=2000, tail=0, max_chars=64000)
    return ToolRet(True, clipped, truncated or c2)


READ = {
    "name": "read",
    "description": ("读一个文本文件, 返回带行号的内容(cat -n 风格, tab 分隔). 默认从头读 2000 行, "
                    "大文件用 offset(1 起始行号)/limit 控制分段读. 相对路径相对当前工作目录. "
                    "也可以读目录: 给目录路径返回排序后的文件名列表."),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "文件或目录路径"},
            "offset": {"type": "integer", "description": "起始行号(1 起始), 默认 1"},
            "limit": {"type": "integer", "description": "最多读多少行, 默认 2000"},
        },
        "required": ["path"],
    },
    "risk": "read",
    "run": run_read,
}


# ------ Tool: write / edit ------
def _backup(path):
    """写前备份(path.bak, 已有 .bak 就覆盖). 家法: 改文件永远留退路."""
    if os.path.exists(path):
        shutil.copy2(path, path + ".bak")
        return path + ".bak"
    return None


def run_write(args, ctx):
    orig = args.get("path") or args.get("file_path") or ""
    path = _resolve(ctx, orig)
    content = args.get("content")
    if not path:
        return ToolRet(False, "missing 'path'")
    if _is_secret_store(path):
        return ToolRet(False, "不许写本地存储(keys/模型库/配置) —— 防篡改 key 入口; "
                              "要改配置请在界面里操作.")
    if not isinstance(content, str):
        return ToolRet(False, "missing 'content' (string)")
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    bak = _backup(path)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    note = "旧文件已备份 %s.bak" % orig if bak else "新建文件"
    return ToolRet(True, "已写入 %s (%d 字符, %s)" % (orig, len(content), note))


def run_edit(args, ctx):
    orig = args.get("path") or args.get("file_path") or ""
    path = _resolve(ctx, orig)
    old = args.get("old_string")
    new = args.get("new_string", "")
    if not path:
        return ToolRet(False, "missing 'path'")
    if not isinstance(old, str) or not old:
        return ToolRet(False, "missing 'old_string' (非空 string, 要精确唯一匹配的原文)")
    if not isinstance(new, str):
        return ToolRet(False, "'new_string' 必须是 string")
    if old == new:
        return ToolRet(False, "old_string 与 new_string 相同, 无需编辑")
    if _is_secret_store(path):
        return ToolRet(False, "不许改本地存储(keys/模型库/配置) —— 防篡改 key 入口; "
                              "要改配置请在界面里操作.")
    if not os.path.isfile(path):
        return ToolRet(False, "no such file: %s" % orig)
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except UnicodeDecodeError:
        return ToolRet(False, "%s 不是 utf-8 文本, 拒绝盲改" % orig)
    except OSError as ex:
        return ToolRet(False, "read failed: %s" % ex)
    count = text.count(old)
    if count == 0:
        return ToolRet(False, "old_string 在 %s 中找不到(要求精确匹配含空白). 先 read 看原文再改." % orig)
    if count > 1:
        return ToolRet(False, "old_string 命中 %d 处, 必须唯一; 加长上下文再试" % count)
    _backup(path)
    new_text = text.replace(old, new, 1)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(new_text)
    line_no = new_text[:new_text.index(new)].count("\n") + 1 if new else text[:text.index(old)].count("\n") + 1
    return ToolRet(True, "已替换 %s 第 %d 行附近 (%d 字符 → %d 字符, 旧文件已备份 .bak)"
                   % (orig, line_no, len(old), len(new)))


WRITE = {
    "name": "write",
    "description": ("把整份内容写入文件(utf-8, 覆盖式). 覆盖已有文件前自动备份为 <path>.bak. "
                    "适合新建文件或整文件重写; 局部修改请用 edit(精确替换, 更省 token). "
                    "相对路径相对当前工作目录."),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "目标文件路径"},
            "content": {"type": "string", "description": "完整文件内容"},
        },
        "required": ["path", "content"],
    },
    "risk": "write",
    "run": run_write,
}

EDIT = {
    "name": "edit",
    "description": ("在文件里做一处精确文本替换: old_string 必须与原文完全一致(含缩进/空白)且全文件唯一, "
                    "命中 0 处或多处都会报错并说明. 改前自动备份 .bak. "
                    "改代码片段/配置行用它, 别整文件重写."),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "目标文件路径"},
            "old_string": {"type": "string", "description": "要被替换的原文(精确匹配, 须唯一)"},
            "new_string": {"type": "string", "description": "替换成的文本(空串=删除)"},
        },
        "required": ["path", "old_string", "new_string"],
    },
    "risk": "write",
    "run": run_edit,
}


# ------ Tool: grep / glob ------
SKIP_DIRS = {"run", "__pycache__", ".git", "node_modules", ".venv", "dist"}
SKIP_SUFFIX = (".exe", ".dll", ".png", ".jpg", ".zip", ".pyc", ".pdf", ".xlsx")


_BASE = os.path.dirname(os.path.abspath(__file__))


def _is_secret_store(path):
    """"存 api 的地方"判定 —— 读工具家族硬拒(不弹框): key 绝不进任何档的家法扩围.
    2026-10-13 双实锤: ①客制化 agent 用 read 把 keys.json 明文读进会话档;
    ②用户拍板"严防中转站的模型盗用"—— 内容一旦进了对话, 就会随请求发到中转站
    第三方通道的日志里. 覆盖: 任意 .agent-term 目录树(keys/models/settings/记忆/
    版本库) + providers.json 两处(仓库级与用户主目录级; 可能被手填内联 key)."""
    p = os.path.abspath(path or "").replace("\\", "/").lower()
    if "/.agent-term/" in p or p.endswith("/.agent-term"):
        return True
    for pj in (os.path.join(os.path.expanduser("~"), "providers.json"),
               os.path.join(_BASE, "providers.json")):
        if p == pj.replace("\\", "/").lower():
            return True
    return False


def _cites_secret_store(cmd):
    """bash 命令文本扫描: 提到存储点就不许跑(严防绕道读 key; 宁可误伤也别漏)."""
    c = (cmd or "").lower()
    return any(s in c for s in (".agent-term", "keys.json", "providers.json",
                                "models.json"))


def _iter_files(root, glob_filter=None):
    """遍历 root 下文本文件(跳过 SKIP_DIRS/二进制后缀/大文件), 或 root 本身是文件时就它一个."""
    if os.path.isfile(root):
        if _is_secret_store(root):
            return                       # 存储点不参与 grep 内容遍历(见 _is_secret_store)
        yield root
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in sorted(filenames):
            if fn.endswith(SKIP_SUFFIX):
                continue
            if glob_filter and not fnmatch.fnmatch(fn, glob_filter):
                continue
            full = os.path.join(dirpath, fn)
            if _is_secret_store(full):
                continue
            try:
                if os.path.getsize(full) > 4 * 1024 * 1024:
                    continue
            except OSError:
                continue
            yield full


def run_grep(args, ctx):
    pattern = args.get("pattern") or ""
    if not pattern:
        return ToolRet(False, "missing 'pattern' (正则)")
    root = _resolve(ctx, args.get("path") or ".")
    glob_filter = args.get("glob") or None
    ignore_case = bool(args.get("ignore_case", False))
    try:
        max_results = min(int(args.get("max_results", 200)), 1000)
    except (TypeError, ValueError):
        max_results = 200
    try:
        rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as ex:
        return ToolRet(False, "正则错误: %s" % ex)
    if not os.path.exists(root):
        return ToolRet(False, "no such path: %s" % root)
    if _is_secret_store(root):
        return ToolRet(False, "不许搜本地存储(keys/模型库/配置) —— 防 key 经对话"
                              "外泄给中转通道; 要看配置请在界面里操作.")
    base = os.path.dirname(root) if os.path.isfile(root) else root
    hits, truncated = [], False
    for full in _iter_files(root, glob_filter):
        rel = os.path.relpath(full, base)
        try:
            with open(full, "rb") as f:
                if b"\x00" in f.read(1024):
                    continue  # 二进制
            with open(full, "r", encoding="utf-8", errors="replace") as f:
                for i, line in enumerate(f, 1):
                    if rx.search(line):
                        hits.append("%s:%d:%s" % (rel, i, line.strip()[:200]))
                        if len(hits) >= max_results:
                            truncated = True
                            break
        except OSError:
            continue
        if truncated:
            break
    if not hits:
        return ToolRet(True, "(无匹配: pattern=%s root=%s)" % (pattern, root))
    return ToolRet(True, "\n".join(hits), truncated)


def run_glob(args, ctx):
    pattern = args.get("pattern") or ""
    if not pattern:
        return ToolRet(False, "missing 'pattern' (如 '*.py' 或 '**/*.md')")
    root = _resolve(ctx, args.get("path") or ".")
    if not os.path.isdir(root):
        return ToolRet(False, "no such dir: %s" % root)
    rels = []
    for m in globmod.glob(os.path.join(root, pattern), recursive=True):
        rel = os.path.relpath(m, root)
        parts = rel.split(os.sep)
        if any(p in SKIP_DIRS for p in parts[:-1]):   # 跳过 run/.git 等, 与 grep 同规矩
            continue
        rels.append(rel)
    rels.sort()
    if not rels:
        return ToolRet(True, "(无匹配: %s)" % pattern)
    clipped, truncated = _clip("\n".join(rels), head=500, tail=0, max_chars=32000)
    return ToolRet(True, clipped, truncated or len(rels) > 500)


GREP = {
    "name": "grep",
    "description": ("在目录(或单文件)里按正则搜文本, 返回 文件:行号:内容. 默认搜当前工作目录, "
                    "可用 glob 参数过滤文件名(如 '*.py'), ignore_case 忽略大小写. "
                    "自动跳过 run/__pycache__/.git/二进制/大文件. 最多返回 200 条(可调)."),
    "input_schema": {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "正则表达式"},
            "path": {"type": "string", "description": "搜索根路径, 默认当前目录"},
            "glob": {"type": "string", "description": "文件名过滤, 如 '*.py'"},
            "ignore_case": {"type": "boolean", "description": "忽略大小写, 默认 false"},
            "max_results": {"type": "integer", "description": "最大条数, 默认 200, 上限 1000"},
        },
        "required": ["pattern"],
    },
    "risk": "read",
    "run": run_grep,
}

GLOB = {
    "name": "glob",
    "description": "按通配符列文件路径, 如 '*.py'(当前层) 或 '**/*.md'(递归). 返回排序后的相对路径列表.",
    "input_schema": {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "通配符, 支持 ** 递归"},
            "path": {"type": "string", "description": "根目录, 默认当前目录"},
        },
        "required": ["pattern"],
    },
    "risk": "read",
    "run": run_glob,
}


# ------ Tool: todo ------
TODO_STATUS = ("pending", "in_progress", "done")
TODO_MARK = {"pending": "[ ]", "in_progress": "[~]", "done": "[x]"}


def render_todos(items):
    """任务清单的可读形态(工具回喂与 TUI 渲染共用同一份, 口径永不漂移)."""
    return "\n".join("%d. %s %s" % (i + 1, TODO_MARK.get(x["status"], "[?]"), x["content"])
                     for i, x in enumerate(items))


def run_todo(args, ctx):
    """全量写式任务清单(对齐 Claude Code 的 TodoWrite): 每次提交完整列表, 不做增量."""
    items = args.get("items")
    if not isinstance(items, list) or not items:
        return ToolRet(False, "missing 'items' (非空数组, 每项 {content, status})")
    if len(items) > 50:
        return ToolRet(False, "items 最多 50 条, 拆分任务或合并条目")
    clean = []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            return ToolRet(False, "items[%d] 不是对象" % i)
        content = it.get("content")
        if not isinstance(content, str) or not content.strip():
            return ToolRet(False, "items[%d].content 缺失或为空" % i)
        status = it.get("status", "pending")
        if status not in TODO_STATUS:
            return ToolRet(False, "items[%d].status=%r 非法, 只许 %s"
                           % (i, status, "/".join(TODO_STATUS)))
        clean.append({"content": content.strip()[:200], "status": status})
    ctx.todos = clean
    if ctx.bus is not None:
        ctx.bus.emit("todo_update", items=clean)   # TUI/实验采集器可订阅
    if ctx.session is not None:
        try:
            ctx.session.append("todo", clean)      # M7 断电续传: 全量写式落 transcript
        except Exception:
            pass
    return ToolRet(True, "任务清单已更新(%d 条):\n%s" % (len(clean), render_todos(clean)))


TODO = {
    "name": "todo",
    "description": ("维护本次会话的任务清单: 每次提交完整列表(全量覆盖, 非增量). "
                    "多步任务开工前先列清单, 每完成一步把对应条目 status 改 done 并回传全表, "
                    "让用户随时可见进度. 状态只许 pending/in_progress/done."),
    "input_schema": {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "description": "完整任务列表, 每项 {content: 任务描述, status: pending|in_progress|done}",
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string"},
                        "status": {"type": "string", "enum": ["pending", "in_progress", "done"]},
                    },
                    "required": ["content"],
                },
            },
        },
        "required": ["items"],
    },
    "risk": "read",   # 纯会话内状态, 不碰文件系统, 无需确认
    "run": run_todo,
}


# ------ Tool: memory(M9 记忆卡) ------
def run_memory(args, ctx):
    """跨会话共享记忆卡: list=列卡名+摘要, read=读一张(发 memory_read 事件,
    UI 据此把该卡标成已读; trace 记账 = 记忆消费行为可回放). 只读, 免权限门."""
    import memory as memory_mod
    action = args.get("action", "list")
    if action == "list":
        cards = memory_mod.list_cards()          # 两区合并, 每张带 zone 标
        if not cards:
            return ToolRet(True, "记忆库是空的(没有记忆卡).")
        lines = ["共 %d 张记忆卡(新→旧):" % len(cards)]
        for c in cards:
            mark = "〔遗忘区·周末清理〕" if c.get("zone") == "forget" else ""
            lines.append("- %s%s (%s · %dB): %s"
                         % (c["title"], mark, memory_mod.fmt_mtime(c["mtime"]),
                            c["size"], c["head"][:50]))
        return ToolRet(True, "\n".join(lines))
    if action == "read":
        title = (args.get("title") or "").strip()
        if not memory_mod.card_exists(title):
            return ToolRet(False, "没有这张记忆卡: %r (先 action=list 看清单; "
                                  "卡在 ~/.agent-term/memory/, 由用户在聊天窗左侧新建)"
                           % title)
        if ctx.ask_user is not None:
            # M13.6 用户拍板: agent 读卡进上下文也要过用户那关(注入只会随对话压缩,
            # 无法单独移除); 与手动点卡的"注入不可撤销"提示同一口径. 拒绝=不读不标已读.
            ans = _ask_via_ui(
                ctx, "agent 想把「%s」读进本对话 —— 卡内容会进入上下文"
                     "(之后只能随对话一起压缩, 无法单独移除). 读吗?" % title,
                "读取记忆卡",
                [{"label": "读取注入", "description": "读完本会话就能用这张卡"},
                 {"label": "不读", "description": "拒绝注入, 本会话看不到这张卡"}])
            if ans is not None:
                if ans["custom"]:
                    return ToolRet(True, "用户没点选, 而是说: %s —— 按用户的意思办, 别硬读."
                                   % ans["custom"])
                if ans["skipped"] or ans["label"] != "读取注入":
                    return ToolRet(True, "用户没让读这张卡 —— 别反复请求; "
                                         "需要的话照用户的其它指示来.")
        text = memory_mod.read_card(title)
        if not text:
            return ToolRet(False, "没有这张记忆卡: %r" % title)
        if ctx.bus is not None:
            ctx.bus.emit("memory_read", title=title)   # 用户点头后: 左栏标已读
        return ToolRet(True, "【记忆卡·%s】\n%s" % (title, text))
    return ToolRet(False, "action 只许 list/read, 收到 %r" % action)


MEMORY = {
    "name": "memory",
    "description": ("跨会话共享记忆卡: 存放持久事实/用户偏好/项目背景, 所有会话共用. "
                    "涉及历史背景、既有约定或拿不准的偏好时, 先 action=list 看有哪些卡, "
                    "再 action=read 读相关的卡; 记忆卡优先于你的猜测. 卡分留档区/遗忘区, "
                    "两区都可读 —— 遗忘区的卡每逢周末自动清理, 长期事实以留档区为准. "
                    "注意: read 会弹确认卡(读进上下文=不可单独移除), 用户可能拒绝 —— "
                    "被拒别反复请求. 写入/更新用 memory_write 工具."),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "read"],
                       "description": "list=列全部卡片(卡名+时间+摘要); read=读指定一张"},
            "title": {"type": "string", "description": "卡名(action=read 时必填, 见 list 结果)"},
        },
        "required": ["action"],
    },
    "risk": "read",
    "run": run_memory,
}


# ------ Tool: memory_write(M9: agent 自己存卡) ------
def _unique_update_title(title: str) -> str:
    """「X（更新）」/「X（更新2）」… 找第一个没被占的另存名(不覆盖模式用)."""
    import memory as memory_mod
    cand, n = "%s（更新）" % title, 2
    while memory_mod.card_exists(cand):
        cand = "%s（更新%d）" % (title, n)
        n += 1
    return cand


# 覆盖确认选项(2026-10-13 用户拍板"能问就问"): 同名覆盖必须过用户那关
_COVER_OPTIONS = (
    {"label": "覆盖更新", "description": "旧版自动留底(.bak), 忆库可找回"},
    {"label": "另存新卡", "description": "原卡不动, 新内容存成「同名（更新）」"},
    {"label": "取消", "description": "什么都不写"},
)


def run_memory_write(args, ctx):
    """把值得跨会话保留的信息存成记忆卡(新建; 同名覆盖先问用户). 发 memory_write
    事件 → 各窗卡列热刷. 写类: 过权限门, 用户可'本会话总允许'.
    覆盖双轨(用户拍板): 有选择界面 → 弹卡问[覆盖更新/另存新卡/取消]; 无界面
    (终端/批跑) → 照写但在结果里显著注明"无询问通道, 已直接覆盖"."""
    import memory as memory_mod
    title = (args.get("title") or "").strip()
    content = (args.get("content") or "").strip()
    if not title:
        return ToolRet(False, "missing 'title' (卡名, 短而准)")
    if not content:
        return ToolRet(False, "missing 'content' (卡内容)")
    raw = args.get("merge_from")
    merge = ([str(x).strip() for x in raw if str(x or "").strip()][:5]
             if isinstance(raw, list) else [])
    existed = memory_mod.card_exists(title)
    v0 = memory_mod.card_version(title) if existed else ""   # 乐观并发基线(内容 sha1)
    cover_note = ""
    mo = ctx.memory_overwrite            # 设置页「同名覆盖策略」(live 可 callable)
    if callable(mo):
        try:
            mo = mo() or "ask"
        except Exception:
            mo = "ask"
    mo = mo or "ask"
    if existed:
        if mo == "auto":                 # 设置: 直接覆盖(用户明确选的, 不打扰)
            cover_note = "已按设置直接覆盖; "
        elif mo == "keep":               # 设置: 不覆盖 —— 同名一律另存
            title, existed, v0 = _unique_update_title(title), False, ""
            cover_note = "原卡未动, 同名不覆盖已另存为「%s」(设置); " % title
        else:                            # ask(默认): 能问就问
            asked = _ask_via_ui(ctx, "新内容和现有卡「%s」同名 —— 要覆盖旧卡吗?" % title,
                                "覆盖记忆卡", list(_COVER_OPTIONS)) \
                if ctx.ask_user is not None else None
            if asked is None:
                cover_note = "⚠ 当前无询问通道(终端/批跑), 已直接覆盖; "
            else:
                if asked["skipped"]:
                    return ToolRet(True, "用户跳过了覆盖确认 —— 未写入任何卡"
                                         "(要记的话换个卡名或先说清).")
                if asked["custom"]:
                    return ToolRet(True, "用户没选预设, 而是说: %s —— 未写入任何卡; "
                                         "请按用户的意思处理后重试." % asked["custom"])
                if asked["label"] == "取消":
                    return ToolRet(True, "用户取消了这次覆盖 —— 未写入任何卡.")
                if asked["label"] == "另存新卡":
                    title, existed, v0 = _unique_update_title(title), False, ""
                    cover_note = "原卡未动, 另存为「%s」(用户选择); " % title
                # 其余(覆盖更新): 正常往下走
    t, why = memory_mod.write_card_guarded(title, content, expect_version=v0)
    if why == "badname":
        return ToolRet(False, "卡名清洗后为空(去掉 \\ / : * ? \" < > | 与换行再试)")
    if why == "raced":
        return ToolRet(False, "这张卡在确认/生成期间被别处改过(另一个窗口或轮末自动记忆"
                              "刚动过它) —— 为避免覆盖它的新内容, 本次未写。请先 memory read "
                              "看最新版再决定, 或换个卡名另存。")
    merged, missing = [], []
    for src in merge:
        if src == t:
            continue                       # 源=目标: 本身就是覆写, 无合并可言
        z = memory_mod.find_zone(src)
        if not z:
            missing.append(src)
            continue
        if memory_mod.delete_card(src, zone=z, keep_bak=True):
            merged.append(src)
        else:
            missing.append(src)
        # 源卡在遗忘区也一并合并(卡名两区搜, 留底同规矩)
    extra = {"merged_from": merged} if merged else {}
    if ctx.bus is not None:
        ctx.bus.emit("memory_write", title=t, overwritten=existed, src="agent", **extra)
    note = ("同名覆写, 旧版已留 .bak" if existed else "新建")
    out = "记忆卡已保存(%s): %s\n%s所有会话可用 memory 工具读取, " \
          "用户在各聊天窗左侧可见这张卡。" % (note, t, cover_note)
    if merged:
        out += "\n已合并 %d 张(源卡已留 .bak, 反悔可恢复): %s" % (len(merged), "、".join(merged))
    if missing:
        out += "\n(这些卡名没找到, 未动: %s)" % "、".join(missing)
    return ToolRet(True, out)


MEMORY_WRITE = {
    "name": "memory_write",
    "description": ("把值得跨会话保留的信息存成记忆卡(所有会话/用户可见): 用户偏好与"
                    "长期指示 / 项目背景与关键决定 / 工具核实过的稳定事实. "
                    "卡名短而准; 只存对未来会话真正有用的"
                    "事实, 不存临时上下文和一次性的任务细节. "
                    "防重复规矩: 写卡前先 memory list; 若与且仅与一张现有卡同主题 → 直接"
                    "用那张卡的原标题写(同名覆盖会自动弹卡让用户确认, 你不用自己再问覆盖); "
                    "若与多张卡重叠、或本轮要写多张彼此重叠的卡 → 先用 ask_user 问用户"
                    "(只更新最初那张 / 合并为一新卡 / 都保留), 选合并时把源卡名列进 "
                    "merge_from(源卡自动留 .bak 可恢复)."),
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "卡名(唯一; 同名覆写)"},
            "content": {"type": "string", "description": "卡内容: 给未来会话读的事实, 直接可读的文本"},
            "merge_from": {"type": "array", "items": {"type": "string"},
                           "description": "可选(合并用): 要把内容并进来的源卡名列表(≤5). "
                                          "写卡成功后这些卡被删除但留 .bak 可恢复."},
        },
        "required": ["title", "content"],
    },
    "risk": "write",
    "run": run_memory_write,
}


# ------ Tool: ask_user(选项提问; M-k2) ------
def _ask_via_ui(ctx, question, header, options):
    """走 UI 通道问选择题的统一封装(事件+计时): 返回规范答案 {"label","custom","skipped"};
    ctx.ask_user 为 None(REPL/批跑/无头) 返回 None. ask_user 工具与 memory_write
    的覆盖确认共用这一份 —— 口径不漂移."""
    if ctx.ask_user is None:
        return None
    if ctx.bus is not None:
        ctx.bus.emit("ask_user", question=question, header=header, options=options)
    t0 = time.time()
    ans = ctx.ask_user(question, header, options)
    seconds = round(time.time() - t0, 2)
    if isinstance(ans, dict):              # {"label","custom","skipped"} 规范形
        label = str(ans.get("label") or "").strip()
        custom = str(ans.get("custom") or "").strip()
        skipped = bool(ans.get("skipped")) or (not label and not custom)
    else:                                  # 宽容: 纯字符串当 label
        label = str(ans or "").strip()
        custom, skipped = "", not label
    if ctx.bus is not None:
        ctx.bus.emit("ask_user_answered", label=label, custom=custom,
                     skipped=skipped, seconds=seconds)
    return {"label": label, "custom": custom, "skipped": skipped}


def run_ask_user(args, ctx):
    """给用户出选择题: 2~4 个选项(label/description/preview), 聊天窗渲染成卡片,
    点选结果作为本工具返回值回喂模型. 无选择界面(REPL/批跑/无头) → error ToolRet
    让模型改用文字提问 —— 绝不阻塞(实验/无人值守永不被人挂住).
    发 ask_user / ask_user_answered 事件(决策延迟秒数进 trace=研究口)."""
    question = (args.get("question") or "").strip()
    options = args.get("options")
    if not question:
        return ToolRet(False, "ask_user: 缺 question(要问用户什么?)")
    if not isinstance(options, list) or not (2 <= len(options) <= 4):
        return ToolRet(False, "ask_user: options 要给 2~4 个(收到 %s 个)"
                       % (len(options) if isinstance(options, list) else "非数组"))
    clean = []
    for i, o in enumerate(options):
        if not isinstance(o, dict) or not str(o.get("label") or "").strip():
            return ToolRet(False, "ask_user: 第 %d 个选项缺 label" % (i + 1))
        clean.append({"label": str(o.get("label")).strip()[:40],
                      "description": str(o.get("description") or "").strip()[:200],
                      "preview": str(o.get("preview") or "")[:2000]})
    if ctx.ask_user is None:
        return ToolRet(False, "当前环境没有图形选择界面(REPL/批跑/无头) —— "
                              "请直接用文字向用户提问并给出选项, 不要反复调本工具.")
    header = str(args.get("header") or "").strip()[:20]
    ans = _ask_via_ui(ctx, question, header, clean)
    if ans["skipped"]:
        return ToolRet(True, "用户跳过了这个问题(没有选择) —— 请自行拿主意, 别反复追问.")
    if ans["custom"]:
        return ToolRet(True, "用户选择:(自填) %s" % ans["custom"])
    return ToolRet(True, "用户选择: %s" % ans["label"])


ASK_USER = {
    "name": "ask_user",
    "description": ("给用户出选择题(方案分叉/取舍/规格不明确时用): 给 2~4 个选项, "
                    "每项 label 短句 + 可选 description 说明 + 可选 preview(等宽文本, "
                    "如布局草图). 用户在界面上点选, 结果作为本工具返回值给你; 界面自带"
                    "「其它(自己输入)」和跳过. 用户可能跳过 —— 那就自己拿主意继续."),
    "input_schema": {
        "type": "object",
        "properties": {
            "question": {"type": "string", "description": "要问用户的问题(完整一句)"},
            "header": {"type": "string", "description": "不超过 12 字的短标签(可空)"},
            "options": {
                "type": "array",
                "description": "2~4 个选项",
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string", "description": "选项短名(≤5 词)"},
                        "description": {"type": "string", "description": "这个选项意味什么"},
                        "preview": {"type": "string",
                                    "description": "可选: 等宽文本预览(布局草图/代码片段)"},
                    },
                    "required": ["label"],
                },
            },
        },
        "required": ["question", "options"],
    },
    "risk": "read",   # 纯交互不碰文件; 等待由 UI 侧可中断(中断按钮解锁等待)
    "run": run_ask_user,
}


# ------ Tool: platform(直控 agent-term 自身界面; M13.2) ------
_PLATFORM_PAGES = ("chat", "models", "memlib", "factory", "voice", "custom",
                   "rollback", "settings")


def run_platform(args, ctx):
    """操作 agent-term 自身界面: goto=主窗跳模块页; gen_pipeline=一句话生成流水线
    并自动放进组装厂画布(生成后自动跳过去). 仅在有图形界面的会话(聊天窗)可用;
    REPL/批跑/客制化 agent 无桥 → error 引导文字指路, 绝不阻塞."""
    if ctx.platform is None:
        return ToolRet(False, "当前环境没有图形界面可操作(REPL/批跑/无头) —— 请改用"
                              "文字向用户指路(如: 组装厂页面底部有「智能组装」抽屉).")
    action = (args.get("action") or "").strip()
    if action == "goto":
        page = (args.get("page") or "").strip()
        if page not in _PLATFORM_PAGES:
            return ToolRet(False, "goto: page 必须是 %s 之一(收到 %r)"
                           % ("/".join(_PLATFORM_PAGES), page))
        params = {"page": page}
    elif action == "gen_pipeline":
        prompt = (args.get("prompt") or "").strip()
        if not prompt:
            return ToolRet(False, "gen_pipeline: 缺 prompt(要生成什么样的流水线)")
        params = {"prompt": prompt[:2000], "model": (args.get("model") or "").strip()}
    else:
        return ToolRet(False, "platform: action 只支持 goto / gen_pipeline(收到 %r)" % action)
    t0 = time.time()
    try:
        res = ctx.platform(action, **params)
    except Exception as ex:                # 桥抛异常不炸整轮(工具错误回喂铁律)
        res = {"ok": False, "err": "界面操作异常: %s: %s" % (type(ex).__name__, ex)}
    seconds = round(time.time() - t0, 2)
    ok = bool(isinstance(res, dict) and res.get("ok"))
    text = ""
    if isinstance(res, dict):
        text = str(res.get("result") or res.get("err") or "").strip()
    elif res is not None:
        text = str(res).strip()
    if ctx.bus is not None:
        ctx.bus.emit("platform_action", action=action, params=params, ok=ok,
                     seconds=seconds)   # trace 研究口(含操作耗时)
    return ToolRet(ok, text or ("完成" if ok else "操作失败(界面侧没给原因)"))


PLATFORM = {
    "name": "platform",
    "description": ("直接操作 agent-term 自身界面(用户要你打开某个页面/要拼流水线时用它, "
                    "别只口头指路): goto=把主窗口跳到指定模块页; gen_pipeline=按一句话"
                    "生成 agent 流水线并自动放进组装厂画布(会自动跳过去, 用户可继续手工调). "
                    "只在有图形界面的会话里可用; 若返回'没有图形界面', 再改用文字指路."),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["goto", "gen_pipeline"]},
            "page": {"type": "string", "enum": list(_PLATFORM_PAGES),
                     "description": "goto 必填: chat=会话 / models=模型 / memlib=忆库 / "
                                    "factory=组装厂 / voice=语音转文字 / custom=客制化 / "
                                    "rollback=回滚 / settings=设置"},
            "prompt": {"type": "string",
                       "description": "gen_pipeline 必填: 想要什么样的流水线(一句话描述)"},
            "model": {"type": "string",
                      "description": "gen_pipeline 可选: 用哪个可调用 agent 生成"
                                     "(如 glm/glm-5.2); 默认跟当前选家"},
        },
        "required": ["action"],
    },
    "risk": "read",   # 纯界面操作; 生成与点击抽屉「生成产线」等价(用户既定管线)
    "run": run_platform,
}


# ------ Tool: spawn(分身/子代理; M14) ------
SUB_LABEL_CAP = 16   # 分身标签字符上限(前端 ⤷ 行显示用)


def run_spawn(args, ctx):
    """派一个分身子代理去干活. 本层只做入参清洗; 深度守卫/模型解析/子循环编排全在
    loop 侧(ctx.spawn 绑方法) —— 工具层不知道 AgentLoop 的存在."""
    if ctx.spawn is None:
        return ToolRet(False, "本环境未启用分身(没有可派的子代理) —— 自己把活干完.")
    prompt = (args.get("prompt") or "").strip()
    if not prompt:
        return ToolRet(False, "spawn: 缺 prompt(要给分身派什么活?)")
    label = re.sub(r"\s+", " ", str(args.get("label") or "")).strip()[:SUB_LABEL_CAP]
    model = str(args.get("model") or "").strip()
    return ctx.spawn(prompt, label, model)


SPAWN = {
    "name": "spawn",
    "description": (
        "派一个分身子代理去干活(多路探查/互相独立的子任务/多方交叉验证): 一条消息里发"
        "多个 spawn = 并行执行(最多 4 个), 每个分身的结论作为本工具的返回值回到你手里, "
        "由你汇总. 派活时把任务写清楚并说清要它带回什么结论(证据/路径/数字) —— 它看不到"
        "你和用户的对话, 也不会中途问你. 简单任务别用(自己直接做更快)."),
    "input_schema": {
        "type": "object",
        "properties": {
            "prompt": {"type": "string",
                       "description": "派给分身的完整任务(自包含: 它看不到我们的对话)"},
            "label": {"type": "string",
                      "description": "可选: 短标签(≤16字), 用户界面里显示这是哪个分身"},
            "model": {"type": "string",
                      "description": "可选: 给分身挑个别的可调用 agent(家/型号, 如 "
                                     "glm/glm-5.2; 粗活可以派更划算的档); 默认=当前模型; "
                                     "需用户先在设置里允许「分身用非当前模型」; 仅前端聊天窗支持"},
        },
        "required": ["prompt"],
    },
    "risk": "read",   # 起代理本身不碰文件; 分身内层各工具照吃同一个权限门(三键确认不变)
    "run": run_spawn,
}


# ------ Tool: image_gen(画图: 文生图/图生图; M15) ------
def run_image_gen_tool(args, ctx):
    """壳: 校验入参 → loop 侧解析画图档并调用(vision.run_image_gen + 事件)."""
    if ctx.image_gen is None:
        return ToolRet(False, "本环境没配画图模型 —— 去「模型」页新增/编辑一个条目并勾选"
                              "「能画图」(官方家如智谱 cogview, 或中转站填 base_url/key),"
                              "再来调用.")
    prompt = (args.get("prompt") or "").strip()
    if not prompt:
        return ToolRet(False, "image_gen: 缺 prompt(要画什么?)")
    image = (args.get("image") or "").strip()
    if image and not os.path.isfile(image):
        return ToolRet(False, "image_gen: 找不到输入图 %r(图生图传本地图片路径)" % image)
    model = (args.get("model") or "").strip()
    return ctx.image_gen(prompt, image, model)


IMAGE_GEN = {
    "name": "image_gen",
    "description": (
        "生成图片(文生图/图生图): 给一句具体描述画一张图; 传 image(本地图片路径)则按描述"
        "改这张图(图生图, 需所配画图档型号支持图像编辑, 不支持会报错). 生成的图存到本地"
        "并显示在聊天流里, 后续回合视觉档模型也能再次看到它. 需用户在「模型」页给某个"
        "条目勾过「能画图」才可用 —— 报错说没配就转告用户去勾."),
    "input_schema": {
        "type": "object",
        "properties": {
            "prompt": {"type": "string",
                       "description": "要画什么/怎么改(主体/风格/画面尽量具体)"},
            "image": {"type": "string",
                      "description": "可选: 本地图片路径 —— 传了就是图生图/图像编辑"},
            "model": {"type": "string",
                      "description": "可选: 点名哪个画图档(家/型号); 默认用第一个勾了「能画图」的"},
        },
        "required": ["prompt"],
    },
    "risk": "read",   # 生成花钱但不碰文件/系统, 同 spawn 先例
    "run": run_image_gen_tool,
}


# ------ Register ------
BUILTIN = [BASH, READ, WRITE, EDIT, GREP, GLOB, TODO, MEMORY, MEMORY_WRITE, ASK_USER,
           PLATFORM, SPAWN, IMAGE_GEN]


def build_registry(tools=None, exclude=()):
    reg = ToolRegistry()
    for t in (tools if tools is not None else BUILTIN):
        if t["name"] not in exclude:
            reg.register(t)
    return reg

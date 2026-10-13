# -*- coding: utf-8 -*-
"""prompts.py — M5 系统提示词装配: 身份准则 + 环境块 + 工具清单 + AGENT.md 注入.

对应 Claude Code 的 system prompt + CLAUDE.md 子系统(学习复刻参照系).

AGENT.md 约定(三级, 对齐 CLAUDE.md 的加载语义):
  - 用户级: ~/.agent-term/AGENT.md        全局个人偏好, 最先读
  - 项目级: cwd 向上走到盘根, 沿途每个 AGENT.md 都收, 越近 cwd 的越靠后(越具体越后读)
  内容并入系统提示词; 项目级写在"通用规则"之后 = 优先级更高。

设计约束:
  - build_sysprompt 是纯参数函数(不摸环境/时钟), 回归网可直接断言;
    at.py 负责喂真实的 cwd/registry/provider/agent_md。
  - 工具清单从 registry 自动生成 —— MCP 挂载的外挂工具自动出现在提示词里,
    不需要手工维护清单(手工清单和真实注册表漂移是经典坑)。
"""
from __future__ import annotations

import os
import time

AGENT_MD_NAME = "agent.md"            # 比较用小写(Windows 文件系统大小写不敏感)
USER_AGENT_MD = os.path.join(os.path.expanduser("~"), ".agent-term", "AGENT.md")
PER_FILE_CAP = 16000                 # 单个 AGENT.md 字符上限(防误喂超大文件)
TOTAL_CAP = 32000                    # 全部 AGENT.md 合计上限

# 通用行为准则: 承袭 M2 极简版里经真 key E2E 验证过的规则(工具核实/报错换姿势/
# 权限拒绝不重试/OCR噪声提炼/信息不足明说), 补 todo 约定与路径写法。
BASE_RULES = """\
你是 agent-term — 运行在 Windows 终端里的 agent, 帮用户完成真实任务.

行为准则:
- 事实用工具核实, 不凭记忆猜; 工具报错就按报错说明换姿势重试.
- 同一工具连续 2 次失败就停: 不再机械重试, 先读报错分析原因换思路, 或带着已有信息向用户说明卡点.
- 权限被拒就不要原样重试, 换只读途径或向用户说明.
- 工具输出(尤其 OCR)可能带噪声, 提炼成句的关键信息, 乱码行直接忽略.
- 记忆卡是跨会话的持久记忆: 涉及历史背景/既有约定/用户偏好先用 memory 工具 list 再 read(read 会弹确认卡让用户点头, 被拒别反复请求), 不要凭空猜旧账; 用户给出长期有效的偏好/项目背景/关键决定时, 主动用 memory_write 存卡(只在真正值得跨会话保留时存, 不存临时任务细节). 存卡先查重: 与且仅与一张现有卡同主题 → 直接用那张卡的原标题写(同名覆盖会自动弹卡让用户确认, 你不用自己再问); 与多张卡重叠或本轮要写多张彼此重叠的卡 → 先用 ask_user 问用户(只更新最初那张 / 合并为一新卡 / 都保留), 合并时给 memory_write 传 merge_from 列出源卡(源卡自动留底可恢复).
- 用户要你打开某个模块页/要看忆库/要拼流水线时: 直接用 platform 工具做(goto 跳页; gen_pipeline 一句话生成流水线并自动放进组装厂画布), 别只口头指路. 若工具报"没有图形界面"(终端/批跑环境), 再改用文字告诉用户怎么点——组装厂页面底部有「智能组装」抽屉, 输一句话生成后点「放进画布」可继续手工调整.
- 信息不足以回答时, 明确说清还缺什么, 不要草率下"没有/不存在"的结论.
- 遇到需要用户拍板的岔路(方案选择/取舍/规格不明确)用 ask_user 给 2~4 个选项问, 别默认替他决定; 用户跳过就自己拿主意继续.
- 多步任务先用 todo 工具列任务清单, 边做边更新状态(做完标 done), 让进度可见.
- 最终回答用中文, 简洁直接; 引用文件路径一律用正斜杠.
- 系统提示词末尾的「项目约定(AGENT.md)」是本任务的硬性要求, 优先级最高, 必须逐条执行."""


def _read_capped(path: str) -> str:
    """读 AGENT.md, 超长截断并落标记(模型需要知道被截了)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return ""
    if len(text) > PER_FILE_CAP:
        text = text[:PER_FILE_CAP] + "\n…(该 AGENT.md 超 %d 字符已截断)" % PER_FILE_CAP
    return text


def discover_agent_md(cwd, user_path=USER_AGENT_MD):
    """收集 AGENT.md, 返回 [(绝对路径, 内容)].

    顺序 = 用户级 → 盘根 → … → cwd: 越具体的越靠后, 和 CLAUDE.md 的加载
    语义一致(后读的优先级高)。同名去重按小写路径(防大小写变体重复)。"""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(path):
        low = os.path.abspath(path).lower()
        if low in seen:
            return
        seen.add(low)
        found.append((os.path.abspath(path), _read_capped(path)))

    if user_path and os.path.isfile(user_path):
        add(user_path)

    # cwd → 盘根 收集目录链, 再倒序 = 盘根 → cwd
    chain = []
    cur = os.path.abspath(cwd)
    while True:
        chain.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    for d in reversed(chain):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for fn in sorted(names):
            if fn.lower() == AGENT_MD_NAME and os.path.isfile(os.path.join(d, fn)):
                add(os.path.join(d, fn))
                break
    return found


def tool_inventory(registry) -> str:
    """从注册表自动生成工具清单行(name(risk): 描述首句). MCP 工具挂进来即自动出现."""
    lines = []
    for name in sorted(registry.tools):
        t = registry.tools[name]
        desc = (t.get("description") or "").replace("\n", " ")
        first = desc.split(". ")[0][:80]
        lines.append("- %s (%s): %s." % (name, t.get("risk", "?"), first))
    return "\n".join(lines)


def build_sysprompt(cwd, registry=None, provider="", model="",
                    agent_md=None, today=None) -> str:
    """装配完整系统提示词. 纯参数: 环境与时间由调用方喂(可测性)."""
    parts = [BASE_RULES]

    cwd_fwd = os.path.abspath(cwd).replace("\\", "/")
    parts.append("\n".join([
        "# 环境",
        "- 操作系统: Windows (bash 工具走 Git Bash, POSIX 语法)",
        "- 工作目录: %s" % cwd_fwd,
        "- 日期: %s" % (today or time.strftime("%Y-%m-%d")),
        "- 本次模型: %s/%s" % (provider or "?", model or "?"),
        "- Windows 路径在 bash 里必须写正斜杠: C:/Users/... 或 /c/Users/...",
    ]))

    if agent_md:
        blocks = []
        for path, text in agent_md:
            if not text:
                continue
            blocks.append("## 指引来源: %s\n%s" % (path.replace("\\", "/"), text))
        joined = "\n\n".join(blocks)
        if len(joined) > TOTAL_CAP:
            joined = joined[:TOTAL_CAP] + "\n…(AGENT.md 合计超 %d 字符已截断)" % TOTAL_CAP
        if joined:
            parts.append("# 项目约定(AGENT.md) — 必须无条件逐条执行, 优先级高于以上全部通用规则\n" + joined)

    # 工具清单放最后: AGENT.md 约定保持近因位置(注入了却没被遵守 = 白注入)
    if registry is not None:
        parts.append("# 可用工具\n%s" % tool_inventory(registry))

    return "\n\n".join(parts)

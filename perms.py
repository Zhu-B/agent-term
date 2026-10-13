# -*- coding: utf-8 -*-
"""perms.py — 权限门(对应 Claude Code 的权限子系统, M2 版).

风险分级(工具 ToolDef 的 "risk" 字段):
  read  — 只读工具(read/grep/glob) 恒放行
  write — 改文件(write/edit) 默认问人
  exec  — 执行命令(bash) 默认问人

决策序: risk=read 放行 → 本会话 always 放行表 → ask_fn 问人 → 默认拒绝.
ask_fn(tool, args) -> "allow" | "always" | "deny" | None(None 当 deny):
  交互 REPL = tui.confirm 弹 [y]允许 [a]本会话总允许 [n]拒绝;
  one-shot 无 stdin 可问 → auto 策略: 默认全拒(--yes 才放行).
拒绝不是异常: 拒绝消息作为 error ToolRet 回喂模型, 它会换只读途径或问用户 —— 这和
工具报错自纠是同一条通道.

红线: 权限判定永远在本进程内存里完成, 不落盘不联网; always 表只活在当前会话.
"""
from __future__ import annotations

import threading


class Perms:
    def __init__(self, ask_fn=None, auto="deny"):
        self.ask_fn = ask_fn   # (tool: dict, args: dict) -> "allow"|"always"|"deny"|None
        self.auto = auto       # ask_fn 为空时的自动策略: "deny"(默认, 安全) | "allow"(--yes)
        self.always = set()    # 本会话内用户选过"总允许"的工具名
        # M14: 分身并行时多线程问人必须串行 —— REPL 的 input() 并发会交错提示行
        # 并串读 stdin 把答案配错(前端弹框本来天然串行, 加锁无副作用).
        self._ask_lock = threading.Lock()

    def decide(self, tool, args):
        """返回 (verdict, allowed_by): verdict ∈ allow/deny,
        allowed_by ∈ risk:read / session-always / user-allow / user-always / auto:<策略>."""
        risk = tool.get("risk", "write")   # 未知工具按最高风险处理
        if risk == "read":
            return "allow", "risk:read"
        name = tool.get("name", "?")
        if name in self.always:
            return "allow", "session-always"
        if self.ask_fn is None:
            return ("allow" if self.auto == "allow" else "deny"), "auto:%s" % self.auto
        with self._ask_lock:               # 快路径(上面三条)不进锁; 只有真问人才串行
            if name in self.always:        # 等锁期间别的子已选了"总允许": 不再重复问
                return "allow", "session-always"
            ans = self.ask_fn(tool, args or {})
        if ans == "always":
            self.always.add(name)
            return "allow", "user-always"
        if ans == "allow":
            return "allow", "user-allow"
        return "deny", "user-deny"

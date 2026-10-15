# -*- coding: utf-8 -*-
"""mcpserver.py — MCP server 模式(M29): 让别的东西把 agent-term 当工具服务器挂.

与 mcpclient.py 同一协议反向: 每行一个 JSON-RPC 消息(initialize →
notifications/initialized → tools/list → tools/call), stdout 回一行一包.

暴露面 = 只读工具子集(read/grep/glob/web_fetch/web_search) —— 不挂 bash/
write/edit/spawn 等: 被挂的调用方拿到的 agent-term 只有"查"没有"改", 权限面
最小; 需要写能力的集成请别用这层, 直接用 driver.AgentApp.

挂法(在别家的 mcp 清单里, 如 Claude Code 的 .mcp.json 或另一个 agent-term 的
mcp.json):
  {"mcpServers": {"agent-term": {"command": "python",
                                 "args": ["C:/Users/10601/agent-term/mcpserver.py"]}}}

M15.2 教训同款: stdin/stdout 双向 reconfigure utf-8; 线上回包 ensure_ascii=True
(纯 ASCII 任何编码假定都对).

测试缝: serve(stdin, stdout, registry, ctx) 纯参数(进程内喂 StringIO 即全链路);
handle(msg, registry, ctx) 单消息可直测.
"""
from __future__ import annotations

import json
import os
import sys

# 只读暴露面: 有意收窄 —— 新增只读工具时手动加这里(默认不放进来, 暴露面只增于决定)
EXPOSED = ("read", "grep", "glob", "web_fetch", "web_search")

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "agent-term", "version": "m29"}


def _tool_entry(t):
    return {"name": t["name"], "description": t.get("description") or "",
            "inputSchema": t.get("input_schema") or {"type": "object"}}


def handle(msg, registry, ctx):
    """单条 JSON-RPC 消息 → 回包 dict(或 None=notification 不用回)."""
    mid = msg.get("id")
    method = msg.get("method") or ""
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO}}
    if method.startswith("notifications/"):
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "tools": [_tool_entry(registry.tools[n]) for n in EXPOSED
                      if n in registry.tools]}}
    if method == "tools/call":
        params = msg.get("params") or {}
        name = str(params.get("name") or "")
        if name not in EXPOSED or name not in registry.tools:
            return {"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32602, "message": "unknown tool: %s" % name}}
        ret = registry.dispatch(name, json.dumps(params.get("arguments") or {}), ctx)
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": ret.content}],
            "isError": not ret.ok}}
    if not method:
        return {"jsonrpc": "2.0", "id": mid, "error": {
            "code": -32600, "message": "not a request"}}
    return {"jsonrpc": "2.0", "id": mid, "error": {
        "code": -32601, "message": "method not found: %s" % method}}


def serve(stdin, stdout, registry, ctx):
    """行循环: 每行一个请求, 回一行一包; 坏行回错误包不断线; EOF 收摊."""
    while True:
        line = stdin.readline()
        if not line:
            return
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict):
                raise ValueError("非对象")
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {
                "code": -32700, "message": "parse error"}}
        else:
            try:
                resp = handle(msg, registry, ctx)
            except Exception as exc:              # 单条崩不炸整条通道
                resp = {"jsonrpc": "2.0", "id": msg.get("id"), "error": {
                    "code": -32603, "message": "internal: %s" % exc}}
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=True) + "\n")
            stdout.flush()


def main():
    # M15.2: 中文 Windows 下子进程通道默认 GBK —— 双端显式 utf-8
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    from tools import ToolCtx, build_registry
    registry = build_registry()
    ctx = ToolCtx(cwd=os.getcwd())
    serve(sys.stdin, sys.stdout, registry, ctx)


if __name__ == "__main__":
    main()

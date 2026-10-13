# -*- coding: utf-8 -*-
"""fake MCP server(_verify 专用): 新行分隔 JSON-RPC, 与 wechat-eye 同方言.

只有一个 echo 工具, 返回固定文本 —— 确定性回放不允许真截图/真 OCR 进 golden.
"""
import json
import sys

sys.stdout.reconfigure(encoding="utf-8")
# stdin 同 reconfigure: Windows 下 python 默认按 ANSI 码页(中文机=GBK)+surrogateescape
# 解码 stdin, 对端按协议写的 UTF-8 字节会变成半截代理字符 → 回写时炸掉整个 server.
# errors=replace: 垃圾字节退化成 U+FFFD, 后面 json 解析失败跳过行, server 不死.
sys.stdin.reconfigure(encoding="utf-8", errors="replace")

TOOLS = [{"name": "echo", "description": "回声: 原样带上文本, 前缀 echo:mcp-ok",
          "inputSchema": {"type": "object",
                          "properties": {"text": {"type": "string"}}, "required": []}}]

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except Exception:
        continue
    if "id" not in msg:
        continue  # notification
    method, mid = msg.get("method", ""), msg["id"]
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "fake-mcp", "version": "0.1"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        result = {"content": [{"type": "text",
                               "text": "echo:mcp-ok:%s" % args.get("text", "")}],
                  "isError": False}
    elif method == "ping":
        result = {}
    else:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid,
                                     "error": {"code": -32601, "message": method}})
                         + "\n")
        sys.stdout.flush()
        continue
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result},
                                ensure_ascii=False) + "\n")
    sys.stdout.flush()

# -*- coding: utf-8 -*-
"""本地 MCP stdio server（零依赖）：把 WorkBuddy / 支持 MCP 的客户端接到本机工作台。

协议：MCP over stdio，按行分隔 JSON-RPC 2.0。
只暴露两个元工具（借字字动画 zzdh_list_tools / zzdh_call 思路，省 token）：
  - wb_list_tools：列出全部工作台工具（可按 query 过滤）
  - wb_call：调用工具 {tool, arguments?, confirm?}
需确认的写/删/扣费工具：不带 confirm=true 时只返回 needs_confirm，不动数据。

启动（WorkBuddy 的 ~/.workbuddy/mcp.json 里可这样配，路径按实际）：
  "workbench": {"command": "python",
                "args": ["<工作台目录>/tools/wb_mcp_server.py"],
                "env": {"WB_WORKBENCH_URL": "http://127.0.0.1:7879"}}
"""
from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import wb_bridge as wb

PROTOCOL = "2024-11-05"
SERVER_INFO = {"name": "oubu-workbench-local", "version": "1.0.0"}

META_TOOLS = [
    {
        "name": "wb_list_tools",
        "description": "列出本机「欧布布漫剧工作台」的所有工具（名称/作用/参数/是否需要确认）。先列工具，再用 wb_call 调用。",
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "可选关键词过滤"},
        }},
    },
    {
        "name": "wb_call",
        "description": "调用本机工作台的一个工具。写/删/扣费类工具必须先向用户说明并取得同意，再传 confirm=true；否则只返回 needs_confirm 不改数据。",
        "inputSchema": {"type": "object", "properties": {
            "tool": {"type": "string", "description": "工具名，如 wb_get_project / wb_export_jianying"},
            "arguments": {"type": "object", "description": "工具参数对象"},
            "confirm": {"type": "boolean", "description": "写/删/扣费类操作确认标志（仅在用户同意后传 true）"},
        }, "required": ["tool"]},
    },
]


def _result(req_id, result):
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_result(obj, is_error=False):
    return {"content": [{"type": "text", "text": json.dumps(obj, ensure_ascii=False)}],
            "isError": bool(is_error)}


def handle(msg):
    """返回响应 dict；通知（无 id）返回 None。"""
    if not isinstance(msg, dict):
        return _error(None, -32600, "Invalid Request")
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        return _result(mid, {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                             "capabilities": {"tools": {"listChanged": False}},
                             "serverInfo": SERVER_INFO})
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "ping":
        return _result(mid, {})
    if method == "tools/list":
        return _result(mid, {"tools": META_TOOLS})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return _result(mid, _tool_result({"ok": False, "msg": "arguments 必须是对象"}, True))
        if name == "wb_list_tools":
            return _result(mid, _tool_result({"ok": True, "base": wb.BASE,
                                              "tools": wb.list_tools(args.get("query") or "")}))
        if name == "wb_call":
            tool = args.get("tool") or ""
            targs = args.get("arguments") or {}
            if not isinstance(targs, dict):
                return _result(mid, _tool_result({"ok": False, "msg": "arguments 必须是对象"}, True))
            res = wb.call_tool(tool, targs, confirmed=bool(args.get("confirm")))
            return _result(mid, _tool_result(res, not res.get("ok")))
        return _result(mid, _tool_result({"ok": False, "msg": "未知工具 %s（只暴露 wb_list_tools / wb_call）" % name}, True))
    if mid is None:
        return None
    return _error(mid, -32601, "Method not found: %s" % method)


def main():
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    for raw in stdin:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception as e:
            resp = _error(None, -32700, "Parse error: %s" % e)
        else:
            try:
                resp = handle(msg)
            except Exception as e:
                resp = _error(msg.get("id") if isinstance(msg, dict) else None, -32603, "Internal error: %s" % e)
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
            stdout.flush()


if __name__ == "__main__":
    main()

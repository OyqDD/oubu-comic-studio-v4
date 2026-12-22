# -*- coding: utf-8 -*-
"""工作台本地 CLI（给 WorkBuddy / 豆包 / 人类在终端里调用）

用法：
  python wb_cli.py list [--json] [query]
  python wb_cli.py call <tool> [--args '<json>' | --args-file path] [--yes]
  python wb_cli.py schema <tool>

退出码：0 成功；1 工具返回失败 / 需要确认；2 用法错误。
环境变量：WB_WORKBENCH_URL（默认 http://127.0.0.1:7879）、WB_WORKBENCH_TIMEOUT
"""
from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import wb_bridge as wb


def _dump(obj):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print(json.dumps(obj, ensure_ascii=False, indent=1))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="wb_cli", description="欧布布漫剧工作台 · 本地 CLI（仅本机回环）")
    sub = ap.add_subparsers(dest="cmd")

    p_list = sub.add_parser("list", help="列出可用工具")
    p_list.add_argument("query", nargs="?", default="")
    p_list.add_argument("--json", action="store_true", help="输出 JSON（默认也是 JSON）")

    p_call = sub.add_parser("call", help="调用工具")
    p_call.add_argument("tool")
    p_call.add_argument("--args", default="", help="JSON 字符串（{...}）")
    p_call.add_argument("--args-file", default="", help="从文件读 JSON 参数")
    p_call.add_argument("--yes", action="store_true", help="确认执行写/删/扣费类工具")

    p_schema = sub.add_parser("schema", help="看某个工具的参数说明")
    p_schema.add_argument("tool")

    a = ap.parse_args(argv)
    if a.cmd == "list" or not a.cmd:
        _dump({"ok": True, "base": wb.BASE, "tools": wb.list_tools(getattr(a, "query", ""))})
        return 0
    if a.cmd == "schema":
        t = wb.TOOL_MAP.get(a.tool if a.tool.startswith("wb_") else "wb_" + a.tool)
        if not t:
            _dump({"ok": False, "msg": "没有工具 %s" % a.tool})
            return 1
        _dump({"ok": True, "name": t["name"], "scope": t["scope"], "confirm_required": t["confirm"],
               "description": t["description"], "args": t["args"]})
        return 0
    if a.cmd == "call":
        raw = a.args
        if a.args_file:
            try:
                with open(a.args_file, encoding="utf-8") as f:
                    raw = f.read()
            except Exception as e:
                _dump({"ok": False, "msg": "读 --args-file 失败：%s" % e})
                return 2
        args = {}
        if raw and raw.strip():
            try:
                args = json.loads(raw)
                if not isinstance(args, dict):
                    raise ValueError("参数必须是 JSON 对象")
            except Exception as e:
                _dump({"ok": False, "msg": "--args 解析失败：%s" % e})
                return 2
        res = wb.call_tool(a.tool, args, confirmed=a.yes)
        _dump(res)
        return 0 if res.get("ok") else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())

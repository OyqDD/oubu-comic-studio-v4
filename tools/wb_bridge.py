# -*- coding: utf-8 -*-
"""WorkBuddy / 豆包 → 本机欧布布漫剧工作台的桥（CLI 与 MCP 共用）

只走本机回环 HTTP（默认 http://127.0.0.1:7879），不调用任何外部线上 API。
- 元工具模式（借字字动画 zzdh_list_tools / zzdh_call）：先列工具再调用，省 token。
- 写/删/扣费用时的操作带确认闸：未传 confirm=True 时只返回 needs_confirm，不动数据。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("WB_WORKBENCH_URL", "http://127.0.0.1:7879").rstrip("/")
TIMEOUT = float(os.environ.get("WB_WORKBENCH_TIMEOUT", "120"))
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(method, path, params=None, body=None, raw=None, headers=None, timeout=None, base=None):
    url = (base or BASE) + path
    if params:
        q = {k: v for k, v in params.items() if v is not None}
        if q:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(q)
    hdrs = dict(headers or {})
    data = None
    if raw is not None:
        data = raw
        hdrs.setdefault("Content-Type", "application/octet-stream")
    elif body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
    try:
        with _OPENER.open(req, timeout=timeout or TIMEOUT) as r:
            txt = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        try:
            j = json.loads(txt)
        except Exception:
            j = {"ok": False, "msg": "HTTP %s: %s" % (e.code, txt[:300])}
        if not isinstance(j, dict):
            j = {"ok": False, "msg": str(j)[:300]}
        j.setdefault("ok", False)
        j.setdefault("msg", "HTTP %s" % e.code)
        j["http_status"] = e.code
        return j
    except Exception as e:
        return {"ok": False, "msg": "连不上工作台（%s）：%s" % (url, e)}
    try:
        j = json.loads(txt)
    except Exception:
        return {"ok": False, "msg": "返回不是 JSON：%s" % txt[:200]}
    return j if isinstance(j, dict) else {"ok": True, "data": j}


# ---- 工具定义（name 统一 wb_ 前缀） ----
TOOLS = [
    {
        "name": "wb_health", "scope": "read", "confirm": False,
        "description": "检查当前绑定剧集：幕数/资产/缺图/无成片幕/候选数/渲染是否在跑/最近渲染告警/资产引擎供应商位。",
        "args": {},
        "run": lambda a, c: http_json("GET", "/api/studio/health"),
    },
    {
        "name": "wb_get_project", "scope": "read", "confirm": False,
        "description": "读当前剧集概要：root、ep、meta、幕列表（no/title/genre/dur/start/end）、资产数。不含每幕长提示词。",
        "args": {},
        "run": lambda a, c: _summarize_project(),
    },
    {
        "name": "wb_get_act", "scope": "read", "confirm": False,
        "description": "读某一幕完整分镜（提示词、shots、dialogue、refs、beats）。",
        "args": {"no": "幕号整数（必填）"},
        "run": lambda a, c: http_json("GET", "/api/act/%s" % int(a.get("no") or 0)),
    },
    {
        "name": "wb_update_act", "scope": "write", "confirm": True,
        "description": "改某一幕字段（title/prompt/dialogue 等）；只改传入字段，写回前自动备份。",
        "args": {"no": "幕号整数", "patch": "要改的字段对象，如 {prompt:'...'}"},
        "run": lambda a, c: _update_act(a),
    },
    {
        "name": "wb_list_assets", "scope": "read", "confirm": False,
        "description": "列出当前剧集资产（key/名称/类型/是否有图）。",
        "args": {},
        "run": lambda a, c: http_json("GET", "/api/assets"),
    },
    {
        "name": "wb_list_candidates", "scope": "read", "confirm": False,
        "description": "列出资产抽卡候选池（可按 key 过滤）。",
        "args": {"key": "资产 key（可选，如 图片1）"},
        "run": lambda a, c: http_json("GET", "/api/asset/candidates", {"key": a.get("key") or ""}, timeout=60),
    },
    {
        "name": "wb_upload_candidate", "scope": "write", "confirm": False,
        "description": "把本机一张图片上传为某资产 key 的抽卡候选（豆包生图后导入；不直接改主图）。",
        "args": {"key": "资产 key（必填）", "file_path": "本机图片绝对路径", "name": "原文件名（可选）",
                 "source": "来源，默认 doubao", "note": "备注（可选）", "batch": "批次（可选）"},
        "run": lambda a, c: _upload_candidate(a),
    },
    {
        "name": "wb_pick_candidate", "scope": "write", "confirm": True,
        "description": "把某条候选设为该资产的主图（覆盖主文件，旧主图备份，刷新缩略图，写回分镜 JSON）。",
        "args": {"key": "资产 key", "cid": "候选 id"},
        "run": lambda a, c: http_json("POST", "/api/asset/candidates/pick", body={"key": a.get("key"), "cid": a.get("cid")}),
    },
    {
        "name": "wb_delete_candidate", "scope": "write", "confirm": True,
        "description": "删除候选池中的一条候选（不动主图）。",
        "args": {"key": "资产 key", "cid": "候选 id"},
        "run": lambda a, c: http_json("DELETE", "/api/asset/candidates", {"key": a.get("key"), "cid": a.get("cid")}),
    },
    {
        "name": "wb_export_jianying", "scope": "write", "confirm": True,
        "description": "把当前剧集导出成剪映草稿（成片优先、缺成片用资产图/占位图，台词成字幕轨；默认写入配置的剪映草稿目录并登记 root_meta）。",
        "args": {"draft_root": "草稿根目录（可选，默认取配置）", "name": "草稿名（可选）",
                 "overwrite": "同名是否覆盖，默认 false", "include_speaker": "字幕带说话人，默认 false",
                 "register": "是否登记进剪映 root_meta_info，默认 true",
                 "media_dir": "成片 mp4 所在目录（可选，默认按当前剧集目录名去成片输出里找）"},
        "run": lambda a, c: http_json("POST", "/api/jianying/export", body={k: a.get(k) for k in
                                  ("draft_root", "name", "overwrite", "include_speaker", "register", "media_dir") if k in a}, timeout=300),
    },
    {
        "name": "wb_workflow_list", "scope": "read", "confirm": False,
        "description": "列出工作流槽位注册表（含预留的本地 Qwen 生图工作流与图片供应商位）。",
        "args": {},
        "run": lambda a, c: http_json("GET", "/api/workflow/registry"),
    },
    {
        "name": "wb_workflow_get", "scope": "read", "confirm": False,
        "description": "读取某个工作流的完整 API JSON 与槽位绑定。",
        "args": {"id": "工作流 id"},
        "run": lambda a, c: http_json("GET", "/api/workflow/get", {"id": a.get("id") or ""}),
    },
    {
        "name": "wb_workflow_preview", "scope": "read", "confirm": False,
        "description": "按槽位绑定回填工作流并返回结果（不执行生成）。可传 id 或直接传 workflow/slots。",
        "args": {"id": "工作流 id（可选）", "workflow": "对象或 JSON 字符串（可选）", "slots": "槽位数组（可选）",
                 "values": "槽位值对象，如 {prompt:'...',width:1024,height:1024,seed:42}"},
        "run": lambda a, c: http_json("POST", "/api/workflow/preview", body={k: a.get(k) for k in
                                  ("id", "workflow", "slots", "values") if k in a}),
    },
    {
        "name": "wb_workflow_save", "scope": "write", "confirm": True,
        "description": "新建/更新一条工作流槽位注册（写 config/workflows/<id>.json，自动备份最近 5 版）。",
        "args": {"id": "工作流 id", "name": "名称", "media": "image/video/audio", "workflow": "ComfyUI API JSON 对象",
                 "slots": "槽位数组", "enabled": "是否启用（预留模型建议 false）", "note": "备注"},
        "run": lambda a, c: http_json("POST", "/api/workflow/save", body={k: a.get(k) for k in
                                  ("id", "name", "media", "workflow", "slots", "enabled", "reserved", "note") if k in a}),
    },
    {
        "name": "wb_provider_set", "scope": "write", "confirm": True,
        "description": "改资产图供应商位（doubao_manual / local_qwen_image 的 enabled、workflow_id、base_url）。",
        "args": {"id": "供应商 id", "enabled": "布尔（可选）", "workflow_id": "绑定工作流 id（可选）", "base_url": "ComfyUI 地址（可选）"},
        "run": lambda a, c: http_json("POST", "/api/workflow/provider", body={k: a.get(k) for k in
                                  ("id", "enabled", "workflow_id", "base_url", "name", "note") if k in a}),
    },
    {
        "name": "wb_render_status", "scope": "read", "confirm": False,
        "description": "读渲染队列/进度/当前幕/LoRA 链与最近日志。",
        "args": {},
        "run": lambda a, c: _render_summary(),
    },
    {
        "name": "wb_list_outputs", "scope": "read", "confirm": False,
        "description": "列出当前剧集已有成片 mp4。",
        "args": {},
        "run": lambda a, c: http_json("GET", "/api/outputs", timeout=30),
    },
    {
        "name": "wb_render_acts", "scope": "write", "confirm": True,
        "description": "提交渲染指定幕（走当前出片后端，可能是 tela/本地，耗时长；会把任务排进渲染队列）。",
        "args": {"acts": "幕标签数组，如 ['ACT-09','ACT-10']", "force": "是否强制重渲"},
        "run": lambda a, c: http_json("POST", "/api/render/start", body={
            "acts": a.get("acts") or [], "force": bool(a.get("force"))}, timeout=60),
    },
    {
        "name": "wb_sync_project", "scope": "write", "confirm": True,
        "description": "切换当前剧集目录（root 为含分镜 JSON 的目录）；会改变工作台当前绑定项目。",
        "args": {"root": "剧集目录绝对路径"},
        "run": lambda a, c: http_json("POST", "/api/sync", body={"root": a.get("root") or ""}, timeout=60),
    },
]

TOOL_MAP = {t["name"]: t for t in TOOLS}


def list_tools(query=""):
    q = str(query or "").strip().lower()
    out = []
    for t in TOOLS:
        if q and q not in (t["name"] + " " + t["description"] + " " + t.get("scope", "")).lower():
            continue
        out.append({"name": t["name"], "scope": t["scope"], "confirm_required": t["confirm"],
                    "description": t["description"], "args": t["args"]})
    return out


def call_tool(name, arguments=None, confirmed=False, base=None):
    name = str(name or "").strip()
    if not name.startswith("wb_"):
        name = "wb_" + name
    t = TOOL_MAP.get(name)
    if not t:
        return {"ok": False, "msg": "没有工具 %s（先 wb_list_tools）" % name}
    args = dict(arguments or {}) if isinstance(arguments, dict) else {}
    if t["confirm"] and not (confirmed or args.get("confirm")):
        return {"ok": False, "needs_confirm": True, "tool": name,
                "msg": "这是写/删/扣费类操作：先向用户说明影响并取得同意，再传 confirm=true 重试。"}
    args.pop("confirm", None)
    if base:
        # 临时 base 覆盖（测试用）
        return _call_with_base(t, args, base)
    return _call_safe(t, args)


def _call_with_base(t, args, base):
    # 极简：修改模块 BASE 的副本较麻烦，直接复用同一逻辑替换路径
    try:
        old = BASE
        globals()["BASE"] = base
        return _call_safe(t, args)
    finally:
        globals()["BASE"] = old


def _call_safe(t, args):
    try:
        return t["run"](args, False)
    except Exception as e:
        return {"ok": False, "msg": "工具 %s 执行出错：%s" % (t["name"], e)}


def _summarize_project():
    j = http_json("GET", "/api/bootstrap")
    if not j.get("ok") and "acts" not in j and "storyboard" not in j:
        return j
    sb = j.get("storyboard") or {}
    acts = []
    for a in sb.get("acts") or []:
        acts.append({"no": a.get("no"), "title": a.get("title"), "genre": a.get("genre"),
                     "dur": a.get("dur") or a.get("duration"), "start": a.get("start"), "end": a.get("end"),
                     "group": a.get("group")})
    return {"ok": True, "root": j.get("root"), "ep": j.get("ep") or sb.get("ep"),
            "meta": sb.get("meta"), "asset_count": len(sb.get("assets") or {}),
            "acts": acts}


def _update_act(a):
    no = int(a.get("no") or 0)
    patch = a.get("patch")
    if not isinstance(patch, dict) or not patch:
        return {"ok": False, "msg": "需要 no 与 patch（字段对象）"}
    cur = http_json("GET", "/api/act/%s" % no)
    if not cur.get("ok"):
        return cur
    # 只认 ActEditReq 的字段（其余字段服务端不会接收）
    body = {}
    allowed = ("title", "prompt", "dialogue", "duration", "shots", "refs")
    for k in allowed:
        if k in patch:
            body[k] = patch[k]
    if not body:
        return {"ok": False, "msg": "patch 里没有可写字段（允许：%s）" % ", ".join(allowed)}
    return http_json("POST", "/api/act/%s" % no, body=body, timeout=60)


def _upload_candidate(a):
    key = str(a.get("key") or "").strip()
    fp = str(a.get("file_path") or "").strip()
    if not key or not fp:
        return {"ok": False, "msg": "需要 key 与 file_path"}
    if not os.path.isfile(fp):
        return {"ok": False, "msg": "文件不存在：%s" % fp}
    if os.path.getsize(fp) > 40 * 1024 * 1024:
        return {"ok": False, "msg": "图片超过 40MB"}
    with open(fp, "rb") as f:
        raw = f.read()
    params = {"key": key, "name": a.get("name") or os.path.basename(fp),
              "source": a.get("source") or "doubao",
              "note": a.get("note") or "", "batch": a.get("batch") or ""}
    return http_json("POST", "/api/asset/candidates/upload", params=params, raw=raw, timeout=60)


def _render_summary():
    j = http_json("GET", "/api/render/status", timeout=30)
    if not isinstance(j, dict):
        return {"ok": False, "msg": "返回异常"}
    keep = {k: j.get(k) for k in ("running", "done", "total", "current", "elapsed", "error",
                                  "video", "plan", "plan_done", "worker_alive", "lora")}
    keep["ok"] = True
    keep["messages_tail"] = (j.get("messages") or [])[-8:]
    return keep

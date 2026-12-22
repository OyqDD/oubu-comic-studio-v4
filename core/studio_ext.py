# -*- coding: utf-8 -*-
"""工作台扩展路由：工坊（剪映导出 / 资产抽卡 / 工作流槽位 / 健康检查）

挂到 server.py：
    from core import studio_ext
    app.include_router(studio_ext.make_router(ctx))
"""
from __future__ import annotations

import copy
import os
import re
import shutil
import threading
import time
from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from core import asset_candidates as ac
from core import jianying_export as jy
from core import workflow_slots as ws

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _movie_dirs(ctx, root, media_dir=""):
    dirs = []
    if media_dir:
        dirs.append(media_dir)
    base = os.path.basename(os.path.abspath(root or "").rstrip("\\/"))
    try:
        for r in ctx["out_roots"]():
            if r:
                dirs.append(os.path.join(r, base))
    except Exception:
        pass
    try:
        dirs.append(ctx["out_dir"]())
    except Exception:
        pass
    out, seen = [], set()
    for d in dirs:
        if not d:
            continue
        k = os.path.normcase(os.path.abspath(d))
        if k not in seen and os.path.isdir(k):
            seen.add(k)
            out.append(k)
    return out


def resolve_media_by_act(ctx, root, media_dir=""):
    """扫描成片目录：幕号 -> 最新 mp4（文件名带 ACT-xx，合集按标签全部映射）。"""
    res = {}
    for d in _movie_dirs(ctx, root, media_dir):
        try:
            names = os.listdir(d)
        except Exception:
            continue
        for f in names:
            if not f.lower().endswith(".mp4"):
                continue
            p = os.path.join(d, f)
            try:
                mt = os.path.getmtime(p)
            except Exception:
                continue
            for n in [int(x) for x in re.findall(r"ACT-(\d+)", f, re.I)]:
                if n not in res or mt > res[n][0]:
                    res[n] = (mt, p)
    return {k: v[1] for k, v in res.items()}



# ---------------- 本地出图（ComfyUI，Qwen-Image 2.1 GGUF） ----------------
_DEF_BASE = "http://127.0.0.1:8188"


def _wf_out_dir():
    d = os.path.join(ROOT_DIR, "uploads", "wf_out")
    os.makedirs(d, exist_ok=True)
    return d


def _comfy_submit(base, wf, client_id="wbench"):
    import requests
    r = requests.post(base.rstrip("/") + "/prompt", json={"prompt": wf, "client_id": client_id}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError("ComfyUI 拒绝任务（%s）：%s" % (r.status_code, (r.text or "")[:240]))
    j = r.json() or {}
    if j.get("node_errors"):
        raise RuntimeError("ComfyUI 节点报错：%s" % str(j.get("node_errors"))[:300])
    return j.get("prompt_id") or ""


def _comfy_wait(base, pid, timeout=1800):
    import time as _t
    import requests
    t0 = _t.time()
    while _t.time() - t0 < timeout:
        try:
            h = requests.get(base.rstrip("/") + "/history/" + pid, timeout=20).json() or {}
        except Exception:
            h = {}
        node = h.get(pid) or {}
        outs = node.get("outputs") or {}
        imgs = []
        for nid, o in outs.items():
            for im in (o.get("images") or []):
                d = dict(im)
                d["node"] = nid
                imgs.append(d)
        if imgs:
            return imgs, round(_t.time() - t0, 1)
        st = (node.get("status") or {}).get("status_str")
        if st == "error":
            msgs = (node.get("status") or {}).get("messages") or []
            raise RuntimeError("ComfyUI 执行失败：%s" % str(msgs)[:300])
        _t.sleep(1.5)
    raise RuntimeError("ComfyUI 等待超时（%ds）" % timeout)


def _comfy_fetch(base, im, save_dir, prefix="out"):
    import requests
    r = requests.get(base.rstrip("/") + "/view", timeout=120,
                     params={"filename": im.get("filename"), "subfolder": im.get("subfolder", ""),
                             "type": im.get("type", "output")})
    if r.status_code != 200:
        raise RuntimeError("取图失败 HTTP %s" % r.status_code)
    raw = r.content
    fn = "%s_%s" % (prefix, re.sub(r"[^\w.\-]", "_", str(im.get("filename") or "out.png")))
    p = os.path.join(save_dir, fn)
    with open(p, "wb") as f:
        f.write(raw)
    return p, raw


def _comfy_upload(base, file_path, name):
    import requests
    with open(file_path, "rb") as f:
        files = {"image": (name, f, "image/png")}
        r = requests.post(base.rstrip("/") + "/upload/image", files=files,
                          data={"overwrite": "true", "type": "input"}, timeout=120)
    if r.status_code != 200:
        raise RuntimeError("上传参考图失败 HTTP %s：%s" % (r.status_code, (r.text or "")[:160]))
    j = r.json() or {}
    nm = j.get("name") or name
    if j.get("subfolder"):
        nm = str(j.get("subfolder")).replace("\\", "/") + "/" + nm
    return nm


def _local_base(body=None, wid=""):
    """取本地 ComfyUI 地址：body.base_url → 注册表 local_qwen_image.base_url → 默认 8188。"""
    b = str((body or {}).get("base_url") or "").strip()
    if b:
        return b.rstrip("/")
    reg = ws.public_registry() or {}
    provs = reg.get("image_providers") or []
    for p in provs:
        if p.get("id") == "local_qwen_image" and p.get("base_url"):
            return str(p["base_url"]).rstrip("/")
    for p in provs:
        if wid and p.get("workflow_id") == wid and p.get("base_url"):
            return str(p["base_url"]).rstrip("/")
    return _DEF_BASE


def _inject_ref2(wf, ref2_name):
    """编辑工作流需要第二张参考图时，动态补 LoadImage 62 与 images.image_2 连线。"""
    if not ref2_name:
        return wf
    wf.setdefault("62", {"class_type": "LoadImage", "inputs": {"image": ref2_name}})
    n6 = wf.get("6", {}).setdefault("inputs", {})
    n6["images.image_2"] = ["62", 0]
    return wf


def build_asset_prompt(meta, style="真人写实", mode="t2i", extra=""):
    """按资产类型套出图提示词模板（角色=无头三视图+脸部特写母版；场景=三向板；道具=设定图）。"""
    typ = str((meta or {}).get("type") or "character")
    desc = str((meta or {}).get("desc") or "").strip()
    name = str((meta or {}).get("name") or "").strip()
    use = str((meta or {}).get("ref_usage") or "")
    if typ == "scene":
        p = ("场景参考板：%s。同一建筑与陈设三向展示——左上为正面视角、左下为背面视角、右侧为垂直俯视平面图，"
             "三图建筑结构、门窗数量、陈设位置、材质、光色完全一致；无人物、无文字、无水印、无边框标注。" % (desc or name))
    elif typ == "prop":
        p = ("道具设定图：%s。纯白无缝背景，单个道具居中完整展示正面与侧面，形制一致，柔和影棚光，"
             "无人物、无文字、无水印。" % (desc or name))
    else:
        if use == "h3_multi_view" or True:
            p = ("原创角色设定图，专业角色设计板：%s。纯白无缝背景，同一角色同一套服装同一配色；"
                 "左侧三列并排全身：正面（完整头部、五官、发型）、侧面无头服装展示（颈部以下，不画头部）、"
                 "背面含头全身；右侧上下两张脸部颈部特写；无背景环境、无文字、无水印、无标尺，柔和均匀棚拍光。"
                 % (desc or name))
    if style:
        p += "画风：%s。" % style
    if extra:
        p += str(extra)
    return p



# ---------------- 批量一键出图（占位灰图 → 本机出图 → 自动设为主图） ----------------
_BATCH = {}


def _is_placeholder_file(p):
    """判断 assets 里的主图是不是管线写的 256×256 灰底占位 PNG（或缺失）。"""
    try:
        if not os.path.isfile(p):
            return True
        if os.path.getsize(p) > 60 * 1024:
            return False
        with open(p, "rb") as f:
            head = f.read(32)
        if head[:8] != b"\x89PNG\r\n\x1a\n":
            return False
        import struct as _s
        w, h = _s.unpack(">II", head[16:24])
        return w == 256 and h == 256
    except Exception:
        return False


def _batch_pub():
    if not _BATCH:
        return None
    return {k: (list(v) if isinstance(v, list) else v) for k, v in _BATCH.items() if k != "root"}


def _apply_candidate_to_main(ctx, root, data, path, key, cid):
    """把候选设成主图（与 /api/asset/candidates/pick 同逻辑，供后台批量出图线程用）。"""
    idx, ent, c = ac.find_candidate(root, key, cid)
    if not c:
        return {"ok": False, "msg": "找不到候选 %s" % cid}
    src = ac.candidate_path(root, c)
    if not os.path.isfile(src):
        return {"ok": False, "msg": "候选文件丢失"}
    assets_dir = os.path.join(root, "assets")
    os.makedirs(assets_dir, exist_ok=True)
    amap = data.setdefault("assets", {})
    old_fn = str(amap.get(key) or "")
    if key not in amap and key not in (data.get("assets_meta") or {}):
        return {"ok": False, "msg": "资产 %s 不在当前分镜 JSON 里" % key}
    cand_ext = os.path.splitext(src)[1].lower()
    new_fn = old_fn or (key + cand_ext)
    target = os.path.join(assets_dir, new_fn)
    try:
        if os.path.isfile(target):
            bdir = os.path.join(root, ac.SUBDIR, "_backup", ac._safe_key(key))
            os.makedirs(bdir, exist_ok=True)
            shutil.copy2(target, os.path.join(
                bdir, "%s.%s%s" % (os.path.splitext(new_fn)[0], datetime.now().strftime("%Y%m%d_%H%M%S"),
                                   os.path.splitext(new_fn)[1] or ".png")))
    except Exception:
        pass
    try:
        old_ext = os.path.splitext(new_fn)[1].lower()
        if old_ext and old_ext != cand_ext:
            from PIL import Image
            with Image.open(src) as im:
                if old_ext in (".jpg", ".jpeg"):
                    im.convert("RGB").save(target, "JPEG", quality=92)
                else:
                    im.save(target, "PNG")
        else:
            shutil.copyfile(src, target)
    except Exception as e:
        return {"ok": False, "msg": "写入主图失败：%s" % e}
    amap[key] = new_fn
    try:
        ctx["backup_json"](path)
        ctx["write_json"](path, data)
    except Exception as e:
        return {"ok": False, "msg": "JSON 写盘失败：%s" % e}
    now = int(time.time())
    for x in ent.get("candidates") or []:
        x["picked"] = str(x.get("id")) == cid
        x["picked_at"] = now if x["picked"] else 0
    ac.save_index(root, idx)
    try:
        ctx["make_thumb"](target, key)
    except Exception:
        pass
    return {"ok": True, "main_file": new_fn}


def _batch_worker(ctx, job, body, data, path):
    from core import local_power as _lp
    root = job["root"]
    # data/path 在启动任务时由路由捕获传入（不在这里重读 STATE）——批量跑 5 分钟期间切剧集也不会串写
    amap = data.setdefault("assets", {})
    ameta = data.get("assets_meta") or {}
    style = str((data.get("meta") or {}).get("style") or "真人写实")
    base = _local_base(None, "qwen_image_2_1_edit" if job["mode"] == "edit" else "qwen_image_2_1_t2i")
    ok, why = _lp.acquire_comfy(base)
    if not ok:
        job["errors"].append("ComfyUI 未就绪：" + why)
        job["log"].append("❌ ComfyUI 未就绪：" + why)
        job["running"] = False
        job["finished"] = time.time()
        return
    try:
        for i, key in enumerate(job["keys"]):
            if job.get("cancel"):
                job["log"].append("⏹ 已取消（剩 %d 张未出）" % (len(job["keys"]) - i))
                break
            job["current"] = key
            job["current_idx"] = i + 1
            meta = ameta.get(key) or {}
            mode = job["mode"]
            prompt = str((body.get("prompts") or {}).get(key) or "").strip() or build_asset_prompt(meta, style, mode)
            prompt += str(body.get("prompt_extra") or "")
            wid = "qwen_image_2_1_edit" if mode == "edit" else "qwen_image_2_1_t2i"
            item, wf = ws.get_workflow(wid)
            values = {"prompt": prompt, "negative_prompt": str(body.get("negative_prompt") or ""),
                      "seed": int(body.get("seed") or 0) or (int(time.time()) % 2147483647),
                      "steps": int(body.get("steps") or 8),
                      "cfg": float(body.get("cfg") if body.get("cfg") is not None else 1.0),
                      "width": int(body.get("width") or 1024), "height": int(body.get("height") or 1024),
                      "lora_strength": 1.0}
            t0 = time.time()

            def _fail(msg):
                job["failed"] += 1
                job["done"] += 1
                job["failed_keys"].append(key)
                job["errors"].append("%s：%s" % (key, str(msg)[:160]))
                job["log"].append("❌ %s %s" % (key, str(msg)[:120]))

            if mode == "edit":
                rf = os.path.join(root, "assets", str(amap.get(key) or ""))
                if not os.path.isfile(rf) or _is_placeholder_file(rf):
                    _fail("没有可编辑的真图主图（批量编辑请先出完图）")
                    continue
                try:
                    values["ref_image_1"] = _comfy_upload(base, rf, key + "_main.png")
                    values["resolution"] = 1024
                except Exception as e:
                    _fail(e)
                    continue
            res = ws.resolve_workflow(wf, (item or {}).get("slots") or ws.guess_slots(wf), values)
            if not res.get("ok") or res.get("unresolved_placeholders"):
                _fail("槽位回填失败：%s" % str(res.get("msg") or res.get("unresolved_placeholders"))[:120])
                continue
            try:
                pid = _comfy_submit(base, res["workflow"])
                imgs, _secs = _comfy_wait(base, pid, timeout=int(body.get("timeout") or 1800))
                outdir = os.path.join(_wf_out_dir(), pid)
                os.makedirs(outdir, exist_ok=True)
                _p, raw = _comfy_fetch(base, imgs[0], outdir, prefix=key)
            except Exception as e:
                _fail("出图失败：%s" % str(e)[:140])
                continue
            r = ac.add_candidate(root, data, key, raw, name="batch_%s.png" % key, source="local_qwen",
                                 note="一键批量出图 %s" % mode, batch=job["id"])
            if not r.get("ok"):
                _fail("写候选失败：%s" % r.get("msg"))
                continue
            cid = r["candidate"]["id"]
            ares = _apply_candidate_to_main(ctx, root, data, path, key, cid)
            if not ares.get("ok"):
                _fail("设主图失败：%s" % ares.get("msg"))
                continue
            job["ok"] += 1
            job["done"] += 1
            job["done_keys"].append(key)
            job["log"].append("✅ %s 完成（%d/%d，%.0fs）" % (key, i + 1, len(job["keys"]), time.time() - t0))
    finally:
        job["running"] = False
        job["finished"] = time.time()
        job["current"] = ""
        try:
            _lp.release_comfy(base)
        except Exception:
            pass


def make_router(ctx):
    router = APIRouter()

    async def _json(request: Request):
        try:
            data = await request.json()
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    # ---------------- 基础 ----------------
    @router.get("/api/studio/ping")
    def studio_ping():
        return {"ok": True, "service": "workbench-studio-ext", "version": 1}

    @router.get("/api/studio/health")
    def studio_health():
        ctx["ensure_loaded"]()
        st = ctx["state"]
        data = st.get("data") or {}
        root = st.get("root") or ""
        am = data.get("assets") or {}
        fmap = {}
        try:
            fmap = ctx["asset_map"](data=data) or {}
        except Exception:
            pass
        known = list(am.keys()) + [k for k in (data.get("assets_meta") or {}) if k not in am]
        missing = [k for k in known if k not in fmap]
        acts = sorted(data.get("acts") or [], key=lambda a: int(a.get("no") or 0))
        media = resolve_media_by_act(ctx, root)
        no_media = [int(a.get("no") or 0) for a in acts if int(a.get("no") or 0) not in media]
        idx = ac.load_index(root) if root else {"items": {}}
        cand_total = sum(len((v or {}).get("candidates") or []) for v in (idx.get("items") or {}).values())
        render = ctx.get("render") or {}
        msgs = list(render.get("messages") or [])
        bad = [m for m in msgs if str(m).startswith(("❌", "⚠️"))][-15:]
        return {"ok": True, "name": st.get("name") or "", "root": root,
                "acts": len(acts), "assets": len(known), "missing_assets": missing,
                "rendered_acts": sorted(media.keys()), "no_media_acts": no_media,
                "candidate_total": cand_total,
                "candidate_keys": sorted((idx.get("items") or {}).keys()),
                "render_running": bool(render.get("running")),
                "render_errors": bad,
                "providers": ws.public_registry().get("image_providers") or []}

    # ---------------- 剪映草稿导出 ----------------
    @router.get("/api/jianying/info")
    def jianying_info(root: str = ""):
        cfg = jy.load_cfg()
        def isdir(p):
            try:
                return bool(p) and os.path.isdir(p)
            except Exception:
                return False
        dr = cfg.get("draft_root")
        rmf = cfg.get("root_meta_file")
        ctx["ensure_loaded"]()
        croot = ctx["state"].get("root") or ""
        return {"ok": True, "config": cfg, "draft_root_exists": isdir(dr),
                "root_meta_exists": bool(rmf) and os.path.isfile(rmf),
                "current_root": croot,
                "media_dirs": _movie_dirs(ctx, root or croot)}

    @router.post("/api/jianying/config")
    async def jianying_config(request: Request):
        body = await _json(request)
        if not body:
            return {"ok": False, "msg": "body 需为 JSON"}
        patch = {}
        for k in ("draft_root", "root_meta_file", "name_template"):
            if isinstance(body.get(k), str) and body[k].strip():
                patch[k] = body[k].strip()
        for k in ("include_speaker", "auto_register"):
            if k in body:
                patch[k] = bool(body[k])
        cfg = jy.save_cfg(patch)
        return {"ok": True, "msg": "已保存剪映导出配置", "config": cfg}

    @router.post("/api/jianying/export")
    async def jianying_export(request: Request):
        body = await _json(request)
        ctx["ensure_loaded"]()
        st = ctx["state"]
        root = str(body.get("root") or st.get("root") or "").strip()
        if root and os.path.normcase(os.path.abspath(root)) != os.path.normcase(os.path.abspath(st.get("root") or "")):
            data = None
            try:
                data, _n, _p = ctx["load_storyboard"](root)
            except Exception:
                data = None
            if not data:
                return {"ok": False, "msg": "指定 root 读不到分镜 JSON：%s" % root}
        else:
            root = st.get("root") or ""
            data = st.get("data") or {}
        if not data or not data.get("acts"):
            return {"ok": False, "msg": "当前没有分镜数据可导出"}
        media = resolve_media_by_act(ctx, root, str(body.get("media_dir") or ""))
        opts = {
            "draft_root": body.get("draft_root") or "",
            "name": body.get("name") or "",
            "overwrite": bool(body.get("overwrite")),
            "register": body.get("register", True),
            "include_speaker": body.get("include_speaker"),
            "root_meta_file": body.get("root_meta_file") or "",
        }
        opts = {k: v for k, v in opts.items() if v not in (None, "")}
        if "include_speaker" in body and body.get("include_speaker") is None:
            opts.pop("include_speaker", None)
        res = jy.export_draft(data, root, media_by_act=media, opts=opts)
        if res.get("ok"):
            render = ctx.get("render") or {}
            if render.get("running"):
                res.setdefault("warnings", []).append("导出时工作台正在渲染，未完成的幕已用图片/占位图兜底；建议渲完后重新导出。")
            res["media_acts"] = sorted(media.keys())
            res["media_total"] = len(media)
        return res

    # ---------------- 工作流槽位注册表 ----------------
    @router.get("/api/workflow/registry")
    def workflow_registry():
        return ws.public_registry()

    @router.get("/api/workflow/get")
    def workflow_get(id: str = ""):
        item, wf = ws.get_workflow(id)
        if not item:
            return {"ok": False, "msg": "没有这个工作流 id"}
        return {"ok": True, "item": item, "workflow": wf,
                "unresolved_placeholders": ws._find_placeholders(wf)}

    @router.post("/api/workflow/guess")
    async def workflow_guess(request: Request):
        body = await _json(request)
        wf = body.get("workflow")
        if isinstance(wf, str):
            import json
            try:
                wf = json.loads(wf)
            except Exception as e:
                return {"ok": False, "msg": "workflow JSON 解析失败：%s" % e}
        if not isinstance(wf, dict) or not wf:
            return {"ok": False, "msg": "缺 workflow（ComfyUI API 格式对象）"}
        return {"ok": True, "slots": ws.guess_slots(wf)}

    @router.post("/api/workflow/save")
    async def workflow_save(request: Request):
        body = await _json(request)
        res = ws.save_workflow(body)
        if res.get("ok"):
            p = os.path.join(ws.WF_DIR, res["workflow"]["id"] + ".json")
            # 轻量备份：保留最近 5 个
            try:
                if os.path.isfile(p):
                    bdir = os.path.join(ws.CFG_DIR, "workflows", "_backups")
                    os.makedirs(bdir, exist_ok=True)
                    bk = os.path.join(bdir, "%s.%s.bak.json" % (res["workflow"]["id"], datetime.now().strftime("%Y%m%d_%H%M%S")))
                    shutil.copy2(p, bk)
                    olds = sorted([os.path.join(bdir, f) for f in os.listdir(bdir)], key=os.path.getmtime)
                    for x in olds[:-5]:
                        try:
                            os.remove(x)
                        except Exception:
                            pass
            except Exception:
                pass
        return res

    @router.post("/api/workflow/delete")
    async def workflow_delete(request: Request):
        body = await _json(request)
        return ws.delete_workflow(str(body.get("id") or ""))

    @router.post("/api/workflow/preview")
    async def workflow_preview(request: Request):
        body = await _json(request)
        wid = str(body.get("id") or "").strip()
        wf = body.get("workflow")
        slots = body.get("slots")
        item = None
        if wid:
            item, wf0 = ws.get_workflow(wid)
            if not item:
                return {"ok": False, "msg": "没有这个工作流 id"}
            if not isinstance(wf, dict) or not wf:
                wf = wf0
            if not isinstance(slots, list) or not slots:
                slots = item.get("slots") or []
        if isinstance(wf, str):
            import json
            try:
                wf = json.loads(wf)
            except Exception as e:
                return {"ok": False, "msg": "workflow JSON 解析失败：%s" % e}
        if not isinstance(wf, dict):
            return {"ok": False, "msg": "缺 workflow"}
        if not isinstance(slots, list):
            slots = ws.guess_slots(wf)
        return ws.resolve_workflow(wf, slots, body.get("values") or {})

    @router.post("/api/workflow/provider")
    async def workflow_provider(request: Request):
        body = await _json(request)
        return ws.save_asset_provider(body)

    # ---------------- 资产抽卡候选 ----------------
    @router.get("/api/asset/candidates")
    def asset_candidates_list(key: str = ""):
        ctx["ensure_loaded"]()
        st = ctx["state"]
        root = st.get("root") or ""
        data = st.get("data") or {}
        if not root:
            return {"ok": False, "msg": "没有当前剧集"}
        res = ac.list_candidates(root, data, key=key.strip() or None)
        res["root"] = root
        res["providers"] = ws.public_registry().get("image_providers") or []
        return res

    @router.post("/api/asset/candidates/upload")
    async def asset_candidates_upload(request: Request, key: str = "", name: str = "",
                                      source: str = "doubao", note: str = "", batch: str = ""):
        ctx["ensure_loaded"]()
        st = ctx["state"]
        root = st.get("root") or ""
        data = st.get("data") or {}
        if not root or not data:
            return {"ok": False, "msg": "当前没有已加载的剧集"}
        raw = await request.body()
        return ac.add_candidate(root, data, key, raw, name=name, source=source, note=note, batch=batch)

    @router.get("/api/asset/candidates/file")
    def asset_candidates_file(key: str = "", cid: str = ""):
        ctx["ensure_loaded"]()
        root = ctx["state"].get("root") or ""
        idx, ent, c = ac.find_candidate(root, key, cid)
        if not c:
            return JSONResponse({"ok": False, "msg": "没有这条候选"}, status_code=404)
        p = ac.candidate_path(root, c)
        if not os.path.isfile(p):
            return JSONResponse({"ok": False, "msg": "候选文件不存在"}, status_code=404)
        ext = os.path.splitext(p)[1].lower()
        mt = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}.get(ext.lstrip("."), "image/jpeg")
        return FileResponse(p, media_type=mt, headers={"Cache-Control": "no-store"})

    @router.post("/api/asset/candidates/pick")
    async def asset_candidates_pick(request: Request):
        body = await _json(request)
        key = str(body.get("key") or "").strip()
        cid = str(body.get("cid") or "").strip()
        if not key or not cid:
            return {"ok": False, "msg": "需要 key 和 cid"}
        render = ctx.get("render") or {}
        if render.get("running"):
            return {"ok": False, "msg": "渲染进行中，暂不能换主图"}
        ctx["ensure_loaded"]()
        st = ctx["state"]
        root = st.get("root") or ""
        data = st.get("data") or {}
        path = st.get("path") or ""
        if not path.lower().endswith(".json"):
            return {"ok": False, "msg": "当前分镜不是 JSON，不能写回主图"}
        if (os.sep + "backups" + os.sep) in path.lower():
            return {"ok": False, "msg": "当前绑定的是备份副本，请切回正式分镜"}
        idx, ent, c = ac.find_candidate(root, key, cid)
        if not c:
            return {"ok": False, "msg": "没有这条候选"}
        src = ac.candidate_path(root, c)
        if not os.path.isfile(src):
            return {"ok": False, "msg": "候选文件丢失"}
        assets_dir = os.path.join(root, "assets")
        os.makedirs(assets_dir, exist_ok=True)
        amap = data.setdefault("assets", {})
        old_fn = str(amap.get(key) or "")
        if key not in amap and key not in (data.get("assets_meta") or {}):
            return {"ok": False, "msg": "资产 %s 不在当前分镜 JSON 里" % key}
        cand_ext = os.path.splitext(src)[1].lower()
        if old_fn:
            new_fn = old_fn
        else:
            new_fn = key + cand_ext
        target = os.path.join(assets_dir, new_fn)
        # 备份旧主图
        bk = ""
        try:
            if os.path.isfile(target):
                bdir = os.path.join(root, ac.SUBDIR, "_backup", ac._safe_key(key))
                os.makedirs(bdir, exist_ok=True)
                bk = os.path.join(bdir, "%s.%s%s" % (os.path.splitext(new_fn)[0], datetime.now().strftime("%Y%m%d_%H%M%S"), os.path.splitext(new_fn)[1] or ".png"))
                shutil.copy2(target, bk)
        except Exception as e:
            return {"ok": False, "msg": "备份旧主图失败：%s" % e}
        try:
            old_ext = os.path.splitext(new_fn)[1].lower()
            if old_ext and old_ext != cand_ext:
                # 扩展名不同 → 转码到原主图格式，保持文件名/引用不变
                from PIL import Image
                with Image.open(src) as im:
                    if old_ext in (".jpg", ".jpeg"):
                        im.convert("RGB").save(target, "JPEG", quality=92)
                    else:
                        im.save(target, "PNG")
            else:
                shutil.copyfile(src, target)
        except Exception as e:
            return {"ok": False, "msg": "写入主图失败：%s" % e}
        amap[key] = new_fn
        data.setdefault("assets_meta", {})
        # 写回分镜 JSON（带备份）
        try:
            ctx["backup_json"](path)
            ctx["write_json"](path, data)
        except Exception as e:
            return {"ok": False, "msg": "主图已写盘但 JSON 保存失败：%s" % e}
        # 候选状态
        now = int(time.time())
        for x in ent.get("candidates") or []:
            x["picked"] = str(x.get("id")) == cid
            x["picked_at"] = now if x["picked"] else 0
        ac.save_index(root, idx)
        try:
            ctx["make_thumb"](target, key)
        except Exception:
            pass
        return {"ok": True, "msg": "已把候选 %s 设为 %s 的主图" % (cid, key), "key": key,
                "cid": cid, "main_file": new_fn, "backup": bk}

    @router.delete("/api/asset/candidates")
    def asset_candidates_delete(key: str = "", cid: str = ""):
        ctx["ensure_loaded"]()
        root = ctx["state"].get("root") or ""
        if not key or not cid:
            return {"ok": False, "msg": "需要 key 和 cid"}
        return ac.delete_candidate(root, key, cid)


    # ---------------- 本地出图：工作流运行 / 资产图写入候选池 ----------------
    @router.post("/api/workflow/run")
    async def workflow_run(request: Request):
        body = await _json(request)
        wid = str(body.get("id") or "").strip()
        item, wf = None, None
        if wid:
            item, wf = ws.get_workflow(wid)
            if not item:
                return {"ok": False, "msg": "没有这个工作流 id：%s" % wid}
        else:
            wf = body.get("workflow") or {}
        if not isinstance(wf, dict) or not wf:
            return {"ok": False, "msg": "缺工作流"}
        slots = body.get("slots") or (item or {}).get("slots") or ws.guess_slots(wf)
        res = ws.resolve_workflow(wf, slots, body.get("values") or {})
        if not res.get("ok"):
            return res
        if res.get("unresolved_placeholders"):
            return {"ok": False, "msg": "工作流还有未替换占位符", "unresolved": res["unresolved_placeholders"]}
        if wid == "qwen_image_2_1_edit":
            _inject_ref2(res["workflow"], str((body.get("values") or {}).get("ref_image_2") or ""))
        base = _local_base(body, wid)
        from core import local_power as _lp
        _ok, _why = _lp.acquire_comfy(base)
        if not _ok:
            return {"ok": False, "msg": "ComfyUI 未就绪且自动启动失败：%s" % _why}
        try:
            try:
                pid = _comfy_submit(base, res["workflow"])
            except Exception as e:
                return {"ok": False, "msg": str(e)}
            try:
                imgs, secs = _comfy_wait(base, pid, timeout=int(body.get("timeout") or 1800))
            except Exception as e:
                return {"ok": False, "msg": str(e), "prompt_id": pid}
            outdir = os.path.join(_wf_out_dir(), pid)
            os.makedirs(outdir, exist_ok=True)
            out = []
            for im in imgs:
                try:
                    p, raw = _comfy_fetch(base, im, outdir)
                except Exception as e:
                    out.append({"filename": im.get("filename"), "error": str(e)})
                    continue
                rel = os.path.relpath(p, _wf_out_dir()).replace(os.sep, "/")
                out.append({"filename": im.get("filename"), "node": im.get("node"), "bytes": len(raw),
                            "url": "/api/workflow/out?name=" + rel})
            return {"ok": True, "prompt_id": pid, "seconds": secs, "images": out}
        finally:
            _lp.release_comfy(base)

    @router.get("/api/workflow/out")
    def workflow_out(name: str = ""):
        base = os.path.abspath(_wf_out_dir())
        p = os.path.abspath(os.path.join(base, name.replace("/", os.sep)))
        if not p.startswith(base + os.sep) or not os.path.isfile(p):
            return JSONResponse({"ok": False, "msg": "文件不存在"}, status_code=404)
        ext = os.path.splitext(p)[1].lower()
        mt = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}.get(ext.lstrip("."), "application/octet-stream")
        return FileResponse(p, media_type=mt, headers={"Cache-Control": "no-store"})

    @router.post("/api/asset/local_gen")
    async def asset_local_gen(request: Request):
        """用本机 ComfyUI（Qwen-Image 2.1）给某个资产出图，结果直接进 资产抽卡候选池。
        body: {key, mode:'t2i'|'edit', prompt?, negative_prompt?, width, height, steps, cfg, seed, ref_key?, workflow_id?, base_url?, timeout?}"""
        body = await _json(request)
        ctx["ensure_loaded"]()
        st = ctx["state"]
        root = st.get("root") or ""
        data = st.get("data") or {}
        if not root or not data:
            return {"ok": False, "msg": "当前没有已加载的剧集"}
        if (ctx.get("render") or {}).get("running"):
            return {"ok": False, "msg": "渲染进行中，先停渲染再本地出图（显存冲突）"}
        key = str(body.get("key") or "").strip()
        meta = (data.get("assets_meta") or {}).get(key) or {}
        if not meta:
            return {"ok": False, "msg": "资产 %s 不在当前分镜 JSON 里" % (key or "?")}
        mode = "edit" if str(body.get("mode") or "") == "edit" else "t2i"
        wid = str(body.get("workflow_id") or ("qwen_image_2_1_edit" if mode == "edit" else "qwen_image_2_1_t2i"))
        item, wf = ws.get_workflow(wid)
        if not item or not wf:
            return {"ok": False, "msg": "工作流 %s 不存在" % wid}
        style = str((data.get("meta") or {}).get("style") or "真人写实")
        prompt = str(body.get("prompt") or "").strip() or build_asset_prompt(meta, style, mode)
        base = _local_base(body, wid)
        values = {"prompt": prompt,
                  "negative_prompt": str(body.get("negative_prompt") or ""),
                  "seed": int(body.get("seed") or (int(time.time()) % 2147483647)),
                  "steps": int(body.get("steps") or 8),
                  "cfg": float(body.get("cfg") if body.get("cfg") is not None else 1.0)}
        if mode == "edit":
            assets_dir = os.path.join(root, "assets")
            ref_file = os.path.join(assets_dir, str((data.get("assets") or {}).get(key) or ""))
            if not os.path.isfile(ref_file):
                return {"ok": False, "msg": "主图不存在，无法做编辑：%s" % ref_file}
            try:
                values["ref_image_1"] = _comfy_upload(base, ref_file, key + "_main.png")
            except Exception as e:
                return {"ok": False, "msg": str(e)}
            ref2 = str(body.get("ref_key") or "").strip()
            if ref2 and ref2 != key:
                f2 = os.path.join(assets_dir, str((data.get("assets") or {}).get(ref2) or ""))
                if os.path.isfile(f2):
                    try:
                        values["ref_image_2"] = _comfy_upload(base, f2, ref2 + "_ref2.png")
                    except Exception:
                        pass
            values["resolution"] = int(body.get("resolution") or 1024)
        else:
            values["width"] = int(body.get("width") or 1024)
            values["height"] = int(body.get("height") or 1024)
        res = ws.resolve_workflow(wf, item.get("slots") or ws.guess_slots(wf), values)
        if not res.get("ok"):
            return res
        if res.get("unresolved_placeholders"):
            return {"ok": False, "msg": "工作流有未替换占位符：%s" % str(res["unresolved_placeholders"])[:200]}
        if mode == "edit" and values.get("ref_image_2"):
            _inject_ref2(res["workflow"], values["ref_image_2"])
        from core import local_power as _lp
        _ok, _why = _lp.acquire_comfy(base)
        if not _ok:
            return {"ok": False, "msg": "ComfyUI 未就绪且自动启动失败：%s" % _why}
        t0 = time.time()
        try:
            try:
                pid = _comfy_submit(base, res["workflow"])
                imgs, _secs = _comfy_wait(base, pid, timeout=int(body.get("timeout") or 1800))
            except Exception as e:
                return {"ok": False, "msg": "本地出图失败：%s" % e}
            outdir = os.path.join(_wf_out_dir(), pid)
            os.makedirs(outdir, exist_ok=True)
            added = []
            for im in imgs:
                try:
                    _p, raw = _comfy_fetch(base, im, outdir, prefix=key)
                except Exception as e:
                    return {"ok": False, "msg": "取图失败：%s" % e, "prompt_id": pid}
                r = ac.add_candidate(root, data, key, raw, name=str(im.get("filename") or ""),
                                     source="local_qwen", note="本地 Qwen-Image 2.1 %s" % mode, batch=pid)
                if r.get("ok"):
                    added.append(r["candidate"]["id"])
            return {"ok": bool(added), "key": key, "mode": mode, "prompt": prompt, "prompt_id": pid,
                    "seconds": round(time.time() - t0, 1), "added": added,
                    "msg": ("已生成 %d 张候选，去「资产抽卡」对比选主图" % len(added)) if added else "没有拿到图片"}
        finally:
            _lp.release_comfy(base)


    # ---------------- 一键批量出图（占位灰图 → 本机出图 → 自动设为主图） ----------------
    @router.post("/api/asset/local_gen_batch")
    async def asset_local_gen_batch(request: Request):
        body = await _json(request)
        ctx["ensure_loaded"]()
        st = ctx["state"]
        root = st.get("root") or ""
        data = st.get("data") or {}
        path = st.get("path") or ""
        if not root or not data:
            return {"ok": False, "msg": "当前没有已加载的剧集"}
        if not path.lower().endswith(".json"):
            return {"ok": False, "msg": "当前分镜不是 JSON，不能批量出图"}
        if (ctx.get("render") or {}).get("running"):
            return {"ok": False, "msg": "渲染进行中，先停渲染再批量出图"}
        if _BATCH.get("running"):
            return {"ok": False, "msg": "已有批量出图任务在跑（%d/%d）" % (_BATCH.get("done", 0), _BATCH.get("total", 0))}
        mode = "edit" if str(body.get("mode") or "") == "edit" else "t2i"
        amap = data.get("assets") or {}
        keys_arg = body.get("keys")
        keys = [str(k) for k in keys_arg] if isinstance(keys_arg, list) and keys_arg else list(amap.keys())
        keys = [k for k in keys if k in amap]
        skip_done = body.get("skip_done")
        skip_done = True if skip_done is None else bool(skip_done)
        if skip_done and mode == "t2i":
            keys = [k for k in keys if _is_placeholder_file(os.path.join(root, "assets", str(amap.get(k) or "")))]
        if not keys:
            return {"ok": False, "msg": "没有需要出图的资产（主图都已是真图；要全部重出传 skip_done=false 或指定 keys）"}
        job = {"id": time.strftime("bt%m%d-%H%M%S"), "running": True, "total": len(keys), "done": 0, "ok": 0,
               "failed": 0, "current": "", "current_idx": 0, "keys": keys, "done_keys": [], "failed_keys": [],
               "errors": [], "log": [], "started": time.time(), "finished": 0, "cancel": False,
               "mode": mode, "root": root}
        _BATCH.clear()
        _BATCH.update(job)
        threading.Thread(target=_batch_worker, args=(ctx, _BATCH, body, data, path), daemon=True).start()
        return {"ok": True, "job": _batch_pub(), "msg": "已开始批量出图：%d 张（期间切剧集不会串写；点「取消」可中止）" % len(keys)}

    @router.get("/api/asset/local_gen_batch/status")
    def asset_local_gen_batch_status():
        return {"ok": True, "job": _batch_pub()}

    @router.post("/api/asset/local_gen_batch/cancel")
    async def asset_local_gen_batch_cancel(request: Request):
        if not _BATCH.get("running"):
            return {"ok": False, "msg": "没有在跑的批量出图任务"}
        _BATCH["cancel"] = True
        return {"ok": True, "msg": "已请求取消（当前这张出完就停）"}

    return router

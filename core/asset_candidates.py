# -*- coding: utf-8 -*-
"""资产抽卡候选池（豆包手动出图 → 多候选对比 → 选主图）

目录放在剧集根下的 asset_candidates/（不属于 assets/、不进分镜包 zip）：
  asset_candidates/index.json
  asset_candidates/<key>/<cid>.<ext>
  asset_candidates/_backup/<key>/<旧主图>.<时间>.<ext>   （选主图前自动备份旧图）

- 只增删候选，不动分镜正文与 refs；选主图就是把候选覆盖到资产主文件并刷新缩略图。
- 预留的本地模型（Qwen2.1 等）以后自动出图时同样把结果写进这个候选池即可复用对比/选主。
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
import string
import time
import urllib.parse
from datetime import datetime

MAX_BYTES = 40 * 1024 * 1024
SUBDIR = "asset_candidates"


def _safe_key(key):
    s = re.sub(r'[\\/:*?"<>|\s]+', "_", str(key or "").strip())
    return s[:40] or "asset"


def _sniff_ext(raw, name=""):
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if raw[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    e = os.path.splitext(os.path.basename(str(name or "")))[1].lower()
    return ".jpg" if e == ".jpeg" else (e if e in (".png", ".jpg", ".webp") else "")


def _img_size(path):
    try:
        from PIL import Image
        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:
        return 0, 0


def _index_path(root):
    return os.path.join(root, SUBDIR, "index.json")


def load_index(root):
    p = _index_path(root)
    try:
        with open(p, encoding="utf-8") as f:
            idx = json.load(f) or {}
    except Exception:
        idx = {}
    if not isinstance(idx, dict):
        idx = {}
    idx.setdefault("version", 1)
    if not isinstance(idx.get("items"), dict):
        idx["items"] = {}
    return idx


def save_index(root, idx):
    p = _index_path(root)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def _new_cid():
    rnd = "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(4))
    return "c" + datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + rnd


def _key_entry(idx, key, create=False):
    items = idx.setdefault("items", {})
    it = items.get(key)
    if it is None and create:
        it = {"key": key, "candidates": []}
        items[key] = it
    if it is not None:
        it.setdefault("candidates", [])
    return it


def add_candidate(root, data, key, raw, name="", source="doubao", note="", batch=""):
    key = str(key or "").strip()
    if not key:
        return {"ok": False, "msg": "缺资产 key（如 图片1）"}
    known = set((data.get("assets") or {}).keys()) | set((data.get("assets_meta") or {}).keys() if isinstance(data.get("assets_meta"), dict) else [])
    if key not in known:
        return {"ok": False, "msg": "资产 %s 不存在；新资产请先用资产库登记，再加候选" % key}
    if not raw:
        return {"ok": False, "msg": "空文件"}
    if len(raw) > MAX_BYTES:
        return {"ok": False, "msg": "单张图超过 40MB"}
    ext = _sniff_ext(raw, name)
    if not ext:
        return {"ok": False, "msg": "认不出图片格式，只收 PNG / JPG / WEBP"}
    cid = _new_cid()
    rel_dir = os.path.join(SUBDIR, _safe_key(key))
    abs_dir = os.path.join(root, rel_dir)
    os.makedirs(abs_dir, exist_ok=True)
    rel = os.path.join(rel_dir, cid + ext)
    abs_p = os.path.join(root, rel)
    with open(abs_p, "wb") as f:
        f.write(raw)
    w, h = _img_size(abs_p)
    if w <= 0 or h <= 0:
        try:
            os.remove(abs_p)
        except Exception:
            pass
        return {"ok": False, "msg": "写入的文件不是有效图片"}
    idx = load_index(root)
    ent = _key_entry(idx, key, create=True)
    item = {
        "id": cid, "file": rel.replace("\\", "/"),
        "added": int(time.time()), "added_str": datetime.now().strftime("%m-%d %H:%M:%S"),
        "source": str(source or "doubao").strip()[:24],
        "note": str(note or "").strip()[:200],
        "batch": str(batch or "").strip()[:40],
        "sha1": hashlib.sha1(raw).hexdigest(),
        "bytes": len(raw), "w": w, "h": h, "picked": False, "picked_at": 0,
    }
    ent["candidates"].append(item)
    save_index(root, idx)
    item_out = dict(item)
    item_out["url"] = "/api/asset/candidates/file?key=%s&cid=%s&t=%d" % (urllib.parse.quote(key), cid, int(time.time()))
    item_out["exists"] = True
    return {"ok": True, "msg": "候选已加入 %s（%s）" % (key, cid), "key": key, "candidate": item_out,
            "total": len(ent["candidates"])}


def list_candidates(root, data, key=None):
    idx = load_index(root)
    keys = [str(key)] if key else list(idx.get("items", {}).keys())
    out = {}
    for k in keys:
        ent = (idx.get("items") or {}).get(k) or {"key": k, "candidates": []}
        cl = []
        for c in ent.get("candidates", []):
            d = dict(c)
            p = os.path.join(root, str(c.get("file") or "").replace("/", os.sep))
            d["exists"] = os.path.isfile(p)
            d["url"] = "/api/asset/candidates/file?key=%s&cid=%s&t=%s" % (urllib.parse.quote(k), c.get("id"), c.get("added") or 0)
            cl.append(d)
        main_file = (data.get("assets") or {}).get(k) if isinstance(data, dict) else ""
        meta = {}
        if isinstance(data, dict) and isinstance(data.get("assets_meta"), dict):
            meta = data["assets_meta"].get(k) or {}
        out[k] = {
            "key": k, "asset_name": (meta.get("name") or k), "type": meta.get("type") or "other",
            "desc": meta.get("desc") or "", "main_file": main_file or "",
            "candidates": cl, "count": len(cl),
            "picked_id": next((c.get("id") for c in cl if c.get("picked")), ""),
        }
    return {"ok": True, "items": out}


def find_candidate(root, key, cid):
    idx = load_index(root)
    ent = (idx.get("items") or {}).get(key) or {}
    for c in ent.get("candidates") or []:
        if str(c.get("id")) == str(cid):
            return idx, ent, c
    return idx, ent, None


def candidate_path(root, c):
    return os.path.join(root, str(c.get("file") or "").replace("/", os.sep))


def delete_candidate(root, key, cid):
    idx = load_index(root)
    ent = (idx.get("items") or {}).get(key)
    if not ent:
        return {"ok": False, "msg": "该资产没有候选"}
    hit = next((c for c in ent.get("candidates") or [] if str(c.get("id")) == str(cid)), None)
    if not hit:
        return {"ok": False, "msg": "没有这条候选"}
    p = candidate_path(root, hit)
    try:
        if os.path.isfile(p):
            os.remove(p)
    except Exception as e:
        return {"ok": False, "msg": "删文件失败：%s" % e}
    ent["candidates"] = [c for c in ent["candidates"] if str(c.get("id")) != str(cid)]
    if not ent["candidates"]:
        idx.get("items", {}).pop(key, None)
    save_index(root, idx)
    return {"ok": True, "msg": "已删除候选 %s" % cid, "left": len((idx.get("items") or {}).get(key, {}).get("candidates") or [])}

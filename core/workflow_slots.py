# -*- coding: utf-8 -*-
"""ComfyUI 工作流槽位注册表（本地）

借「字字动画」的机制：一个工作流不是写死在代码里，而是
  API 格式 workflow JSON + slots（节点 id / 输入名 → 语义槽位，如 prompt、ref_image_1、seed…）
注册后调用方只填语义值，由这里回填成可提交给 ComfyUI /prompt 的工作流。

同时预留资产图供应商位：
  - doubao_manual：豆包生图（人工在豆包出图 → 工坊抽卡上传候选 → 选主图）
  - local_qwen_image：未来本地 Qwen2.1 / Qwen-Image 系列（ComfyUI），现在 enabled=false，
    只需装好权重、填模型名、在工作流槽位里绑定后打开 enabled。
"""
from __future__ import annotations

import copy
import json
import os
import re

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG_DIR = os.path.join(HERE, "config")
REG_PATH = os.path.join(CFG_DIR, "studio_workflows.json")  # 工坊自己的槽位注册表，不碰旧 workflow_registry.json
WF_DIR = os.path.join(CFG_DIR, "workflows")

SLOT_HINTS = {
    "prompt": "正向提示词文本",
    "negative_prompt": "负向提示词文本",
    "ref_image_1": "参考图1（LoadImage 文件名）",
    "ref_image_2": "参考图2",
    "ref_image_3": "参考图3",
    "ref_image_4": "参考图4",
    "ref_image_5": "参考图5",
    "ref_image_6": "参考图6",
    "init_image": "底图/输入图",
    "first_frame": "视频首帧图",
    "last_frame": "视频尾帧图",
    "image": "单图输入",
    "seed": "随机种子（整数）",
    "steps": "采样步数（整数）",
    "cfg": "CFG（浮点）",
    "width": "宽度（整数）",
    "height": "高度（整数）",
    "duration": "时长秒（浮点，如节点接受秒）",
    "frames": "帧数（整数）",
    "fps": "帧率（整数）",
    "audio": "音频文件/路径",
    "unet": "底模文件名（UNETLoader）",
    "clip": "文本编码器文件名（CLIPLoader）",
    "vae": "VAE 文件名（VAELoader）",
    "lora": "LoRA 文件名/选择器",
}

DEFAULT_REGISTRY = {
    "version": 1,
    "_note": "本地工作流槽位注册表。workflow 为 ComfyUI API 格式 JSON；slots 把「节点 id + 输入名」绑定成语义槽位。管理界面：工作台侧栏「🧰 工坊 → 工作流槽位」。",
    "assets": {
        "image": [
            {"id": "doubao_manual", "name": "豆包生图（手动导入候选）", "kind": "manual",
             "enabled": True, "base_url": "", "workflow_id": "",
             "note": "在豆包出图 → 工坊「资产抽卡」上传多张候选 → 对比选主图写回资产库。不调用任何线上 API。"},
            {"id": "local_qwen_image", "name": "本地 Qwen 生图（预留位，未启用）", "kind": "comfyui",
             "enabled": False, "base_url": "http://127.0.0.1:8188", "workflow_id": "qwen_image_2_1_t2i",
             "note": "预留：部署 Qwen2.1 / Qwen-Image 系列本地模型后，填好工作流模型文件名与槽位绑定，再把 enabled 改 true 即可接上；数据结构和抽卡流程不变。"},
        ]
    },
    "workflows": [],
}

TEMPLATE_T2I = {
    "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "__QWEN_IMAGE_UNET__", "weight_dtype": "default"}},
    "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "__QWEN_CLIP__", "type": "qwen_image"}},
    "3": {"class_type": "VAELoader", "inputs": {"vae_name": "__QWEN_IMAGE_VAE__"}},
    "4": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
    "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
    "6": {"class_type": "EmptySD3LatentImage", "inputs": {"width": 1328, "height": 1328, "batch_size": 1}},
    "7": {"class_type": "KSampler", "inputs": {"seed": 0, "steps": 30, "cfg": 4.0,
                                               "sampler_name": "euler", "scheduler": "simple",
                                               "denoise": 1.0, "model": ["1", 0], "positive": ["4", 0],
                                               "negative": ["5", 0], "latent_image": ["6", 0]}},
    "8": {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["3", 0]}},
    "9": {"class_type": "SaveImage", "inputs": {"images": ["8", 0], "filename_prefix": "qwen_image"}},
}
TEMPLATE_T2I_SLOTS = [
    {"slot": "prompt", "node": "4", "input": "text", "label": "正向提示词"},
    {"slot": "negative_prompt", "node": "5", "input": "text", "label": "负向提示词"},
    {"slot": "width", "node": "6", "input": "width", "label": "宽"},
    {"slot": "height", "node": "6", "input": "height", "label": "高"},
    {"slot": "seed", "node": "7", "input": "seed", "label": "种子"},
    {"slot": "steps", "node": "7", "input": "steps", "label": "步数"},
    {"slot": "cfg", "node": "7", "input": "cfg", "label": "CFG"},
    {"slot": "unet", "node": "1", "input": "unet_name", "label": "底模"},
    {"slot": "clip", "node": "2", "input": "clip_name", "label": "文本编码器"},
    {"slot": "vae", "node": "3", "input": "vae_name", "label": "VAE"},
]

TEMPLATE_EDIT = {
    "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "__QWEN_EDIT_UNET__", "weight_dtype": "default"}},
    "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "__QWEN_EDIT_CLIP__", "type": "qwen_image"}},
    "3": {"class_type": "VAELoader", "inputs": {"vae_name": "__QWEN_IMAGE_VAE__"}},
    "4": {"class_type": "LoadImage", "inputs": {"image": "__REF_IMAGE_1__"}},
    "5": {"class_type": "TextEncodeQwenImageEditPlus",
          "inputs": {"prompt": "", "clip": ["2", 0], "vae": ["3", 0], "image1": ["4", 0]}},
    "6": {"class_type": "EmptySD3LatentImage", "inputs": {"width": 1328, "height": 1328, "batch_size": 1}},
    "7": {"class_type": "KSampler", "inputs": {"seed": 0, "steps": 30, "cfg": 4.0,
                                               "sampler_name": "euler", "scheduler": "simple",
                                               "denoise": 1.0, "model": ["1", 0], "positive": ["5", 0],
                                               "negative": ["5", 0], "latent_image": ["6", 0]}},
    "8": {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["3", 0]}},
    "9": {"class_type": "SaveImage", "inputs": {"images": ["8", 0], "filename_prefix": "qwen_image_edit"}},
}
TEMPLATE_EDIT_SLOTS = [
    {"slot": "prompt", "node": "5", "input": "prompt", "label": "编辑指令/正向提示词"},
    {"slot": "ref_image_1", "node": "4", "input": "image", "label": "参考图1"},
    {"slot": "width", "node": "6", "input": "width", "label": "宽"},
    {"slot": "height", "node": "6", "input": "height", "label": "高"},
    {"slot": "seed", "node": "7", "input": "seed", "label": "种子"},
    {"slot": "steps", "node": "7", "input": "steps", "label": "步数"},
    {"slot": "cfg", "node": "7", "input": "cfg", "label": "CFG"},
    {"slot": "unet", "node": "1", "input": "unet_name", "label": "编辑底模"},
    {"slot": "clip", "node": "2", "input": "clip_name", "label": "文本编码器"},
    {"slot": "vae", "node": "3", "input": "vae_name", "label": "VAE"},
]

DEFAULT_WORKFLOWS = [
    {
        "id": "qwen_image_2_1_t2i", "name": "Qwen-Image 2.1 文生图（预留模板）",
        "media": "image", "enabled": False, "reserved": True,
        "workflow_file": "workflows/qwen_image_2_1_t2i.json",
        "note": "预留位：先在 ComfyUI 装好 Qwen2.1 / Qwen-Image 模型与对应自定义节点；把 __QWEN_IMAGE_UNET__ 等占位换成本机真实文件名（或用你自己导出的 API 工作流整份替换），预览通了再把 enabled 改 true。",
        "slots": TEMPLATE_T2I_SLOTS,
    },
    {
        "id": "qwen_image_2_1_edit", "name": "Qwen-Image 2.1 图生图/编辑（预留模板）",
        "media": "image", "enabled": False, "reserved": True,
        "workflow_file": "workflows/qwen_image_2_1_edit.json",
        "note": "预留位：参考图喂到 ref_image_1；具体节点名（TextEncodeQwenImageEditPlus 等）以你安装的 Qwen 工作流为准，可整份替换后重新绑定槽位。",
        "slots": TEMPLATE_EDIT_SLOTS,
    },
]


def _ensure():
    os.makedirs(WF_DIR, exist_ok=True)
    if not os.path.isfile(REG_PATH):
        reg = copy.deepcopy(DEFAULT_REGISTRY)
        for wf in DEFAULT_WORKFLOWS:
            p = os.path.join(CFG_DIR, wf["workflow_file"].replace("/", os.sep))
            os.makedirs(os.path.dirname(p), exist_ok=True)
            if not os.path.isfile(p):
                tpl = TEMPLATE_T2I if wf["id"].endswith("_t2i") else TEMPLATE_EDIT
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(tpl, f, ensure_ascii=False, indent=1)
            reg["workflows"].append(wf)
        _write_registry(reg)
    else:
        # 补齐未来新增的默认保留项（不覆盖用户已改同 id 的条目）
        try:
            reg = load_registry()
            ids = {w.get("id") for w in reg.get("workflows") or []}
            changed = False
            for wf in DEFAULT_WORKFLOWS:
                if wf["id"] in ids:
                    continue
                p = os.path.join(CFG_DIR, wf["workflow_file"].replace("/", os.sep))
                os.makedirs(os.path.dirname(p), exist_ok=True)
                if not os.path.isfile(p):
                    tpl = TEMPLATE_T2I if wf["id"].endswith("_t2i") else TEMPLATE_EDIT
                    with open(p, "w", encoding="utf-8") as f:
                        json.dump(tpl, f, ensure_ascii=False, indent=1)
                reg.setdefault("workflows", []).append(copy.deepcopy(wf))
                changed = True
            if changed:
                _write_registry(reg)
        except Exception:
            pass


def _write_registry(reg):
    os.makedirs(CFG_DIR, exist_ok=True)
    tmp = REG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(reg, f, ensure_ascii=False, indent=1)
    os.replace(tmp, REG_PATH)


def load_registry():
    _ensure()
    try:
        with open(REG_PATH, encoding="utf-8") as f:
            reg = json.load(f) or {}
    except Exception:
        reg = copy.deepcopy(DEFAULT_REGISTRY)
    reg.setdefault("version", 1)
    reg.setdefault("assets", {}).setdefault("image", [])
    reg.setdefault("workflows", [])
    return reg


def _wf_path(item):
    rel = str(item.get("workflow_file") or "")
    if not rel:
        rel = "workflows/%s.json" % item.get("id", "workflow")
    if os.path.isabs(rel):
        return rel
    return os.path.join(CFG_DIR, rel.replace("/", os.sep))


def read_workflow(item):
    p = _wf_path(item)
    if not os.path.isfile(p):
        return {}
    with open(p, encoding="utf-8") as f:
        d = json.load(f)
    if isinstance(d, dict) and "prompt" in d and isinstance(d["prompt"], dict) and "nodes" not in d:
        d = d["prompt"]
    return d if isinstance(d, dict) else {}


def get_workflow(ident):
    """ident 可以是 id，也可以是 registry 条目。返回 (item, workflow_dict)。"""
    reg = load_registry()
    if isinstance(ident, dict):
        item = ident
    else:
        item = next((w for w in reg.get("workflows") or [] if w.get("id") == ident), None)
        if not item:
            return None, None
    return item, read_workflow(item)


def validate_slots(workflow, slots):
    errors = []
    if not isinstance(workflow, dict) or not workflow:
        return False, ["工作流为空或不是 ComfyUI API 格式（应为 {node_id: {class_type, inputs}}）"]
    if not isinstance(slots, list) or not slots:
        return False, ["slots 为空：至少绑定 prompt 槽位"]
    for i, b in enumerate(slots):
        if not isinstance(b, dict):
            errors.append("slots[%d] 不是对象" % i)
            continue
        node, inp = str(b.get("node") or ""), str(b.get("input") or "")
        slot = str(b.get("slot") or "").strip()
        if not slot:
            errors.append("slots[%d] 缺 slot 名" % i)
        if node not in workflow:
            errors.append("slots[%d] 节点 %r 不在工作流里" % (i, node))
            continue
        ins = (workflow.get(node) or {}).get("inputs")
        if not isinstance(ins, dict) or inp not in ins:
            errors.append("slots[%d] 节点 %s 没有输入项 %r" % (i, node, inp))
    return (len(errors) == 0), errors


def guess_slots(workflow):
    """按常见 ComfyUI 节点自动猜槽位（只是建议，保存前让用户改）。"""
    out = []
    img_n = 0
    txt_n = 0
    for nid, node in (workflow or {}).items():
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "")
        ins = node.get("inputs") or {}
        if not isinstance(ins, dict):
            continue
        ct_l = ct.lower()
        if "loadimage" in ct_l and "image" in ins:
            img_n += 1
            out.append({"slot": "ref_image_%d" % img_n if img_n <= 6 else "image",
                        "node": nid, "input": "image", "label": "参考图%d" % img_n})
            continue
        if ("textencode" in ct_l or ct in ("CR Text", "Text Multiline")) and ("text" in ins or "prompt" in ins):
            key = "text" if "text" in ins else "prompt"
            if "qwenimageedit" in ct_l:
                slot = "prompt"
            else:
                txt_n += 1
                slot = "prompt" if txt_n == 1 else ("negative_prompt" if txt_n == 2 else "prompt")
            out.append({"slot": slot, "node": nid, "input": key, "label": "文本节点"})
            continue
        if "unetloader" in ct_l and "unet_name" in ins:
            out.append({"slot": "unet", "node": nid, "input": "unet_name", "label": "底模"})
        elif "cliploader" in ct_l or ("clip_name" in ins and "clip" in ct_l):
            out.append({"slot": "clip", "node": nid, "input": "clip_name", "label": "文本编码器"})
        elif "vaeloader" in ct_l and "vae_name" in ins:
            out.append({"slot": "vae", "node": nid, "input": "vae_name", "label": "VAE"})
        elif "ksampler" in ct_l or "samplercustom" in ct_l:
            if "seed" in ins:
                out.append({"slot": "seed", "node": nid, "input": "seed", "label": "种子"})
            if "noise_seed" in ins:
                out.append({"slot": "seed", "node": nid, "input": "noise_seed", "label": "种子"})
            if "steps" in ins:
                out.append({"slot": "steps", "node": nid, "input": "steps", "label": "步数"})
            if "cfg" in ins:
                out.append({"slot": "cfg", "node": nid, "input": "cfg", "label": "CFG"})
        elif "emptylatent" in ct_l or "emptysd3latent" in ct_l:
            if "width" in ins:
                out.append({"slot": "width", "node": nid, "input": "width", "label": "宽"})
            if "height" in ins:
                out.append({"slot": "height", "node": nid, "input": "height", "label": "高"})
        elif "resolution" in ct_l and "aspect_ratio" in ins:
            out.append({"slot": "custom", "node": nid, "input": "aspect_ratio", "label": "比例"})
    return out


def _coerce(original, value):
    if isinstance(original, int) and not isinstance(original, bool):
        try:
            return int(float(value))
        except Exception:
            return value
    if isinstance(original, float):
        try:
            return float(value)
        except Exception:
            return value
    if isinstance(original, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if isinstance(value, (dict, list)):
        return value
    return str(value)


def resolve_workflow(workflow, slots, values):
    """按槽位绑定回填工作流（深拷贝原工作流，不改入参）。"""
    if not isinstance(workflow, dict) or not workflow:
        return {"ok": False, "msg": "工作流为空", "errors": ["工作流为空"]}
    ok, errs = validate_slots(workflow, slots)
    if not ok:
        return {"ok": False, "msg": "槽位绑定有误", "errors": errs}
    wf = copy.deepcopy(workflow)
    values = values if isinstance(values, dict) else {}
    applied, missing, warnings = [], [], []
    used = set()
    for b in slots:
        slot, node, inp = b.get("slot"), str(b.get("node")), b.get("input")
        if slot not in values or values[slot] is None or values[slot] == "":
            missing.append(slot)
            continue
        val = values[slot]
        orig = (wf[node].get("inputs") or {}).get(inp)
        # 输入是 link 数组（如 ["4",0]）时只允许在明确槽位里替换成数字/字符串前检查
        if isinstance(orig, list):
            warnings.append("槽位 %s -> 节点 %s.%s 原值是连线 %r，已按标量覆盖（确认该输入确实接受固定值）"
                            % (slot, node, inp, orig))
        wf[node].setdefault("inputs", {})[inp] = _coerce(orig, val)
        applied.append({"slot": slot, "node": node, "input": inp, "value": wf[node]["inputs"][inp]})
        used.add(slot)
    unused = [k for k in values if k not in used]
    return {"ok": True, "workflow": wf, "applied": applied,
            "missing_slots": sorted(set(missing)), "unused_values": unused,
            "warnings": warnings,
            "unresolved_placeholders": _find_placeholders(wf)}


def _find_placeholders(wf):
    hits = []
    for nid, node in (wf or {}).items():
        for k, v in ((node or {}).get("inputs") or {}).items():
            if isinstance(v, str) and re.match(r"^__[A-Z0-9_]+__$", v):
                hits.append({"node": nid, "input": k, "value": v})
    return hits


def save_workflow(payload):
    """新建/更新一条工作流。payload: {id?, name, media, enabled?, reserved?, note?, workflow?, slots?, workflow_file?}"""
    payload = payload or {}
    reg = load_registry()
    wid = re.sub(r"[^a-zA-Z0-9_\-]+", "_", str(payload.get("id") or "").strip()).strip("_")
    if not wid:
        wid = "wf_%d" % int(__import__("time").time())
    if len(wid) > 48:
        return {"ok": False, "msg": "id 太长（≤48 字符）"}
    items = reg["workflows"]
    idx = next((i for i, w in enumerate(items) if w.get("id") == wid), None)
    cur = copy.deepcopy(items[idx]) if idx is not None else {}
    wf_payload = payload.get("workflow")
    if isinstance(wf_payload, str):
        try:
            wf_payload = json.loads(wf_payload)
        except Exception as e:
            return {"ok": False, "msg": "workflow JSON 解析失败：%s" % e}
    wf = wf_payload if isinstance(wf_payload, dict) and wf_payload else read_workflow(cur) if cur else {}
    slots = payload.get("slots") if isinstance(payload.get("slots"), list) else cur.get("slots") or []
    if payload.get("auto_slots") and wf:
        slots = guess_slots(wf)
    ok, errs = validate_slots(wf, slots)
    if not ok:
        return {"ok": False, "msg": "校验失败：" + "；".join(errs[:6]), "errors": errs}
    media = payload.get("media") or cur.get("media") or "image"
    if media not in ("image", "video", "audio"):
        return {"ok": False, "msg": "media 只能是 image / video / audio"}
    rel = "workflows/%s.json" % wid
    os.makedirs(WF_DIR, exist_ok=True)
    with open(os.path.join(CFG_DIR, rel.replace("/", os.sep)), "w", encoding="utf-8") as f:
        json.dump(wf, f, ensure_ascii=False, indent=1)
    entry = {
        "id": wid,
        "name": str(payload.get("name") or cur.get("name") or wid)[:80],
        "media": media,
        "enabled": bool(payload.get("enabled")) if "enabled" in payload else bool(cur.get("enabled", False)),
        "reserved": bool(payload.get("reserved", cur.get("reserved", False))),
        "note": str(payload.get("note", cur.get("note", "")))[:500],
        "workflow_file": rel,
        "slots": slots,
        "base_url": str(payload.get("base_url", cur.get("base_url", "")) or "")[:120],
        "updated_time": int(__import__("time").time()),
    }
    # 顺带记住未解析占位（提醒启用前填）
    entry["unresolved_placeholders"] = _find_placeholders(wf)
    if idx is None:
        items.append(entry)
    else:
        items[idx] = entry
    # 供应商指向的工作流若刚被编辑，保留引用
    _write_registry(reg)
    return {"ok": True, "msg": "已保存工作流 %s" % wid, "workflow": entry}


def delete_workflow(wid):
    reg = load_registry()
    before = len(reg.get("workflows") or [])
    reg["workflows"] = [w for w in reg.get("workflows") or [] if w.get("id") != wid]
    if len(reg["workflows"]) == before:
        return {"ok": False, "msg": "没有这个工作流"}
    _write_registry(reg)
    p = os.path.join(CFG_DIR, "workflows", "%s.json" % wid)
    if os.path.isfile(p):
        try:
            os.remove(p)
        except Exception:
            pass
    return {"ok": True, "msg": "已删除工作流 %s" % wid}


def save_asset_provider(payload):
    """更新资产图供应商配置（doubao_manual / local_qwen_image 等的 enabled、workflow_id、base_url）。"""
    payload = payload or {}
    pid = str(payload.get("id") or "").strip()
    if not pid:
        return {"ok": False, "msg": "缺 id"}
    reg = load_registry()
    arr = reg.setdefault("assets", {}).setdefault("image", [])
    for it in arr:
        if it.get("id") == pid:
            for k in ("enabled", "workflow_id", "base_url", "name", "note"):
                if k in payload:
                    it[k] = payload[k]
            if "enabled" in payload:
                it["enabled"] = bool(payload["enabled"])
            _write_registry(reg)
            return {"ok": True, "msg": "供应商 %s 已更新" % pid, "provider": it}
    return {"ok": False, "msg": "找不到供应商 %s" % pid}


def public_registry():
    """接口返回：不把整份 workflow 塞进列表（每项带 slot 摘要与状态）。"""
    reg = load_registry()
    out = []
    for w in reg.get("workflows") or []:
        wf = read_workflow(w)
        out.append({
            "id": w.get("id"), "name": w.get("name"), "media": w.get("media"),
            "enabled": bool(w.get("enabled")), "reserved": bool(w.get("reserved")),
            "note": w.get("note") or "", "slots": w.get("slots") or [],
            "node_count": len(wf), "class_types": sorted({str(v.get("class_type")) for v in wf.values() if isinstance(v, dict)}),
            "unresolved_placeholders": w.get("unresolved_placeholders") or _find_placeholders(wf),
            "updated_time": w.get("updated_time"),
        })
    return {"ok": True, "registry_path": REG_PATH, "workflows_dir": WF_DIR,
            "assets": reg.get("assets") or {"image": []},
            "image_providers": (reg.get("assets") or {}).get("image") or [],
            "workflows": out, "slot_hints": SLOT_HINTS}

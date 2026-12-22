# -*- coding: utf-8 -*-
"""剪映草稿导出（本地，个人工作流用）

把工作台当前剧集的分镜 JSON + 成片/资产图 + 台词时间，落成一个剪映专业版可打开的草稿目录：
  <draft_root>/<draft_name>/draft_content.json 等

设计要点：
- 视频轨：每幕一条（成片 mp4 优先；缺成片时退回该幕参考资产图或占位图，不跳过、不空窗）。
- 文本轨：按 dialogue 的 t0/t1（相对本幕）逐句拆字幕；同轨不重叠（重叠自动分轨）。
- 画面时长以实际媒体时长为准顺序累加，字幕时间按同一游标落位，避免某幕视频短一点导致全片错位。
- 不依赖字字动画的 .pyd；草稿结构参考公开的剪映 draft_content 字段自建。
"""
from __future__ import annotations

import copy
import json
import os
import re
import shutil
import time
import uuid
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG_PATH = os.path.join(HERE, "config", "jianying.json")

DEFAULT_CFG = {
    "draft_root": os.path.join(os.path.expanduser("~"), "JianyingPro Drafts"),
    "root_meta_file": os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
                                   "JianyingPro", "User Data", "Projects",
                                   "com.lveditor.draft", "root_meta_info.json"),
    "name_template": "{ep}_剪映_{mmdd}_{hhmm}",
    "include_speaker": False,
    "auto_register": True,
}

US = 1000000  # 1s = 1,000,000 微秒（剪映时间单位）


def load_cfg():
    cfg = dict(DEFAULT_CFG)
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            raw = json.load(f) or {}
        for k, v in raw.items():
            if k in cfg and v is not None and v != "":
                cfg[k] = v
    except Exception:
        pass
    return cfg


def save_cfg(patch):
    cfg = load_cfg()
    for k in DEFAULT_CFG:
        if k in patch and patch[k] not in (None, ""):
            cfg[k] = patch[k]
    os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
    with open(CFG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    return cfg


# ---------------- 基础小工具 ----------------
def _uid():
    return str(uuid.uuid4())


def _tc_sec(v, default=0.0):
    """宽容时间码 → 秒：'00:05.000' / '1:05.5' / 5 / '5s'。"""
    if v is None:
        return default
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    s = str(v).strip().replace("：", ":").replace("，", ",").replace("。", ".")
    s = re.sub(r"(秒|sec|s)$", "", s, flags=re.I).strip().replace(",", ".")
    try:
        if ":" in s:
            parts = [float(x) for x in s.split(":") if x != ""]
            if len(parts) == 2:
                return parts[0] * 60 + parts[1]
            if len(parts) == 3:
                return parts[0] * 3600 + parts[1] * 60 + parts[2]
            return default
        return float(s)
    except Exception:
        return default


def _probe_media(path):
    """返回 (w,h,dur_sec,fps)；失败返回 None。cv2 对中文路径用 fromfile/VideoCapture 不可靠时不报错。"""
    try:
        import cv2
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            return None
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
        frames = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        cap.release()
        dur = (frames / fps) if fps > 0 and frames > 0 else 0.0
        return w, h, dur, fps
    except Exception:
        return None


def _probe_image(path):
    try:
        from PIL import Image
        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:
        try:
            import cv2
            import numpy as np
            raw = np.fromfile(path, dtype=np.uint8)
            im = cv2.imdecode(raw, cv2.IMREAD_COLOR)
            if im is not None:
                return int(im.shape[1]), int(im.shape[0])
        except Exception:
            pass
    return 0, 0


def _cover_from_media(media_path, dst_jpg, is_video=True):
    """生成草稿缩略图 draft_cover.jpg（失败不阻断）。"""
    try:
        import cv2
        import numpy as np
        if is_video:
            cap = cv2.VideoCapture(media_path)
            ok, frame = cap.read()
            if ok:
                try:
                    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                    if n > 30:
                        cap.set(cv2.CAP_PROP_POS_FRAMES, min(n // 5, 30))
                        ok2, f2 = cap.read()
                        if ok2:
                            frame = f2
                except Exception:
                    pass
            cap.release()
            if not ok:
                return False
            frame = cv2.resize(frame, (480, int(frame.shape[0] * 480.0 / frame.shape[1])))
            ok2, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
            if not ok2:
                return False
            with open(dst_jpg, "wb") as f:
                f.write(buf.tobytes())
            return True
        raw = np.fromfile(media_path, dtype=np.uint8)
        im = cv2.imdecode(raw, cv2.IMREAD_COLOR)
        if im is None:
            return False
        im = cv2.resize(im, (480, int(im.shape[0] * 480.0 / max(1, im.shape[1]))))
        ok, buf = cv2.imencode(".jpg", im, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        if ok:
            with open(dst_jpg, "wb") as f:
                f.write(buf.tobytes())
            return True
    except Exception:
        return False
    return False


def _make_placeholder(dst_png, label="No video"):
    """无成片无图时的占位图（1920x1080 深色底，只放 ASCII 标签）。"""
    try:
        from PIL import Image, ImageDraw
        im = Image.new("RGB", (1920, 1080), (22, 25, 36))
        d = ImageDraw.Draw(im)
        d.rectangle([60, 60, 1860, 1020], outline=(70, 78, 105), width=3)
        d.text((120, 500), label[:60], fill=(190, 195, 210))
        im.save(dst_png, "PNG")
        return True
    except Exception:
        return False


# ---------------- 素材对象工厂（按剪映 draft schema） ----------------
def _video_material(path, is_video, w, h, dur_us):
    name = os.path.basename(path)
    return {
        "aigc_type": "none", "audio_fade": None, "cartoon_path": "",
        "category_id": "", "category_name": "local", "check_flag": 63487,
        "crop": {"lower_left_x": 0.0, "lower_left_y": 1.0, "lower_right_x": 1.0,
                 "lower_right_y": 1.0, "upper_left_x": 0.0, "upper_left_y": 0.0,
                 "upper_right_x": 1.0, "upper_right_y": 0.0},
        "crop_ratio": "free", "crop_scale": 1.0, "duration": int(dur_us),
        "extra_type_option": 0, "formula_id": "", "freeze": None,
        "has_audio": bool(is_video),
        "height": int(h or 720), "id": _uid(),
        "intensifies_audio_path": "", "intensifies_path": "",
        "is_ai_generate_content": False, "is_copyright": False,
        "is_text_edit_overdub": False, "is_unified_beauty_mode": False,
        "local_id": "", "local_material_id": "", "material_id": "",
        "material_name": name, "material_url": "", "media_path": "",
        "object_locked": None, "origin_material_id": "", "path": path.replace("\\", "/"),
        "picture_from": "none", "picture_set_category_id": "",
        "picture_set_category_name": "", "request_id": "",
        "reverse_intensifies_path": "", "reverse_path": "", "smart_motion": None,
        "source": 0, "source_platform": 0,
        "stable": {"matrix_path": "", "stable_level": 0,
                   "time_range": {"duration": 0, "start": 0}},
        "team_id": "", "type": "video" if is_video else "photo",
        "video_algorithm": {"algorithms": [], "deflicker": None,
                            "motion_blur_config": None, "noise_reduction": None,
                            "path": "", "quality_enhance": None, "time_range": None},
        "width": int(w or 1280),
    }


def _text_content(text, font_path=""):
    n = len(text)
    style = {
        "fill": {"content": {"render_type": "solid",
                             "solid": {"alpha": 1.0, "color": [1.0, 1.0, 1.0]}}},
        "font": {"id": "", "path": font_path or ""},
        "range": [0, max(1, n)],
        "size": 5.0,
        "strokes": [{"alpha": 1.0,
                     "content": {"render_type": "solid",
                                 "solid": {"alpha": 1.0, "color": [0.0, 0.0, 0.0]}},
                     "width": 0.08}],
        "useLetterColor": True,
    }
    return json.dumps({"styles": [style], "text": text}, ensure_ascii=False)


def _text_material(text, font_path=""):
    return {
        "add_type": 2, "alignment": 1, "background_alpha": 0.0,
        "background_color": "#000000", "background_height": 0.14,
        "background_horizontal_offset": 0.0, "background_round_radius": 0.0,
        "background_style": 0, "background_vertical_offset": 0.0,
        "background_width": 0.14, "bold_width": 0.0, "border_alpha": 1.0,
        "border_color": "#000000", "border_width": 0.0,
        "caption_template_info": {"category_id": "", "category_name": "",
                                  "effect_id": "", "request_id": "",
                                  "resource_id": "", "resource_name": ""},
        "check_flag": 7, "combo_info": {"text_templates": []},
        "content": _text_content(text, font_path),
        "fixed_height": -1.0, "fixed_width": -1.0,
        "font_category_id": "", "font_category_name": "", "font_id": "",
        "font_name": "", "font_path": font_path or "", "font_resource_id": "",
        "font_size": 5.0, "font_source_platform": 0, "font_team_id": "",
        "font_title": "none", "font_url": "", "fonts": [],
        "force_apply_line_max_width": False, "global_alpha": 1.0,
        "group_id": "", "has_shadow": False, "id": _uid(),
        "initial_scale": 1.0, "is_rich_text": False, "italic_degree": 0,
        "ktv_color": "", "language": "", "layer_weight": 1,
        "letter_spacing": 0.0, "line_feed": 1, "line_max_width": 0.82,
        "line_spacing": 0.02, "name": "", "original_size": [],
        "preset_category": "", "preset_category_id": "",
        "preset_has_set_alignment": False, "preset_id": "", "preset_index": 0,
        "preset_name": "", "recognize_task_id": "", "recognize_type": 0,
        "relevance_segment": [], "shadow_alpha": 0.8, "shadow_angle": -45.0,
        "shadow_color": "", "shadow_distance": 8.0,
        "shadow_point": {"x": 1.0182337649086284, "y": -1.0182337649086284},
        "shadow_smoothing": 1.0, "shape_clip_x": False, "shape_clip_y": False,
        "style_name": "", "sub_type": 0, "subtitle_keywords": None,
        "text_alpha": 1.0, "text_color": "#ffffff", "text_curve": None,
        "text_preset_resource_id": "", "text_size": 30, "text_to_audio_ids": [],
        "tts_auto_update": False, "type": "subtitle", "typesetting": 0,
        "underline": False, "underline_offset": 0.22, "underline_width": 0.05,
        "use_effect_default_color": False,
        "words": {"end_time": [], "start_time": [], "text": []},
    }


def _base_segment(material_id, start_us, dur_us, extra_refs, transform_y=0.0,
                  source_timerange=True, render_index=0, track_render_index=0):
    return {
        "cartoon": False,
        "clip": {"alpha": 1.0, "flip": {"horizontal": False, "vertical": False},
                 "rotation": 0.0, "scale": {"x": 1.0, "y": 1.0},
                 "transform": {"x": 0.0, "y": transform_y}},
        "common_keyframes": [],
        "enable_adjust": source_timerange, "enable_color_curves": source_timerange,
        "enable_color_match_adjust": False, "enable_color_wheels": source_timerange,
        "enable_lut": source_timerange, "enable_smart_color_adjust": False,
        "extra_material_refs": list(extra_refs or []), "group_id": "",
        "hdr_settings": {"intensity": 1.0, "mode": 1, "nits": 1000} if source_timerange else None,
        "id": _uid(), "intensifies_audio": False, "is_placeholder": False,
        "is_tone_modify": False, "keyframe_refs": [], "last_nonzero_volume": 1.0,
        "material_id": material_id, "render_index": int(render_index),
        "responsive_layout": {"enable": False, "horizontal_pos_layout": 0,
                              "size_layout": 0, "target_follow": "",
                              "vertical_pos_layout": 0},
        "reverse": False,
        "source_timerange": {"duration": int(max(0, dur_us)), "start": int(start_us)} if source_timerange else None,
        "speed": 1.0,
        "target_timerange": {"duration": int(max(1, dur_us)), "start": int(start_us)},
        "template_id": "", "template_scene": "default", "track_attribute": 0,
        "track_render_index": int(track_render_index),
        "uniform_scale": {"on": True, "value": 1.0}, "visible": True, "volume": 1.0,
    }


def _empty_materials():
    keys = ["ai_translates", "audio_balances", "audio_effects", "audio_fades",
            "audio_track_indexes", "audios", "beats", "canvases", "chromas",
            "color_curves", "digital_humans", "drafts", "effects", "flowers",
            "green_screens", "handwrites", "hsl", "images", "log_color_wheels",
            "loudnesses", "manual_deformations", "masks", "material_animations",
            "material_colors", "multi_language_refs", "placeholders",
            "plugin_effects", "primary_color_wheels", "realtime_denoises",
            "shapes", "smart_crops", "smart_relights", "sound_channel_mappings",
            "speeds", "stickers", "tail_leaders", "text_templates", "texts",
            "time_marks", "transitions", "video_effects", "video_trackings",
            "videos", "vocal_beautifys", "vocal_separations"]
    return {k: [] for k in keys}


def _collect_subtitles(act, act_offset_s, clip_dur_s, include_speaker=False):
    """从 dialogue（或中文版式 prompt 里的 <d>）收集本幕台词 → [(text, t0_abs_s, dur_s)]"""
    out = []
    dl = act.get("dialogue")
    if isinstance(dl, list) and dl:
        for x in dl:
            if not isinstance(x, dict):
                continue
            text = str(x.get("text") or "").strip()
            if not text:
                continue
            who = str(x.get("who") or x.get("speaker") or "").strip()
            t0 = _tc_sec(x.get("t0"), None)
            t1 = _tc_sec(x.get("t1"), None)
            if t0 is None:
                t0 = 0.0
            if t1 is None or t1 <= t0:
                t1 = t0 + max(0.8, len(text) / 5.0)
            t0 = max(0.0, min(float(t0), max(0.0, clip_dur_s - 0.2)))
            t1 = max(t0 + 0.25, min(float(t1), clip_dur_s))
            if include_speaker and who:
                text = "%s：%s" % (who, text)
            out.append((text, act_offset_s + t0, t1 - t0))
        return out
    # 兜底：从正文时间片里的 <d> 抓（无 dialogue 数组时）
    p = act.get("prompt") or ""
    for line in p.split("\n"):
        m = re.match(r"^【(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)s", line)
        if not m:
            continue
        for d in re.findall(r"<d>\[[^\]]*\](.+?)</d>", line):
            text = d.strip()
            if not text:
                continue
            t0, t1 = float(m.group(1)), float(m.group(2))
            t0 = max(0.0, min(t0, max(0.0, clip_dur_s - 0.2)))
            t1 = max(t0 + 0.25, min(t1, clip_dur_s))
            out.append((text, act_offset_s + t0, t1 - t0))
    return out


def _act_duration(a):
    d = a.get("dur") or a.get("duration")
    try:
        d = float(d)
        if d > 0:
            return d
    except Exception:
        pass
    s, e = _tc_sec(a.get("end"), 0.0), _tc_sec(a.get("start"), 0.0)
    if e > s:
        return e - s
    return 5.0


def _resolve_cover_image(act, root, data, assets_first_paths):
    """缺成片时找一张能顶上的图：本幕引用资产 → 本剧集任意资产 → ''。"""
    amap = data.get("assets") or {}
    for r in (act.get("refs") or []):
        if isinstance(r, dict):
            k = str(r.get("key") or "")
        else:
            k = str(r).split("：")[0].split(":")[0].strip()
        fn = amap.get(k)
        if fn:
            for sub in ("assets",):
                p = os.path.join(root, sub, str(fn))
                if os.path.isfile(p):
                    return p
    for p in assets_first_paths:
        if p and os.path.isfile(p):
            return p
    return ""


def _media_for_act(act_no, media_by_act):
    """media_by_act 的键接受 int 或 'ACT-01' 形态。"""
    if not media_by_act:
        return None
    for k in (act_no, "ACT-%02d" % act_no, "ACT-%d" % act_no):
        if k in media_by_act and media_by_act[k]:
            return media_by_act[k]
    return None


def register_in_root_meta(draft_dir, draft_name, draft_id, dur_us, cover_path, root_meta_file=None):
    """把新草稿登记进剪映 root_meta_info.json（原文件先备份）。"""
    cfg = load_cfg()
    rmf = root_meta_file or cfg.get("root_meta_file") or ""
    if not rmf or not os.path.isfile(rmf):
        return False, "未找到剪映 root_meta_info.json（草稿目录已生成，剪映里可能需要重启或手动导入）"
    try:
        with open(rmf, encoding="utf-8") as f:
            rm = json.load(f) or {}
        store = rm.get("all_draft_store")
        if not isinstance(store, list):
            return False, "root_meta_info.json 结构不认识，未登记（已跳过）"
        now_us = int(time.time() * US)
        fold = draft_dir.replace("\\", "/").rstrip("/")
        entry = {
            "draft_cloud_last_action_download": False, "draft_cloud_purchase_info": "",
            "draft_cloud_template_id": "", "draft_cloud_tutorial_info": "",
            "draft_cloud_videocut_purchase_info": "",
            "draft_cover": fold + "\\draft_cover.jpg",
            "draft_fold_path": fold, "draft_id": draft_id,
            "draft_is_ai_shorts": False, "draft_is_invisible": False,
            "draft_json_file": fold + "\\draft_content.json",
            "draft_name": draft_name, "draft_new_version": "",
            "draft_root_path": os.path.dirname(fold).replace("/", "\\"),
            "draft_timeline_materials_size": os.path.getsize(os.path.join(draft_dir, "draft_content.json"))
            if os.path.isfile(os.path.join(draft_dir, "draft_content.json")) else 0,
            "draft_type": "", "tm_draft_cloud_completed": "",
            "tm_draft_cloud_modified": 0, "tm_draft_create": now_us,
            "tm_draft_modified": now_us, "tm_draft_removed": 0,
            "tm_duration": int(dur_us),
        }
        store[:] = [x for x in store if str(x.get("draft_fold_path") or "").replace("\\", "/").rstrip("/") != fold]
        store.insert(0, entry)
        try:
            rm["draft_ids"] = int(rm.get("draft_ids") or 0) + 1
        except Exception:
            rm["draft_ids"] = len(store)
        if not rm.get("root_path"):
            rm["root_path"] = os.path.dirname(fold)
        bak = rmf + ".wb_bak_" + datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.copy2(rmf, bak)
        ns = copy.deepcopy(rm.get("_last_modified_platform") or {})
        if ns:
            rm["_last_modified_platform"] = ns
        tmp = rmf + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rm, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, rmf)
        return True, bak
    except Exception as e:
        return False, "登记 root_meta_info 出错：%s" % e


def export_draft(data, root, media_by_act=None, opts=None):
    """生成一个剪映草稿目录。返回详细结果 dict。不抛异常给上层当 500 用。"""
    opts = dict(opts or {})
    cfg = load_cfg()
    root = os.path.abspath(root or "")
    acts = sorted((data.get("acts") or []), key=lambda a: int(a.get("no") or 0))
    if not acts:
        return {"ok": False, "msg": "没有分镜幕可导出"}
    draft_root = os.path.abspath(str(opts.get("draft_root") or cfg.get("draft_root") or DEFAULT_CFG["draft_root"]))
    os.makedirs(draft_root, exist_ok=True)

    now = datetime.now()
    ep = os.path.basename(root.rstrip("\\/"))[:48] or "剧集"
    tmpl = opts.get("name") or ""
    if not tmpl:
        tmpl = str(cfg.get("name_template") or DEFAULT_CFG["name_template"])
        tmpl = tmpl.format(ep=re.sub(r'[\\/:*?"<>|]+', "_", ep), mmdd=now.strftime("%m%d"), hhmm=now.strftime("%H%M"))
    draft_name = re.sub(r'[\\/:*?"<>|]+', "_", str(tmpl)).strip()[:80] or ("剪映草稿_" + now.strftime("%m%d_%H%M%S"))
    draft_dir = os.path.join(draft_root, draft_name)
    overwrite = bool(opts.get("overwrite"))
    if os.path.isdir(draft_dir) and not overwrite:
        # 自动换一个不冲突的名字，绝不直接覆盖旧草稿
        for i in range(2, 100):
            cand = "%s_%d" % (draft_name, i)
            if not os.path.isdir(os.path.join(draft_root, cand)):
                draft_name, draft_dir = cand, os.path.join(draft_root, cand)
                break
    os.makedirs(os.path.join(draft_dir, "Resources"), exist_ok=True)

    include_speaker = opts.get("include_speaker")
    if include_speaker is None:
        include_speaker = bool(cfg.get("include_speaker"))
    # 找一张兜底资产图
    assets_first = []
    for k, fn in (data.get("assets") or {}).items():
        p = os.path.join(root, "assets", str(fn))
        if os.path.isfile(p):
            assets_first.append(p)
    placeholder = os.path.join(draft_dir, "Resources", "wb_placeholder.png")
    placeholder_label = "No video - replace this act"

    mats = _empty_materials()
    main_segments = []  # 主视频轨的幕片（顺序累加、互不重叠，统一放一条主轨）
    subtitle_lanes = []  # [[(text,start_us,dur_us), ...], ...]
    warnings = []
    clips = []
    cursor_us = 0
    canvas_w = canvas_h = 0
    cover_src = None
    cover_is_video = False

    for a in acts:
        no = int(a.get("no") or 0)
        label = "ACT-%02d" % no
        act_off_s = cursor_us / float(US)
        mp4 = _media_for_act(no, media_by_act)
        is_video = False
        media_path = ""
        media_dur = 0.0
        mw = mh = 0
        if mp4 and os.path.isfile(mp4):
            info = _probe_media(mp4)
            if info and info[2] > 0.1:
                mw, mh, media_dur, _fps = info
                media_path, is_video = mp4, True
                clips.append({"act": no, "kind": "video", "file": mp4, "dur": round(media_dur, 3)})
                if not cover_src:
                    cover_src, cover_is_video = mp4, True
            else:
                warnings.append("%s 成片读不出时长/打不开，改用图片兜底" % label)
        if not media_path:
            img = _resolve_cover_image(a, root, data, assets_first)
            if img:
                w, h = _probe_image(img)
                media_path, is_video, media_dur = img, False, _act_duration(a)
                mw, mh = w or 1280, h or 720
                clips.append({"act": no, "kind": "image", "file": img, "dur": round(media_dur, 3)})
                if not cover_src:
                    cover_src, cover_is_video = img, False
            else:
                if not os.path.isfile(placeholder):
                    _make_placeholder(placeholder, label)
                media_path, is_video, media_dur = placeholder, False, _act_duration(a)
                mw, mh = 1920, 1080
                clips.append({"act": no, "kind": "placeholder", "file": placeholder, "dur": round(media_dur, 3)})
                warnings.append("%s 没有成片也没有资产图，已用占位图（%s）" % (label, label))
                if not cover_src:
                    cover_src, cover_is_video = placeholder, False
        clip_dur_us = int(round(media_dur * US))
        if clip_dur_us <= 0:
            clip_dur_us = int(round(_act_duration(a) * US))
        if not (canvas_w and canvas_h):
            canvas_w, canvas_h = (mw or 1280), (mh or 720)

        # --- 视频/图片素材 ---
        mat = _video_material(media_path, is_video, mw, mh, clip_dur_us)
        mats["videos"].append(mat)
        # 每个视频段 4 个附属 ref：speed / canvas / sound_channel / vocal_separation
        sp = {"curve_speed": None, "id": _uid(), "mode": 0, "speed": 1.0, "type": "speed"}
        cv = {"album_image": "", "blur": 0.0, "color": "", "id": _uid(), "image": "",
              "image_id": "", "image_name": "", "source_platform": 0, "team_id": "",
              "type": "canvas_color"}
        scm = {"audio_channel_mapping": 0, "id": _uid(), "is_config_open": False, "type": "none"}
        vs = {"choice": 0, "id": _uid(), "production_path": "", "time_range": None,
              "type": "vocal_separation"}
        mats["speeds"].append(sp); mats["canvases"].append(cv)
        mats["sound_channel_mappings"].append(scm); mats["vocal_separations"].append(vs)
        seg = _base_segment(mat["id"], cursor_us, clip_dur_us,
                            [sp["id"], cv["id"], scm["id"], vs["id"]],
                            source_timerange=True, render_index=0, track_render_index=0)
        main_segments.append(seg)

        # --- 字幕时间收集 ---
        subs = _collect_subtitles(a, act_off_s, clip_dur_us / float(US), include_speaker)
        for text, st_s, dd_s in subs:
            st_us = int(round(st_s * US))
            dd_us = max(300000, int(round(dd_s * US)))
            placed = False
            for lane in subtitle_lanes:
                if not lane or lane[-1][1] <= st_us:
                    lane.append((text, st_us, dd_us))
                    placed = True
                    break
            if not placed:
                subtitle_lanes.append([(text, st_us, dd_us)])

        cursor_us += clip_dur_us

    # --- 文本素材/轨道 ---
    text_tracks = []
    for lane_i, lane in enumerate(subtitle_lanes):
        segs = []
        for text, st_us, dd_us in lane:
            tm = _text_material(text)
            mats["texts"].append(tm)
            anim = {"animations": [], "id": _uid(), "type": "sticker_animation"}
            mats["material_animations"].append(anim)
            seg = _base_segment(tm["id"], st_us, dd_us, [anim["id"]],
                                transform_y=-0.80, source_timerange=False,
                                render_index=14000 + lane_i, track_render_index=2 + lane_i)
            segs.append(seg)
        text_tracks.append({"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": True,
                            "name": "字幕" + ("" if lane_i == 0 else str(lane_i + 1)),
                            "segments": segs, "type": "text"})

    video_tracks = []
    if main_segments:
        video_tracks.append({"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": True,
                             "name": "", "segments": main_segments, "type": "video"})
    # 文本轨排在视频轨后；（时间轴顺序 video → text）
    tracks = video_tracks + text_tracks
    duration_us = max(1, cursor_us)
    if not canvas_w:
        canvas_w, canvas_h = 1920, 1080
    ratio = "16:9" if abs(canvas_w / float(max(1, canvas_h)) - 16.0 / 9.0) < 0.06 else (
        "9:16" if abs(canvas_w / float(max(1, canvas_h)) - 9.0 / 16.0) < 0.06 else "original")
    draft_id = _uid()
    now_us = int(time.time() * US)
    platform = {"app_id": 3704, "app_source": "lv", "app_version": "5.9.0",
                "device_id": "", "hard_disk_id": "", "mac_address": "",
                "os": "windows", "os_version": "10.0"}
    content = {
        "canvas_config": {"height": int(canvas_h), "ratio": ratio, "width": int(canvas_w)},
        "color_space": 0,
        "config": {
            "adjust_max_index": 1, "attachment_info": [], "combination_max_index": 1,
            "export_range": None, "extract_audio_last_index": 1,
            "lyrics_recognition_id": "", "lyrics_sync": True, "lyrics_taskinfo": [],
            "maintrack_adsorb": True, "material_save_mode": 0,
            "original_sound_last_index": 1, "record_audio_last_index": 1,
            "sticker_max_index": 1, "subtitle_recognition_id": "", "subtitle_sync": True,
            "subtitle_taskinfo": [], "system_font_list": [],
            "video_mute": False, "zoom_info_params": None,
        },
        "cover": None, "create_time": 0, "duration": int(duration_us), "extra_info": None,
        "fps": 30.0, "free_render_index_mode_on": False, "group_container": None,
        "id": draft_id, "keyframe_graph_list": [],
        "keyframes": {"adjusts": [], "audios": [], "effects": [], "filters": [],
                      "handwrites": [], "stickers": [], "texts": [], "videos": []},
        "last_modified_platform": dict(platform),
        "materials": mats, "mutable_config": None, "name": draft_name,
        "new_version": "110.0.0", "platform": dict(platform), "relationships": [],
        "render_index_track_mode_on": True, "retouch_cover": None, "source": "default",
        "static_cover_image_path": "", "time_marks": None, "tracks": tracks,
        "update_time": 0, "version": 360000,
    }
    with open(os.path.join(draft_dir, "draft_content.json"), "w", encoding="utf-8") as f:
        json.dump(content, f, ensure_ascii=False, separators=(",", ":"))

    cover_path = os.path.join(draft_dir, "draft_cover.jpg")
    if cover_src:
        _cover_from_media(cover_src, cover_path, cover_is_video)

    # draft_meta_info.json
    meta = {
        "cloud_package_completed_time": "", "draft_cloud_capcut_purchase_info": "",
        "draft_cloud_last_action_download": False, "draft_cloud_materials": [],
        "draft_cloud_purchase_info": "", "draft_cloud_template_id": "",
        "draft_cloud_tutorial_info": "", "draft_cloud_videocut_purchase_info": "",
        "draft_cover": "draft_cover.jpg", "draft_deeplink_url": "",
        "draft_enterprise_info": {"draft_enterprise_extra": "", "draft_enterprise_id": "",
                                  "draft_enterprise_name": "", "enterprise_material": []},
        "draft_fold_path": draft_dir.replace("\\", "/"), "draft_id": draft_id,
        "draft_is_ai_packaging_used": False, "draft_is_ai_shorts": False,
        "draft_is_ai_translate": False, "draft_is_article_video_draft": False,
        "draft_is_from_deeplink": "false", "draft_is_invisible": False,
        "draft_materials": [{"type": 0, "value": []}, {"type": 1, "value": []},
                            {"type": 2, "value": []}, {"type": 3, "value": []},
                            {"type": 6, "value": []}, {"type": 7, "value": []},
                            {"type": 8, "value": []}],
        "draft_materials_copied_info": [], "draft_name": draft_name,
        "draft_new_version": "", "draft_removable_storage_device": "",
        "draft_root_path": draft_root.replace("/", "\\"),
        "draft_segment_extra_info": [],
        "draft_timeline_materials_size_": sum(os.path.getsize(c["file"]) for c in clips if os.path.isfile(c["file"])),
        "draft_type": "", "tm_draft_cloud_completed": "", "tm_draft_cloud_modified": 0,
        "tm_draft_create": now_us, "tm_draft_modified": now_us, "tm_draft_removed": 0,
        "tm_duration": int(duration_us),
    }
    with open(os.path.join(draft_dir, "draft_meta_info.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, separators=(",", ":"))
    # 附属文件
    aux = {
        "draft_agency_config.json": {"marterials": None, "use_converter": False, "video_resolution": 720},
        "attachment_pc_common.json": {"ai_packaging_infos": [], "ai_packaging_report_info": {
            "caption_id_list": [], "task_id": "", "text_style": "", "tos_id": "", "video_category": ""},
            "commercial_music_category_ids": [], "pc_feature_flag": 0, "recognize_tasks": [],
            "template_item_infos": [], "unlock_template_ids": []},
        "draft_virtual_store.json": {"draft_materials": [], "draft_virtual_store": []},
        "key_value.json": {},
    }
    for fn, obj in aux.items():
        with open(os.path.join(draft_dir, fn), "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))

    reg_ok, reg_info = (False, "auto_register 关闭")
    if opts.get("register", cfg.get("auto_register", True)):
        reg_ok, reg_info = register_in_root_meta(draft_dir, draft_name, draft_id, duration_us,
                                                 cover_path, opts.get("root_meta_file"))
    return {
        "ok": True, "msg": "剪映草稿已导出：%s" % draft_name,
        "draft_dir": draft_dir, "draft_name": draft_name, "draft_id": draft_id,
        "duration": round(duration_us / float(US), 2),
        "acts": len(acts), "clips": clips, "videos": len(main_segments),
        "subtitles": sum(len(x) for x in subtitle_lanes), "warnings": warnings,
        "registered": reg_ok, "register_msg": reg_info,
        "canvas": [int(canvas_w), int(canvas_h)],
    }


def export_from_current(data, root, media_by_act=None, opts=None):
    r = export_draft(data, root, media_by_act=media_by_act, opts=opts)
    if not r.get("ok"):
        return r
    return r

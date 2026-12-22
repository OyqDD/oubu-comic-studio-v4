# -*- coding: utf-8 -*-
"""幕间续接（首帧锚定 / latent 片段续接）的全局开关。

两种续接，互相独立：

  first_frame（首帧锚定，默认开）
    上一幕成片的末帧 → 本幕第 0 帧。ComfyUI 通道走 MiniMaxH3AddGuide(frame_idx=0)
    单张 keyframe latent；tela 通道走 `--first-frame`。两路判定一致：首幕 / 跨场景 /
    换主主体 / 上一幕无成片或与当前分镜不符 → 不锚。

  latent（latent 片段续接，默认关）
    上一幕成片的**最后 K 帧**（K=5 或 22，对应 H3 合法片段长度 17k+5）作为一个连续
    片段，逐帧编码成 keyframe latent 贴在下一幕的第 0..K-1 帧上，每一步去噪都重新
    注入。比单帧首帧多带了动作方向 / 运动态势，是 H3 上的「latent 级续接」。两条
    通道都支持，机制不同：
      · ComfyUI 通道：MiniMaxH3AddGuide 原生支持多帧 image batch 作为片段
        （K 张 LoadImage → K-1 个 ImageBatch → AddGuide(frame_idx=0) 贴第 0..K-1 帧）。
      · tela 通道：CLI 的 --first-frame 只收单张图，改用隐藏的多帧钉帧入口 --pins
        （每张 --ref 一个帧号，none=不钉）：末 K 帧追加在真实参考图后面，pins 填
        none…,0,1,…,K-1，被钉的参考图按帧号编码成逐帧 keyframe（实测钉得住，
        frames 0..4 与锚定帧灰度差 2.6–19.6，无 pin 基线 50–70）。

配置落盘在 config/continuity.json，读接口 GET /api/continuity，写 POST /api/continuity。
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CFG_PATH = os.path.join(ROOT, "config", "continuity.json")

# H3 片段锚定只认 17k+5 的帧数（AddGuide 源码：5 帧以下按单帧处理）
CLIP_FRAMES = (5, 22)

DEFAULT = {
    "first_frame": True,
    "latent": False,
    "latent_frames": 5,
}


def _cfg():
    c = dict(DEFAULT)
    try:
        if os.path.isfile(CFG_PATH):
            with open(CFG_PATH, encoding="utf-8") as f:
                raw = json.load(f) or {}
            for k in DEFAULT:
                if k in raw:
                    c[k] = raw[k]
    except Exception:
        pass
    c["first_frame"] = bool(c.get("first_frame", True))
    c["latent"] = bool(c.get("latent", False))
    try:
        k = int(c.get("latent_frames") or 5)
    except Exception:
        k = 5
    c["latent_frames"] = k if k in CLIP_FRAMES else 5
    return c


def load():
    """当前开关（dict：first_frame / latent / latent_frames）。永不抛异常。"""
    try:
        return _cfg()
    except Exception:
        return dict(DEFAULT)


def save(patch):
    c = _cfg()
    for k in ("first_frame", "latent"):
        if isinstance(patch, dict) and k in patch and patch[k] is not None:
            c[k] = bool(patch[k])
    if isinstance(patch, dict) and patch.get("latent_frames") is not None:
        try:
            k = int(patch["latent_frames"])
            if k in CLIP_FRAMES:
                c["latent_frames"] = k
        except Exception:
            pass
    try:
        os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False, indent=1)
        return c, ""
    except Exception as e:
        return c, str(e)

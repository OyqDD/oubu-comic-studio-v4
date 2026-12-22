# -*- coding: utf-8 -*-
"""VoxCPM2 本地配音常驻 worker（跑在 ComfyUI 的 .venv python 里，不装 pip 包，用 GJJ 自带 vendor/voxcpm）。

协议：stdin/stdout 逐行 JSON，stdout 协议走独立 fd（模型 print 改到 stderr，别污染 JSON）。
  -> {"id":"x","cmd":"load","model":"<模型目录>"}
     <- {"id":"x","ok":true,"loaded":true,"sr":48000}
  -> {"id":"y","cmd":"say","text":"台词","ref":"参考.wav","ref_text":"参考原文",
       "cfg":2.0,"steps":10,"seed":123,"out":"输出.wav","target":3.0,"max_speedup":1.5,"min_speed":1.0}
     <- {"id":"y","ok":true,"wav":"输出.wav","sr":48000,"raw":4.64,"secs":3.98,"speed":1.165,"overflow":0.0}
  -> {"id":"z","cmd":"ping"} / {"id":"z","cmd":"unload"}
说明：
  - 只有「参考音频」克隆一条真音色路线；text 里的括号描述不作为描述指令（VoxCPM2 无 instruct 接口）。
  - ref + ref_text 走「终极克隆」：prompt_wav_path + prompt_text（缺 ref_text 才退回 reference_wav_path 弱参考）。
  - VoxCPM2 没有 speed 参数：合成后按 目标时长/原始时长 与 用户语速 取 max，封顶 max(user, max_speedup)，用 ffmpeg atempo 变速。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import wave

import numpy as np

GJJ_VENDOR = os.environ.get("VOX_VENDOR") or ""
DEFAULT_MODEL = os.environ.get("VOX_MODEL") or ""
FFMPEG = os.environ.get("VOX_FFMPEG") or shutil.which("ffmpeg") or "ffmpeg"

# 协议走独立 fd，真 stdout 挪到 stderr
try:
    sys.stdout.flush()
    _proto = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)
except Exception:
    _proto = sys.stdout
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
except Exception:
    sys.stdout = sys.stderr
try:
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

if GJJ_VENDOR not in sys.path:
    sys.path.insert(0, GJJ_VENDOR)

_MODEL = None
_SR = 48000
_LOADED_PATH = ""


def send(obj):
    try:
        _proto.write(json.dumps(obj, ensure_ascii=False) + "\n")
        _proto.flush()
    except Exception:
        pass


def load(model_path):
    global _MODEL, _SR, _LOADED_PATH
    mp = str(model_path or DEFAULT_MODEL)
    if _MODEL is not None and _LOADED_PATH == mp:
        return
    from voxcpm.core import VoxCPM
    print("[vox-worker] loading %s" % mp, file=sys.stderr, flush=True)
    m = VoxCPM(voxcpm_model_path=mp, optimize=False, device=None)
    _MODEL = m
    try:
        _SR = int(getattr(m.tts_model, "sample_rate", 48000) or 48000)
    except Exception:
        _SR = 48000
    _LOADED_PATH = mp
    print("[vox-worker] loaded sr=%d" % _SR, file=sys.stderr, flush=True)


def _prep_ref(ref):
    """参考音频 → 16k 单声道临时 wav（ffmpeg 转；Vox 内部按 16k 编码）。"""
    if not ref or not os.path.isfile(ref):
        return ""
    out = tempfile.NamedTemporaryFile(prefix="vox_ref_", suffix=".wav", delete=False).name
    try:
        subprocess.run([FFMPEG, "-v", "error", "-y", "-i", ref, "-ac", "1", "-ar", "16000",
                        "-c:a", "pcm_s16le", out],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
        return out
    except Exception:
        try:
            os.remove(out)
        except Exception:
            pass
        raise


def _write_wav(path, wav, sr):
    arr = np.asarray(wav, dtype=np.float32).reshape(-1)
    arr = np.clip(np.nan_to_num(arr, nan=0.0, posinf=1.0, neginf=-1.0), -1.0, 1.0)
    pcm = (arr * 32767.0).astype(np.int16)
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sr))
        w.writeframes(pcm.tobytes())


def _atempo(src, dst, speed):
    """按倍率变速（不变调）；atempo 单级 0.5–2.0，超出串联。"""
    if abs(speed - 1.0) < 0.005:
        d = os.path.dirname(os.path.abspath(dst))
        if d:
            os.makedirs(d, exist_ok=True)
        if os.path.abspath(src) != os.path.abspath(dst):
            shutil.move(src, dst)
        return
    remain = float(speed)
    chain = []
    while remain > 2.0:
        chain.append("atempo=2.0")
        remain /= 2.0
    while remain < 0.5:
        chain.append("atempo=0.5")
        remain /= 0.5
    chain.append("atempo=%.5f" % remain)
    d = os.path.dirname(os.path.abspath(dst))
    if d:
        os.makedirs(d, exist_ok=True)
    subprocess.run([FFMPEG, "-v", "error", "-y", "-i", src, "-filter:a", ",".join(chain),
                    "-ac", "1", "-ar", str(_SR), dst],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=240)


def _say(req):
    global _MODEL
    text = str(req.get("text") or "").strip()
    if not text:
        raise ValueError("empty text")
    if _MODEL is None:
        load(str(req.get("model") or DEFAULT_MODEL))
    ref = _prep_ref(str(req.get("ref") or "").strip())
    ref_text = str(req.get("ref_text") or "").strip()
    kw = {}
    if ref and ref_text:
        kw["prompt_wav_path"] = ref
        kw["prompt_text"] = ref_text
    elif ref:
        kw["reference_wav_path"] = ref
    cfg = float(req.get("cfg") or 2.0)
    steps = int(req.get("steps") or 10)
    seed = req.get("seed")
    if seed in (None, ""):
        seed = None
    else:
        try:
            seed = int(seed)
        except Exception:
            seed = None
    wav = _MODEL.generate(text=text, cfg_value=cfg, inference_timesteps=steps, seed=seed, **kw)
    raw_len = len(np.asarray(wav).reshape(-1)) / float(_SR or 48000)

    tmpdir = tempfile.mkdtemp(prefix="vox_say_")
    rawp = os.path.join(tmpdir, "raw.wav")
    _write_wav(rawp, wav, _SR)
    out = str(req.get("out") or "").strip() or os.path.join(tmpdir, "out.wav")
    target = float(req.get("target") or 0)
    max_up = float(req.get("max_speedup") or 1.0)
    user_sp = float(req.get("min_speed") or 1.0)
    if user_sp <= 0:
        user_sp = 1.0
    speed = user_sp
    if target > 0 and raw_len > target * 1.001:
        speed = max(user_sp, raw_len / target)
    limit = max(user_sp, max_up) if max_up > 0 else user_sp
    speed = min(speed, limit)
    _atempo(rawp, out, speed)
    secs = raw_len / speed if speed > 0 else raw_len
    try:
        shutil.rmtree(tmpdir, ignore_errors=True)
    except Exception:
        pass
    if ref:
        try:
            os.remove(ref)
        except Exception:
            pass
    return {"wav": out, "sr": _SR, "raw": round(raw_len, 3), "secs": round(secs, 3),
            "speed": round(speed, 4), "overflow": round(max(0.0, secs - target), 3) if target > 0 else 0.0}


def main():
    send({"ready": False, "loaded": False})
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        rid = None
        try:
            req = json.loads(line)
            rid = req.get("id")
            cmd = str(req.get("cmd") or "")
            if cmd == "load":
                load(str(req.get("model") or DEFAULT_MODEL))
                send({"id": rid, "ok": True, "loaded": True, "sr": _SR})
            elif cmd == "say":
                r = _say(req)
                r.update({"id": rid, "ok": True})
                send(r)
            elif cmd == "ping":
                send({"id": rid, "ok": True, "loaded": _MODEL is not None, "sr": _SR})
            elif cmd == "unload":
                _MODEL = None
                send({"id": rid, "ok": True, "loaded": False})
            else:
                send({"id": rid, "ok": False, "error": "unknown cmd: %s" % cmd})
        except Exception as e:
            import traceback
            traceback.print_exc(file=sys.stderr)
            try:
                send({"id": rid, "ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:400])})
            except Exception:
                pass


if __name__ == "__main__":
    main()

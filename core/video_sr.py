# -*- coding: utf-8 -*-
"""tela 出片后自动超分（Real-ESRGAN，子进程直跑 torch，不占 server 进程显存）。

两条超分模式（都是出片后的自动后处理，只是模型不同）：
  x2 = RealESRGAN_x2plus（0.6MP 1088x608 → 2176x1216，实测 0.88 s/帧，5s 段约 2 分钟）
  x4 = RealESRGAN_x4plus（→ 4352x2432，实测 6.7 s/帧，5s 段约 14 分钟，慎用）

实现：拉起 core/video_sr_worker.py（用 ComfyUI venv 的 python，那里有 torch+spandrel），
ffmpeg 抽帧 → 逐帧放大 → ffmpeg 重新编码 + 音轨 copy。失败一律返回 {ok:False}，
调用方退回未超分原片，不能因为超分失败把整幕废掉。
"""
import glob
import os
import shutil
import subprocess
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
WORKER = os.path.join(HERE, "video_sr_worker.py")

SR_MODES = {
    "x2": {
        "name": "Real-ESRGAN ×2",
        "scale": 2,
        "models": ["RealESRGAN_x2plus.pth"],
    },
    "x4": {
        "name": "Real-ESRGAN ×4",
        "scale": 4,
        "models": ["RealESRGAN_x4plus.pth", "4x-UltraSharp.pth"],
    },
}


def _comfy_model_dirs():
    """可能放着 upscale_models 的 ComfyUI 目录（环境变量优先）。"""
    dirs = []
    cm = os.environ.get("COMFYUI_MODELS", "").strip()
    if cm:
        dirs.append(os.path.join(cm, "upscale_models"))
    bases = [os.environ.get("COMFYUI_DIR", "").strip()]
    if os.environ.get("COMFYUI_MODELS", "").strip():
        bases.append(os.path.dirname(os.environ["COMFYUI_MODELS"].strip().replace("\\", "/")))
    bases += [os.path.join(os.path.expanduser("~"), "ComfyUI"),
              "C:/ComfyUI", "D:/ComfyUI"]
    for b in bases:
        if b:
            dirs.append(os.path.join(b, "models", "upscale_models"))
    return dirs


def norm_mode(mode):
    m = str(mode or "x2").strip().lower()
    return m if m in SR_MODES else "x2"


def mode_name(mode):
    return SR_MODES[norm_mode(mode)]["name"]


def mode_scale(mode):
    return int(SR_MODES[norm_mode(mode)]["scale"])


def find_python(cfg=None):
    """带 torch 的 python：配置 sr_python 优先；否则扫 ComfyUI 安装的 venv。"""
    c = str((cfg or {}).get("sr_python") or "").strip()
    if c and os.path.isfile(c):
        return c
    c2 = os.environ.get("SR_PYTHON", "").strip()
    if c2 and os.path.isfile(c2):
        return c2
    cands = []
    bases = [os.environ.get("COMFYUI_DIR", "").strip(), os.path.expanduser("~/ComfyUI"),
             "C:/ComfyUI", "D:/ComfyUI"]
    for b in bases:
        if not b:
            continue
        cands += glob.glob(os.path.join(b, ".venv", "Scripts", "python.exe"))
        cands += glob.glob(os.path.join(b, "..", "*", "python.exe"))
    for x in cands:
        if os.path.isfile(x):
            return x
    return ""


def find_model(mode, cfg=None):
    m = norm_mode(mode)
    c = str((cfg or {}).get("sr_model_" + m) or "").strip()
    if c and os.path.isfile(c):
        return c
    e = os.environ.get("SR_MODEL_" + m.upper(), "").strip()
    if e and os.path.isfile(e):
        return e
    for d in _comfy_model_dirs():
        for fn in SR_MODES[m]["models"]:
            fp = os.path.join(d, fn)
            if os.path.isfile(fp):
                return fp
    return ""


def available(cfg=None):
    """超分环境是否就绪：返回 (ok, why)。"""
    py = find_python(cfg)
    if not py:
        return False, "找不到带 torch 的 python（ComfyUI venv），可在 tela.json 配 sr_python"
    for m in SR_MODES:
        if not find_model(m, cfg):
            return False, "找不到 %s 模型文件" % SR_MODES[m]["name"]
    if not os.path.isfile(WORKER):
        return False, "缺少 video_sr_worker.py"
    return True, ""


def _ffprobe_of(ffmpeg):
    d = os.path.dirname(ffmpeg or "")
    for c in ([os.path.join(d, "ffprobe.exe")] if d else []) + [shutil.which("ffprobe") or ""]:
        if c and os.path.isfile(c):
            return c
    return "ffprobe"


def _ascii_base(cfg):
    tmp = str((cfg or {}).get("tmp") or "").strip()
    for c in (tmp, tempfile.gettempdir()):
        try:
            if c and os.path.isdir(c) and str(c).isascii():
                return c
        except Exception:
            continue
    return tempfile.gettempdir()


def upscale_video(src, dst, mode="x2", cfg=None, ffmpeg=None, log=None,
                  on_progress=None, stop_flag=None, crf=16, timeout=3600):
    """把 src 超分后写到 dst。返回 {ok, dst, elapsed, frames, err}；永不抛异常。"""
    t0 = time.time()

    def _log(s):
        try:
            if log:
                log(s)
        except Exception:
            pass

    m = norm_mode(mode)
    try:
        if not src or not os.path.isfile(src):
            return {"ok": False, "err": "源片不存在：%s" % src}
        if os.path.normcase(os.path.abspath(src)) == os.path.normcase(os.path.abspath(dst)):
            return {"ok": False, "err": "dst 不能等于 src"}
        py = find_python(cfg)
        if not py:
            return {"ok": False, "err": "找不到带 torch 的 python（ComfyUI venv）"}
        model = find_model(m, cfg)
        if not model:
            return {"ok": False, "err": "找不到超分模型：%s" % SR_MODES[m]["name"]}
        ff = ffmpeg or shutil.which("ffmpeg") or "ffmpeg"
        fp = _ffprobe_of(ff)
        base = _ascii_base(cfg)
        tmp = os.path.join(base, "sr_%s_%d" % (os.path.basename(dst).replace(".", "_")[:24], int(time.time())))
        os.makedirs(tmp, exist_ok=True)
        prog_f = os.path.join(tmp, "progress.txt")
        err_f = os.path.join(tmp, "err.log")
        os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
        try:
            if os.path.isfile(dst):
                os.remove(dst)
        except Exception:
            pass
        cmd = [py, WORKER, "--in", src, "--out", dst, "--model", model,
               "--scale", str(SR_MODES[m]["scale"]), "--ffmpeg", ff, "--ffprobe", fp,
               "--tmp", tmp, "--progress", prog_f, "--crf", str(int(crf or 16))]
        errfo = open(err_f, "wb")
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=errfo, **kw)
        except Exception as e:
            errfo.close()
            return {"ok": False, "err": "启动超分子进程失败：%s" % e}
        total = 0
        last = ""
        stopped = False
        try:
            while p.poll() is None:
                try:
                    with open(prog_f, "r", encoding="utf-8") as f:
                        last = f.read().strip()
                except Exception:
                    pass
                if "/" in last and not last.startswith("DONE"):
                    try:
                        a, b = last.split("/", 1)
                        a, b = int(a), int(b)
                        if b > 0:
                            total = b
                            if on_progress:
                                on_progress(min(99, int(a * 100 / b)))
                    except Exception:
                        pass
                if stop_flag and stop_flag():
                    stopped = True
                    try:
                        p.terminate()
                    except Exception:
                        pass
                    break
                if time.time() - t0 > timeout:
                    stopped = True
                    try:
                        p.terminate()
                    except Exception:
                        pass
                    break
                time.sleep(0.5)
            try:
                p.wait(timeout=15)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        finally:
            errfo.close()
        elapsed = round(time.time() - t0, 1)
        if stopped:
            return {"ok": False, "elapsed": elapsed, "err": "超分被中断/超时"}
        rc = p.returncode
        if rc != 0 or not os.path.isfile(dst) or os.path.getsize(dst) < 10000:
            try:
                with open(err_f, "rb") as f:
                    msg = f.read()[-400:].decode("utf-8", "replace").strip().replace("\n", " ")
            except Exception:
                msg = ""
            return {"ok": False, "elapsed": elapsed, "err": "worker rc=%s %s" % (rc, msg)}
        if on_progress:
            on_progress(100)
        return {"ok": True, "dst": dst, "elapsed": elapsed, "frames": total}
    except Exception as e:
        return {"ok": False, "elapsed": round(time.time() - t0, 1),
                "err": "%s: %s" % (type(e).__name__, e)}
    finally:
        # 清临时目录是收尾动作，绝不能因为它（权限/占用/安全钩子抛任何异常）把结果或
        # 调用线程搞死 —— 这里必须吞 BaseException，不只是 Exception。
        try:
            if "tmp" in locals() and os.path.isdir(tmp):
                # Windows 上新写完的 PNG 偶尔要等句柄真正释放，重试几次再放弃
                for _i in range(6):
                    shutil.rmtree(tmp, ignore_errors=True)
                    if not os.path.isdir(tmp):
                        break
                    time.sleep(0.5)
        except BaseException:
            pass

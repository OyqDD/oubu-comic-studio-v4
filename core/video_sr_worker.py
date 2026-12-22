# -*- coding: utf-8 -*-
"""video_sr_worker.py —— 被 core/video_sr.py 用带 torch 的 python（ComfyUI venv）拉起。

输入视频 → ffmpeg 抽帧 PNG → Real-ESRGAN（spandrel + torch，常驻显存）逐帧放大 →
ffmpeg 重新编码 mp4（音轨直接 copy 源片，不重编码）。

为什么不用 ComfyUI 的 UpscaleModelLoader 工作流：
  ComfyUI 每次 /prompt 都按 lowvram 重排队/重搬模型，1088x608 一帧实测 5.4s；
  直跑：RealESRGAN_x2plus 0.88 s/帧（5s 124 帧约 110s），x4plus 6.7 s/帧。
  5s 段用 x2 才有实用价值，所以默认 x2。

进度只写 --progress 文件（"done/total"），stdout 丢弃、stderr 落日志文件，避免管道阻塞。
"""
import argparse
import os
import shutil
import subprocess
import sys
import time


def _run(cmd, timeout=None, quiet=False):
    """跑子进程。quiet=True（大输出步骤）时 stdout 丢弃；否则收下 stdout。
    返回 (returncode, stdout+stderr 文本)。"""
    r = subprocess.run(cmd, stdout=(subprocess.DEVNULL if quiet else subprocess.PIPE),
                       stderr=subprocess.PIPE, timeout=timeout)
    out = (r.stdout or b"").decode("utf-8", "replace") if not quiet else ""
    err = (r.stderr or b"").decode("utf-8", "replace")
    return r.returncode, (out + err)


def _probe(ffprobe, src):
    _code, out = _run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                       "stream=width,height,r_frame_rate,avg_frame_rate", "-of", "default=nw=1", src], timeout=60)
    info = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k.strip()] = v.strip()
    fps = info.get("r_frame_rate") or info.get("avg_frame_rate") or "24/1"
    if "/" not in fps:
        fps = fps + "/1"
    _code2, aout = _run([ffprobe, "-v", "error", "-select_streams", "a", "-show_entries",
                         "stream=codec_name", "-of", "csv=p=0", src], timeout=60)
    has_audio = bool(aout.strip())
    return fps, has_audio


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="src", required=True)
    ap.add_argument("--out", dest="dst", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--scale", type=int, default=2)
    ap.add_argument("--ffmpeg", required=True)
    ap.add_argument("--ffprobe", required=True)
    ap.add_argument("--tmp", required=True)
    ap.add_argument("--progress", required=True)
    ap.add_argument("--crf", type=int, default=16)
    a = ap.parse_args()

    def prog(s):
        try:
            with open(a.progress, "w", encoding="utf-8") as f:
                f.write(str(s))
        except Exception:
            pass

    frames_dir = os.path.join(a.tmp, "frames")
    out_dir = os.path.join(a.tmp, "out")
    for d in (frames_dir, out_dir):
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d, exist_ok=True)

    fps, has_audio = _probe(a.ffprobe, a.src)

    # 1) 抽帧（PNG 无损）
    prog("0/0")
    # -fps_mode passthrough：逐帧全部抽出（新版 ffmpeg 已移除 -vsync 0）
    code, err = _run([a.ffmpeg, "-y", "-loglevel", "error", "-i", a.src, "-fps_mode", "passthrough",
                      os.path.join(frames_dir, "%06d.png")], timeout=600, quiet=True)
    if code != 0:
        sys.stderr.write("ffmpeg 抽帧失败：%s\n" % err[-600:])
        return 2
    names = sorted(n for n in os.listdir(frames_dir) if n.lower().endswith(".png"))
    total = len(names)
    if not total:
        sys.stderr.write("没抽到任何帧\n")
        return 3

    # 2) 逐帧放大
    import torch
    import cv2
    import numpy as np
    from spandrel import ModelLoader

    desc = ModelLoader().load_from_file(a.model)
    net = desc.model.eval().cuda()
    t0 = time.time()
    for i, fn in enumerate(names):
        img = cv2.imread(os.path.join(frames_dir, fn), cv2.IMREAD_COLOR)
        if img is None:
            sys.stderr.write("读帧失败：%s\n" % fn)
            return 4
        x = torch.from_numpy(np.ascontiguousarray(img[:, :, ::-1])).permute(2, 0, 1).float().div(255).unsqueeze(0).cuda()
        with torch.no_grad():
            y = net(x)
        o = y[0].clamp(0, 1).mul(255).round().byte().permute(1, 2, 0).cpu().numpy()
        cv2.imwrite(os.path.join(out_dir, fn), np.ascontiguousarray(o[:, :, ::-1]),
                    [int(cv2.IMWRITE_PNG_COMPRESSION), 1])
        prog("%d/%d" % (i + 1, total))
    try:
        torch.cuda.empty_cache()
    except Exception:
        pass

    # 3) 合成 mp4（视频 x264，音轨 copy 源片）
    cmd = [a.ffmpeg, "-y", "-loglevel", "error",
           "-framerate", fps, "-start_number", "1", "-i", os.path.join(out_dir, "%06d.png"),
           "-i", a.src, "-map", "0:v:0"]
    if has_audio:
        cmd += ["-map", "1:a:0?"]
    cmd += ["-c:v", "libx264", "-preset", "fast", "-crf", str(int(a.crf)), "-pix_fmt", "yuv420p"]
    if has_audio:
        cmd += ["-c:a", "copy"]
    cmd += ["-movflags", "+faststart", a.dst]
    code, err = _run(cmd, timeout=1800, quiet=True)
    if code != 0:
        sys.stderr.write("ffmpeg 合成失败：%s\n" % err[-600:])
        return 5
    if not os.path.isfile(a.dst) or os.path.getsize(a.dst) < 10000:
        sys.stderr.write("超分输出为空\n")
        return 6
    prog("DONE %d %.1f" % (total, time.time() - t0))
    # 尽量当场清掉帧目录，别把几 GB 的 PNG 留在临时盘（父进程还会兜底删整目录）。
    # 清理失败（占用/权限/环境安全钩子）不许影响退出码 —— 成片已经写好。
    try:
        for d in (frames_dir, out_dir):
            shutil.rmtree(d, ignore_errors=True)
    except BaseException:
        pass
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        sys.stderr.write("%s: %s\n" % (type(e).__name__, e))
        sys.exit(1)

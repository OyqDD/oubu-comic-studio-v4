# -*- coding: utf-8 -*-
"""把已有成片的 mp4 批量改成 faststart（moov 挪到文件头），根治「播放器卡在 0.05 秒」。

问题现象：点开成片，进度条显示 0.05/5.17，画面是一张不动的大图，刷新一下又好了。
根因：ComfyUI 写出的 mp4 把 moov（索引）放在文件末尾，浏览器必须先跳到文件尾
才拿到索引才能起播。这一步偶发被打断（换集、点中断、缓存住了半截响应），就卡住。
ffprobe / Range / mvhd 全都正常，所以很容易误判成文件坏了。

`-c copy -movflags +faststart` 只重排容器索引、不重编码，画质与音轨完全不变，
7MB 的 5 秒片通常 1 秒内完成。

用法（在 rebuild-v4 目录下）：

    python tools/faststart.py                      # 预览：哪些要改、能省多少
    python tools/faststart.py --apply              # 真改（原地替换，先写 tmp）
    python tools/faststart.py --apply --ep 第1集    # 只改文件名含「第1集」的目录
    python tools/faststart.py --apply --dir D:/xxx/成片输出

安全策略：
1. 先写 `<name>.fs.tmp.mp4`，用 ffprobe 比对时长（差 > 0.15s 视为失败）；
2. 校验通过才 os.replace 覆盖原文件，否则删掉 tmp、原文件一个字节都不动；
3. 已经是 faststart 的直接跳过，不重复转；
4. 已带 moov 前置的文件再跑一遍是幂等的。
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)                     # rebuild-v4


def find_ffmpeg():
    for c in (os.path.join(SRC, "runtime", "ffmpeg", "bin", "ffmpeg.exe"),
              r"D:\ffmpeg\bin\ffmpeg.exe",
              r"C:\ffmpeg\bin\ffmpeg.exe",
              shutil.which("ffmpeg") or ""):
        if c and os.path.isfile(c):
            return c
    return ""


def is_faststart(path):
    """moov 是否已在 mdat 之前。只看头 64KB，不扫全文件。"""
    try:
        with open(path, "rb") as f:
            head = f.read(65536)
    except Exception:
        return True
    i_moov = head.find(b"moov")
    i_mdat = head.find(b"mdat")
    if i_moov < 0:
        return False
    return i_mdat < 0 or i_moov < i_mdat


def probe_duration(ffprobe, path):
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, timeout=60)
        return float((r.stdout or "").strip() or 0)
    except Exception:
        return 0.0


def probe_tracks(ffprobe, path):
    """返回 (视频轨数, 音频轨数, 视频帧数)。帧数读 container 里记的值，不解码。"""
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "stream=codec_type,nb_frames",
             "-of", "default=nw=1", path],
            capture_output=True, text=True, timeout=60)
        vt = at = 0
        frames = 0
        for ln in (r.stdout or "").splitlines():
            ln = ln.strip()
            if ln.startswith("codec_type=video"):
                vt += 1
            elif ln.startswith("codec_type=audio"):
                at += 1
            elif ln.startswith("nb_frames="):
                try:
                    frames = max(frames, int(ln.split("=", 1)[1]))
                except Exception:
                    pass
        return vt, at, frames
    except Exception:
        return 0, 0, 0


def remux(ffmpeg, path):
    """返回 (ok, note)。成功时 path 已被原地替换成 faststart。"""
    tmp = path + ".fs.tmp.mp4"
    try:
        os.remove(tmp)
    except Exception:
        pass
    t0 = time.time()
    r = subprocess.run([ffmpeg, "-y", "-v", "error", "-i", path,
                        "-c", "copy", "-movflags", "+faststart", tmp],
                       capture_output=True, text=True, timeout=900)
    if r.returncode != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) < 1024:
        err = ((r.stderr or "").strip().splitlines() or ["转封装失败"])[-1][:140]
        try:
            os.remove(tmp)
        except Exception:
            pass
        return False, err
    if not is_faststart(tmp):
        try:
            os.remove(tmp)
        except Exception:
            pass
        return False, "产物 moov 仍不在头部"
    # 时长 / 轨数 / 帧数三重校验：防止转出半截或丢音轨的文件
    ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe.exe")
    if os.path.isfile(ffprobe):
        d0 = probe_duration(ffprobe, path)
        d1 = probe_duration(ffprobe, tmp)
        if d0 > 0 and abs(d0 - d1) > 0.15:
            try:
                os.remove(tmp)
            except Exception:
                pass
            return False, "时长不一致 %.2fs → %.2fs" % (d0, d1)
        v0, a0, f0 = probe_tracks(ffprobe, path)
        v1, a1, f1 = probe_tracks(ffprobe, tmp)
        if (v0, a0) != (v1, a1):
            try:
                os.remove(tmp)
            except Exception:
                pass
            return False, "轨数不一致 %dV/%dA → %dV/%dA" % (v0, a0, v1, a1)
        if f0 and f1 and f0 != f1:
            try:
                os.remove(tmp)
            except Exception:
                pass
            return False, "帧数不一致 %d → %d" % (f0, f1)
    try:
        os.replace(tmp, path)
    except Exception as e:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return False, "替换失败：%s" % e
    return True, "%.1fs" % (time.time() - t0)


def collect(root, ep_filter=""):
    out = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if not d.startswith("_stale")]
        if ep_filter:
            rel = os.path.relpath(dp, root)
            if ep_filter not in rel:
                continue
        for f in fns:
            if f.lower().endswith(".mp4") and not f.endswith(".fs.tmp.mp4"):
                out.append(os.path.join(dp, f))
    return sorted(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真改（默认只预览）")
    ap.add_argument("--ep", default="", help="只处理路径含该子串的目录")
    ap.add_argument("--dir", default="", help="成片根目录，默认 rebuild-v4/成片输出")
    a = ap.parse_args()

    root = a.dir or os.path.join(SRC, "成片输出")
    if not os.path.isdir(root):
        print("找不到成片目录：%s" % root)
        return 2
    ffmpeg = find_ffmpeg()
    if a.apply and not ffmpeg:
        print("找不到 ffmpeg.exe，无法转封装")
        return 2

    files = collect(root, a.ep)
    print("目录：%s" % root)
    print("待检查 mp4：%d 个%s\n" % (len(files), "（预览模式，不改动）" if not a.apply else ""))

    need, already, failed, done = [], 0, [], 0
    for i, p in enumerate(files, 1):
        rel = os.path.relpath(p, root)
        if is_faststart(p):
            already += 1
            continue
        need.append(p)
        if not a.apply:
            print("  [要改] %s  (%.1f MB)" % (rel, os.path.getsize(p) / 1048576.0))
            continue
        ok, note = remux(ffmpeg, p)
        if ok:
            done += 1
            print("  [完成] %-58s %s" % (rel[:58], note))
        else:
            failed.append((rel, note))
            print("  [失败] %-58s %s" % (rel[:58], note))

    print("\n" + "-" * 62)
    print("已是 faststart：%d 个" % already)
    if not a.apply:
        print("需要转换：%d 个   → 加 --apply 执行" % len(need))
    else:
        print("已转换：%d 个   失败：%d 个" % (done, len(failed)))
        for rel, note in failed:
            print("   失败 %s：%s" % (rel, note))
    return 0


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""把已有成片片尾「回落成锚定图」的那一段剪掉（跨幕衔接的收尾清场）。

问题现象：每幕最后 1.5~2.0 秒，画面慢慢糊回**这一幕开场的那张脸**，于是下一幕
接着播就像倒回去。用户 2026-10-26 一句话总结：「每次截取的尾帧都还是相同的」。

根因（实测数据见 docs 与记忆）：`MiniMaxH3AddGuide(frame_idx=0)` 把第 0 帧钉成上一幕
末帧之后，末镜若与首镜**同景别 + 同主体 + 同机位**，模型会在片尾把画面拽回锚定图。
ACT-03 沿时间轴与锚定图的灰度差：t=0 5.7 → t=0.8 58.3（新内容）→ t=3.6 陡降 15.1
→ t=5.05 6.1（几乎等于锚定图）。这不是糊，是**重新解释回开场**。

判据：从 0.45s 起到片尾每 1/8 秒抽一帧，与参照图比灰度均值绝对差；M=最大差，
thr=max(22, M*0.55)，**从后往前找第一帧差 >= thr** 的那一刻 = 新内容末刻。
参照图默认用成片自己的第 0 帧（锚定图就是第 0 帧，实测差 5.8，等价且零依赖）；
给了 `--ep-root` 时优先用 `<剧集>/_first/ACT-xx.png`。

识别不到（整段回落 / 无回落 / 回落不足 --min-back / 新内容不到 40%）一律不动原文件。
通过校验才覆盖：时长接近期望、视频帧数 > 0。视频重编码一次（crf 18 视觉无损）。

用法（在 rebuild-v4 目录下）：

    python tools/trim_backfall.py                       # 预览：哪些能剪、能剪多少
    python tools/trim_backfall.py --apply               # 真剪（原地替换，先写 tmp）
    python tools/trim_backfall.py --apply --ep 第2集     # 只处理路径含「第2集」的目录
    python tools/trim_backfall.py --apply --dir D:/xxx/成片输出
    python tools/trim_backfall.py --apply --ep-root D:/剧集

安全策略：
1. 先写同目录 `<name>.tb.tmp.mp4`，校验通过才 os.replace 覆盖，否则原文件一字节不动；
2. 剪辑点留 0.08s 余量，避免末帧正好压在回落起点上；
3. 预览模式只读，不做任何写操作。
"""
import argparse
import glob
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)                     # rebuild-v4

FPS = 8.0          # 抽帧密度
LO = 0.45          # 起始采样点（开头锚定段本身没有新内容）
MAX_DIFF_FLOOR = 20.0   # 全片与参照图差都 <20 → 这幕本身是废片
THR_FLOOR = 22.0


def find_bin(name):
    exe = name + (".exe" if os.name == "nt" else "")
    for c in (os.path.join(SRC, "runtime", "ffmpeg", "bin", exe),
              r"D:\ffmpeg\bin\%s" % exe,
              r"C:\ffmpeg\bin\%s" % exe,
              shutil.which(name) or ""):
        if c and os.path.isfile(c):
            return c
    return ""


def probe_duration(ffprobe, path):
    try:
        r = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", path],
                           capture_output=True, text=True, timeout=60)
        return float((r.stdout or "").strip() or 0)
    except Exception:
        return 0.0


def probe_audio(ffprobe, path):
    try:
        r = subprocess.run([ffprobe, "-v", "error", "-select_streams", "a",
                            "-show_entries", "stream=index", "-of", "csv=p=0", path],
                           capture_output=True, text=True, timeout=60)
        return bool((r.stdout or "").strip())
    except Exception:
        return False


def probe_frames(ffprobe, path):
    try:
        r = subprocess.run([ffprobe, "-v", "error", "-count_frames",
                            "-select_streams", "v:0",
                            "-show_entries", "stream=nb_read_frames",
                            "-of", "default=nw=1:nk=1", path],
                           capture_output=True, text=True, timeout=180)
        return int((r.stdout or "0").strip() or 0)
    except Exception:
        return 0


def imread_u(p):
    import cv2
    import numpy as np
    return cv2.imdecode(np.fromfile(p, dtype=np.uint8), cv2.IMREAD_COLOR)


def gray_diff(a, b):
    import cv2
    import numpy as np
    ga = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY)
    gb = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY)
    if ga.shape != gb.shape:
        gb = cv2.resize(gb, (ga.shape[1], ga.shape[0]), interpolation=cv2.INTER_AREA)
    return float(np.abs(ga.astype(np.int16) - gb.astype(np.int16)).mean())


def grab_one(ffmpeg, video, t, dst):
    r = subprocess.run([ffmpeg, "-y", "-v", "error", "-ss", "%.3f" % t,
                        "-i", video, "-frames:v", "1", dst],
                       capture_output=True, text=True, timeout=180)
    return r.returncode == 0 and os.path.isfile(dst)


def tail_new_content_t(ffmpeg, video, anchor, dur):
    """返回 (t_new 或 None, info)。t_new = 仍属新内容的最后一刻。"""
    ag = imread_u(anchor)
    if ag is None:
        return None, {"why": "anchor_unreadable"}
    if not dur or dur < 1.2:
        return None, {"why": "too_short"}
    t_hi = dur - 0.02
    if t_hi - LO < 0.8:
        return None, {"why": "too_short"}
    tmpd = tempfile.mkdtemp(prefix="tb_")
    try:
        r = subprocess.run([ffmpeg, "-y", "-v", "error", "-ss", "%.3f" % LO,
                            "-t", "%.3f" % (t_hi - LO), "-i", video,
                            "-vf", "fps=%g" % FPS, os.path.join(tmpd, "f%04d.png")],
                           capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            return None, {"why": "grab_fail"}
        files = sorted(glob.glob(os.path.join(tmpd, "f*.png")))
        if len(files) < 4:
            return None, {"why": "grab_fail"}
        seq = []
        for i, p in enumerate(files):
            im = imread_u(p)
            if im is None:
                continue
            seq.append((LO + i / FPS, gray_diff(im, ag)))
        if len(seq) < 4:
            return None, {"why": "grab_fail"}
        m = max(d for _t, d in seq)
        if m < MAX_DIFF_FLOOR:
            return None, {"why": "all_similar", "M": round(m, 1)}
        thr = max(THR_FLOOR, m * 0.55)
        t_new = None
        for t, d in reversed(seq):
            if d >= thr:
                t_new = t
                break
        if t_new is None:
            return None, {"why": "all_back", "M": round(m, 1), "thr": round(thr, 1)}
        if t_new < t_hi * 0.40:
            return None, {"why": "all_back", "M": round(m, 1), "thr": round(thr, 1),
                          "t_new": round(t_new, 2)}
        return t_new, {"why": "ok", "M": round(m, 1), "thr": round(thr, 1),
                       "back": round(t_hi - t_new, 2), "n": len(seq)}
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)


def pick_anchor(ffmpeg, video, tmpd, ep_root):
    """优先用剧集目录里的 _first/ACT-xx.png（真锚定图），否则用成片自己的第 0 帧。"""
    stem = os.path.basename(video)
    epname = os.path.basename(os.path.dirname(video))
    m = None
    for tok in stem.replace("-", "_").split("_"):
        if tok.upper().startswith("ACT") and tok[3:].isdigit():
            m = "ACT-%02d" % int(tok[3:])
            break
    if not m:
        for tok in stem.split("_"):
            t = tok.strip()
            if t.upper().startswith("ACT-") and t[4:].isdigit():
                m = "ACT-%02d" % int(t[4:])
                break
    if m and ep_root:
        cand = os.path.join(ep_root, epname, "_first", m + ".png")
        if os.path.isfile(cand):
            return cand, "锚定图"
    f0 = os.path.join(tmpd, "f0.png")
    if grab_one(ffmpeg, video, 0.0, f0):
        return f0, "首帧"
    return None, "无"


def trim_one(ffmpeg, ffprobe, path, ep_root, min_back, dry):
    """返回 (状态, 说明)。状态：trim / skip / fail"""
    dur = probe_duration(ffprobe, path)
    if not dur:
        return "fail", "读不到时长"
    tmpd = tempfile.mkdtemp(prefix="tb1_")
    try:
        anchor, kind = pick_anchor(ffmpeg, path, tmpd, ep_root)
        if not anchor:
            return "skip", "抽不到参照帧"
        t_new, info = tail_new_content_t(ffmpeg, path, anchor, dur)
        if t_new is None:
            return "skip", "%s（参照=%s）" % (info.get("why"), kind)
        keep = min(t_new + 0.08, dur - 0.06)
        back = dur - keep
        if back < min_back:
            return "skip", "回落仅 %.2fs，不值得剪" % back
        if keep < 1.0:
            return "skip", "剪后只剩 %.2fs，太短" % keep
        desc = "%.2fs→%.2fs  剪掉 %.2fs（参照=%s，M=%s thr=%s）" % (
            dur, keep, back, kind, info.get("M"), info.get("thr"))
        if dry:
            return "trim", desc
        # 真剪
        tmp = path + ".tb.tmp.mp4"
        try:
            os.remove(tmp)
        except Exception:
            pass
        has_a = probe_audio(ffprobe, path)
        cmd = [ffmpeg, "-y", "-v", "error", "-i", path, "-t", "%.3f" % keep,
               "-c:v", "libx264", "-crf", "18", "-preset", "veryfast",
               "-pix_fmt", "yuv420p"]
        cmd += (["-c:a", "aac", "-b:a", "160k"] if has_a else ["-an"])
        cmd += ["-movflags", "+faststart", tmp]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if r.returncode != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) < 10240:
            try:
                os.remove(tmp)
            except Exception:
                pass
            err = ((r.stderr or "").strip().splitlines() or ["编码失败"])[-1][:120]
            return "fail", err
        nd = probe_duration(ffprobe, tmp)
        nf = probe_frames(ffprobe, tmp)
        if nf <= 0 or abs(nd - keep) > 0.20:
            try:
                os.remove(tmp)
            except Exception:
                pass
            return "fail", "校验不过：期望 %.2fs，得到 %.2fs / %d 帧" % (keep, nd, nf)
        os.replace(tmp, path)
        return "trim", desc + "  实得 %.2fs %d帧" % (nd, nf)
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)


def collect(root, ep_filter=""):
    out = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if not d.startswith("_stale") and not d.startswith(".")]
        if ep_filter:
            if ep_filter not in os.path.relpath(dp, root):
                continue
        for f in fns:
            if f.lower().endswith(".mp4") and ".tmp.mp4" not in f:
                out.append(os.path.join(dp, f))
    return sorted(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真剪（默认只预览）")
    ap.add_argument("--ep", default="", help="只处理路径含该子串的目录")
    ap.add_argument("--dir", default="", help="成片根目录，默认 rebuild-v4/成片输出")
    ap.add_argument("--ep-root", default="", help="剧集根目录（找 _first/ACT-xx.png 当参照）")
    ap.add_argument("--min-back", type=float, default=0.55, help="回落短于多少秒就不剪")
    a = ap.parse_args()

    root = a.dir or os.path.join(SRC, "成片输出")
    if not os.path.isdir(root):
        print("找不到成片目录：%s" % root)
        return 2
    ffmpeg, ffprobe = find_bin("ffmpeg"), find_bin("ffprobe")
    if not ffmpeg or not ffprobe:
        print("找不到 ffmpeg/ffprobe，无法处理")
        return 2
    try:
        import cv2  # noqa: F401
    except Exception:
        print("当前 Python 没有 cv2，换系统 Python 3.12 跑")
        return 2

    files = collect(root, a.ep)
    print("目录：%s" % root)
    print("参照：%s" % (("剧集 _first 优先，回退首帧 · " + a.ep_root) if a.ep_root else "成片自己的第 0 帧"))
    print("待检查 mp4：%d 个%s\n" % (len(files), "" if a.apply else "（预览模式，不改动）"))

    n_trim = n_skip = n_fail = 0
    saved = 0.0
    for i, p in enumerate(files, 1):
        rel = os.path.relpath(p, root)
        st, desc = trim_one(ffmpeg, ffprobe, p, a.ep_root, a.min_back, not a.apply)
        if st == "trim":
            n_trim += 1
            if a.apply:
                saved += 0
            print("  [%s] %s  %s" % ("已剪" if a.apply else "可剪", rel, desc))
        elif st == "skip":
            n_skip += 1
            if a.ep:
                print("  [跳过] %s  %s" % (rel, desc))
        else:
            n_fail += 1
            print("  [失败] %s  %s" % (rel, desc))
    print()
    print("可剪/已剪 %d · 跳过 %d · 失败 %d" % (n_trim, n_skip, n_fail))
    if not a.apply and n_trim:
        print("确认无误后加 --apply 真剪（原地替换，失败自动保留原文件）")
    return 0


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""
按「镜头」切分视频，抽代表帧 + 拼对照表，用于反推提示词。

用法：
  python tools/scene_shots.py <视频> [--out 目录] [--thr 0.32] [--min 0.5]
                             [--grid 4x4] [--max 64] [--every 0]

设计要点：
  · 场景检测走 lavfi `select='gt(scene,THR)',metadata=print`，只解析 pts_time
  · 代表帧取每镜「中点」，避开转场糊帧和首帧暗场
  · 短于 --min 的碎镜合并进前一镜（短剧里闪白、闪黑、快切残片很多）
  · 拼图另出一张，编号与 shots.json 对应，便于一次性通览
  · `--every N` 改为每 N 秒等距抽（场景检测失效时用，如长镜头/手持晃动）
"""
import argparse
import json
import os
import re
import subprocess
import sys

FF = r"D:\ffmpeg\bin\ffmpeg.exe"
FP = r"D:\ffmpeg\bin\ffprobe.exe"


def run(args, **kw):
    return subprocess.run(args, capture_output=True, **kw)


def probe(video):
    r = run([FP, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height,r_frame_rate,codec_name",
             "-show_entries", "format=duration,size,bit_rate",
             "-of", "json", video])
    j = json.loads(r.stdout.decode("utf-8", "ignore") or "{}")
    st = (j.get("streams") or [{}])[0]
    fm = j.get("format") or {}
    num, _, den = (st.get("r_frame_rate") or "0/1").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 0.0
    return {
        "w": int(st.get("width") or 0), "h": int(st.get("height") or 0),
        "fps": round(fps, 3), "codec": st.get("codec_name") or "",
        "dur": float(fm.get("duration") or 0),
        "size": int(fm.get("size") or 0),
        "bitrate": int(fm.get("bit_rate") or 0),
    }


def scene_times(video, thr):
    """返回 scene_score > thr 的时间点（秒）"""
    vf = "select='gt(scene\\,%s)',metadata=print:file=-" % thr
    r = run([FF, "-hide_banner", "-loglevel", "info", "-i", video,
             "-an", "-vf", vf, "-f", "null", "-"])
    txt = (r.stdout or b"").decode("utf-8", "ignore") + (r.stderr or b"").decode("utf-8", "ignore")
    out, cur = [], None
    for line in txt.splitlines():
        m = re.search(r"pts_time:([0-9.]+)", line)
        if m:
            cur = float(m.group(1))
            continue
        m = re.search(r"lavfi\.scene_score=([0-9.]+)", line)
        if m and cur is not None:
            out.append((cur, float(m.group(1))))
            cur = None
    return out


def build_segments(dur, cuts, every=0, min_len=0.5):
    """把切点整理成 [(start, end, score)]"""
    if every > 0:
        segs, t = [], 0.0
        while t < dur - 0.05:
            segs.append([t, min(t + every, dur), 0.0])
            t += every
        return segs
    marks = [(0.0, 0.0)] + [c for c in cuts if 0.05 < c[0] < dur - 0.05] + [(dur, 0.0)]
    segs = []
    for i in range(len(marks) - 1):
        segs.append([marks[i][0], marks[i + 1][0], marks[i + 1][1]])
    # 合并过短镜头
    merged = []
    for s in segs:
        if merged and (s[1] - s[0]) < min_len:
            merged[-1][1] = s[1]
        else:
            merged.append(s)
    return merged


def grab(video, t, out_png):
    """在 t 秒处取一帧（准确 seek：先快速定位到 t-1，再精确）"""
    for ss in (max(0.0, t), max(0.0, t - 0.4)):
        r = run([FF, "-hide_banner", "-loglevel", "error", "-y",
                 "-ss", "%.3f" % ss, "-i", video, "-frames:v", "1",
                 "-q:v", "2", out_png])
        if r.returncode == 0 and os.path.exists(out_png) and os.path.getsize(out_png) > 2048:
            return True
    return False


def make_sheet(frame_dir, rows, out_dir, cols=4, cell_w=440, page_cap=20):
    """用 Pillow 拼对照表：格子上方标注 #序号 + 起止时间，便于按时间轴读图"""
    from PIL import Image, ImageDraw, ImageFont
    rows = [r for r in rows if r.get("frame")]
    if not rows:
        return []
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 19)
    except Exception:
        font = ImageFont.load_default()
    pad, bar = 6, 30
    made = []
    pages = [rows[i:i + page_cap] for i in range(0, len(rows), page_cap)]
    for pi, page in enumerate(pages, 1):
        imgs = []
        for r in page:
            p = os.path.join(frame_dir, r["frame"])
            try:
                im = Image.open(p).convert("RGB")
            except Exception:
                continue
            h = max(1, int(im.height * cell_w / float(im.width)))
            imgs.append((r, im.resize((cell_w, h), Image.LANCZOS), h))
        if not imgs:
            continue
        ch = max(h for _, _, h in imgs) + bar + pad
        rows_n = (len(imgs) + cols - 1) // cols
        sheet = Image.new("RGB", (cols * (cell_w + pad) + pad, rows_n * (ch + pad) + pad),
                          (18, 18, 18))
        dr = ImageDraw.Draw(sheet)
        for i, (r, im, h) in enumerate(imgs):
            cx = pad + (i % cols) * (cell_w + pad)
            cy = pad + (i // cols) * (ch + pad)
            sheet.paste(im, (cx, cy + bar))
            dr.text((cx + 3, cy + 5),
                    "#%02d  %.2f-%.2fs (%.2f)" % (r["idx"], r["start"], r["end"], r["dur"]),
                    font=font, fill=(255, 214, 60))
        name = "contact_sheet.jpg" if len(pages) == 1 else "contact_sheet_%d.jpg" % pi
        out = os.path.join(out_dir, name)
        sheet.save(out, quality=88)
        made.append(name)
    return made


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("--out", default="")
    ap.add_argument("--thr", type=float, default=0.32)
    ap.add_argument("--min", type=float, default=0.5)
    ap.add_argument("--every", type=float, default=0.0)
    ap.add_argument("--grid", default="4x4")
    ap.add_argument("--max", type=int, default=0,
                    help="最多抽多少帧，0=不限。超限时按等距抽样，时间轴不连续")
    ap.add_argument("--no-sheet", action="store_true")
    a = ap.parse_args()

    if not os.path.exists(a.video):
        print("找不到视频：%s" % a.video)
        return 2
    info = probe(a.video)
    base = os.path.splitext(os.path.basename(a.video))[0]
    out = a.out or os.path.join(os.path.dirname(os.path.abspath(a.video)),
                                "_shots_" + base)
    fdir = os.path.join(out, "frames")
    os.makedirs(fdir, exist_ok=True)

    print("视频  %s" % base)
    print("规格  %dx%d  %.3ffps  %s  %.2f 秒  %.1f MB"
          % (info["w"], info["h"], info["fps"], info["codec"],
             info["dur"], info["size"] / 1048576))

    cuts = [] if a.every > 0 else scene_times(a.video, a.thr)
    segs = build_segments(info["dur"], cuts, a.every, a.min)
    sampled = False
    if a.max and len(segs) > a.max:
        print("⚠ 镜头 %d 个超过 --max %d，改为等距抽样（时间轴不再连续）"
              % (len(segs), a.max))
        step = len(segs) / float(a.max)
        segs = [segs[int(i * step)] for i in range(a.max)]
        sampled = True
    print("切点  %d 个 → 有效镜头 %d 个" % (len(cuts), len(segs)))

    rows, names = [], []
    for i, (s, e, score) in enumerate(segs, 1):
        mid = s + (e - s) / 2.0
        png = os.path.join(fdir, "shot_%03d.jpg" % i)
        ok = grab(a.video, mid, png)
        rows.append({"idx": i, "start": round(s, 3), "end": round(e, 3),
                     "dur": round(e - s, 3), "mid": round(mid, 3),
                     "score": round(score, 4),
                     "frame": os.path.basename(png) if ok else None})
        if ok:
            names.append(os.path.basename(png))
        print("  #%02d  %6.2f → %6.2f  (%.2fs)  score=%.2f  %s"
              % (i, s, e, e - s, score, "OK" if ok else "抽帧失败"))

    sheets = []
    if not a.no_sheet:
        try:
            gc, gr = (a.grid or "4x4").lower().split("x")
            cols, gro = max(1, int(gc)), max(1, int(gr))
        except Exception:
            cols, gro = 4, 5
        sheets = make_sheet(fdir, rows, out, cols=cols, page_cap=cols * gro)

    meta = {"video": os.path.abspath(a.video), "probe": info,
            "thr": a.thr, "min_len": a.min, "every": a.every,
            "sampled": sampled, "shots": rows, "sheets": sheets}
    with open(os.path.join(out, "shots.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    print("\n输出  %s" % out)
    print("      shots.json / frames/ / %s" % ("、".join(sheets) or "（未生成拼图）"))
    times = [r["dur"] for r in rows]
    if times:
        ts = sorted(times)
        print("镜头时长  最短 %.2fs  中位 %.2fs  最长 %.2fs%s"
              % (ts[0], ts[len(ts) // 2], ts[-1],
                 "  合计 %.1fs（已抽样，不代表全片）" % sum(times) if sampled
                 else "  合计 %.1fs" % sum(times)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

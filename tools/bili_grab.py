# -*- coding: utf-8 -*-
"""
从 B 站抓指定区间的片段（不整片下载），用于抽帧分析。

用法：
  python tools/bili_grab.py <BV号|URL> [--p 1] [--start 0] [--dur 600]
                            [--qn 80] [--out 目录] [--cookie SESSDATA值]
                            [--list]           只列分P，不下载
                            [--probe]          只探清晰度，不下载

为什么不用 yt-dlp：
  本机 yt-dlp 解析 www.bilibili.com 网页那步会卡死（curl 同一 URL 0.45s 就 200），
  所以直接走 api.bilibili.com 拿 playurl + ffmpeg 按区间拉流。
  免登录 qn 上限 64（480P）；带 --cookie 后才可能给 80/112。

要点：
  · playurl 返回 DASH（音视频分离），要各拉一次再用 -c copy 合并
  · `-ss` 放在 -i 之前，ffmpeg 走 HTTP Range 只取需要的那段（实测有效）
  · Referer 必须带，否则 403；`-user_agent` 必须像浏览器
  · URL 有 ~2 小时有效期，过期要重新取
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

FF = r"D:\ffmpeg\bin\ffmpeg.exe"
CURL = "curl"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
API = "https://api.bilibili.com"


def api(path, params, cookie="", referer="https://www.bilibili.com/"):
    """用 curl 取 JSON。
    ⚠️ 不能用 urllib：本机系统代理是 127.0.0.1:63124，Python 的 HTTPS 请求会卡死
    （ProxyHandler({}) 也救不了，curl --noproxy 才能通）。"""
    u = API + path + "?" + urllib.parse.urlencode(params)
    cmd = [CURL, "-s", "--noproxy", "*", "-m", "25", "-A", UA,
           "-H", "Referer: " + referer]
    if cookie:
        cmd += ["-H", "Cookie: " + (("SESSDATA=" + cookie) if "=" not in cookie else cookie)]
    cmd.append(u)
    r = subprocess.run(cmd, capture_output=True)
    body = (r.stdout or b"").decode("utf-8", "ignore").strip()
    if not body:
        raise RuntimeError("curl 返回空（exit %s）：%s"
                           % (r.returncode, (r.stderr or b"").decode("utf-8", "ignore")[:200]))
    return json.loads(body)


def parse_bvid(s):
    m = re.search(r"(BV[0-9A-Za-z]{10})", s or "")
    if m:
        return m.group(1)
    if re.fullmatch(r"\d+", s or ""):
        return s
    raise SystemExit("认不出 BV 号：%s" % s)


def grab_stream(url, start, dur, out, referer):
    """ffmpeg 拉 [start, start+dur) 到 out（-c copy，不转码）"""
    a = [FF, "-hide_banner", "-loglevel", "error", "-y",
         "-user_agent", UA, "-headers", "Referer: " + referer + "\r\n"]
    if start > 0:
        a += ["-ss", "%.3f" % start]
    a += ["-i", url, "-t", "%.3f" % dur, "-c", "copy"]
    a += ["-avoid_negative_ts", "make_zero", out]
    r = subprocess.run(a, capture_output=True)
    err = (r.stderr or b"").decode("utf-8", "ignore").strip()
    if r.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) < 4096:
        return False, err[-400:]
    return True, ""


def merge(v, a, out):
    if not a:
        os.replace(v, out)
        return True
    r = subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-y",
                        "-i", v, "-i", a, "-c", "copy", "-map", "0:v:0", "-map", "1:a:0",
                        "-movflags", "+faststart", out], capture_output=True)
    return r.returncode == 0 and os.path.exists(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("target")
    ap.add_argument("--p", type=int, default=1)
    ap.add_argument("--start", type=float, default=0.0)
    ap.add_argument("--dur", type=float, default=600.0)
    ap.add_argument("--qn", type=int, default=80)
    ap.add_argument("--out", default="")
    ap.add_argument("--cookie", default="")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--probe", action="store_true")
    a = ap.parse_args()

    bvid = parse_bvid(a.target)
    try:
        v = api("/x/web-interface/view", {"bvid": bvid}, a.cookie)["data"]
    except Exception as e:
        raise SystemExit("取视频信息失败：%s" % e)
    print("《%s》  UP %s  %.2f 小时 / %d 分P"
          % (v["title"], v["owner"]["name"], v["duration"] / 3600, v["videos"]))

    pages = api("/x/player/pagelist", {"bvid": bvid, "jsonp": "jsonp"}, a.cookie).get("data") or []
    if a.list:
        for i, p in enumerate(pages, 1):
            print("  P%-2d cid=%-13s %5.1f 分钟  %s" % (i, p["cid"], p["duration"] / 60, p["part"]))
        return 0
    if not (1 <= a.p <= len(pages)):
        raise SystemExit("--p 超出范围（共 %d 个）" % len(pages))
    cid = pages[a.p - 1]["cid"]
    print("分P    P%d  cid=%s  %.1f 分钟  %s"
          % (a.p, cid, pages[a.p - 1]["duration"] / 60, pages[a.p - 1]["part"]))

    referer = "https://www.bilibili.com/video/%s" % bvid
    pu = api("/x/player/playurl",
             {"bvid": bvid, "cid": cid, "qn": a.qn, "fnval": 4048, "fourk": 1},
             a.cookie, referer)
    if pu.get("code") != 0:
        raise SystemExit("playurl 失败：code=%s %s" % (pu.get("code"), pu.get("message")))
    d = pu["data"]
    dash = d.get("dash") or {}
    vids = dash.get("video") or []
    if not vids:
        raise SystemExit("没有 DASH 视频流（可能是老格式，需另行处理）")
    vpick = ([x for x in vids if str(x.get("codecs", "")).startswith("avc1")] or vids)[0]
    auds = dash.get("audio") or []
    apick = sorted(auds, key=lambda x: -(x.get("bandwidth") or 0))[0] if auds else None
    print("画质    %sx%s  id=%s  %s   （qn 请求 %d，实给 %s）"
          % (vpick["width"], vpick["height"], vpick.get("id"),
             str(vpick.get("codecs"))[:12], a.qn, d.get("quality")))
    if a.probe:
        return 0

    outdir = a.out or os.path.join(os.path.expanduser("~"), "Desktop",
                                   "_B站_%s_P%d" % (bvid, a.p))
    os.makedirs(outdir, exist_ok=True)
    base = os.path.join(outdir, "%s_P%d_%d-%ds.mp4" % (bvid, a.p, int(a.start), int(a.start + a.dur)))
    tv = os.path.join(outdir, "_v.tmp.mp4")
    ta = os.path.join(outdir, "_a.tmp.mp4")

    t0 = time.time()
    print("拉取    %.1fs ~ %.1fs（%.1f 分钟）…" % (a.start, a.start + a.dur, a.dur / 60))
    ok, err = grab_stream(vpick["baseUrl"], a.start, a.dur, tv, referer)
    if not ok:
        print("  主 URL 失败：%s" % err)
        for bu in (vpick.get("backupUrl") or [])[:2]:
            print("  换备用地址…")
            ok, err = grab_stream(bu, a.start, a.dur, tv, referer)
            if ok:
                break
    if not ok:
        raise SystemExit("视频流拉取失败")
    have_a = False
    if apick:
        have_a, aerr = grab_stream(apick["baseUrl"], a.start, a.dur, ta, referer)
        if not have_a:
            print("  音频失败（继续出无声片）：%s" % aerr)
    if not merge(tv, ta if have_a else None, base):
        raise SystemExit("合并失败")
    for f in (tv, ta):
        try:
            os.remove(f)
        except OSError:
            pass
    sz = os.path.getsize(base)
    print("\n完成  %s" % base)
    print("      %.1f MB / 耗时 %.0fs / %s"
          % (sz / 1048576, time.time() - t0, "含音轨" if have_a else "无音轨"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

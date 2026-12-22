# -*- coding: utf-8 -*-
"""等渲染全部跑完后，自动重建交付版（dist + exe + zip）并做静态验收。

为什么需要它：渲染要 3~4 小时，渲染时打包会跟 ffmpeg 抢磁盘 IO，
而且 `modules/render_progress.json` 正在被改写，复制进去就是脏断点。
所以由它盯着 `/api/render/status`，确认 `running=False` 且本批 `done>=total`
（连续 3 次确认，防止幕间瞬间空档误判）后再动手。

用法（在 rebuild-v4 目录下）：
    python tools/post_render_build.py                  # 等渲染结束再打包（最多 6 小时）
    python tools/post_render_build.py --now             # 不等，立刻打包
    python tools/post_render_build.py --port 7879 --max-wait 360

产出：
    <工作空间>/dist/欧布布漫剧工作台_v4/          ← 绿色版目录
    <工作空间>/dist/欧布布漫剧工作台_v4_桌面版.zip ← 桌面版压缩包

注意：本脚本**不做** exe 冒烟启动。冒烟会往 dist 里写
`config/current_episode.json` / `logs/*.log`，带本机绝对路径，必须清掉再重打一遍；
那一步留给人看着跑（见 docs/分发版使用说明.md 与 MEMORY 里的两条纪律）。
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)                      # rebuild-v4
SPACE = os.path.dirname(os.path.dirname(SRC))
DIST_ROOT = os.path.join(SPACE, "dist")
OUT = os.path.join(DIST_ROOT, "欧布布漫剧工作台_v4")
LOG = os.path.join(SRC, "logs", "post_build.log")

# 交付版 server.py 必须带上的本轮改动
MARKERS = ["_tail_new_content_t", "_trim_backfall", "_scene_keys",
           "max_back=0.10", "MiniMaxH3AddGuide",
           # 2026-10-26 20:5x：_first_dir 同名覆盖修掉后，导出按钮才不再 500
           "_anchor_dir",
           # 启动指令模板不再教豆包写废弃的尾帧槽，且按 05 的中文版式
           "末镜必须与第一镜换构图", "05-提示词正文硬性规则",
           # 音乐工坊：ACE-Step 双引擎 + 独立音乐库（不绑剧集）
           "GJJ_AudioAceMusicGenerator", "MUSIC_ENGINES", "_music_write_meta",
           # 2026-10-27：片尾回落剪裁改成开关（默认关＝成片保留原始时长）
           "_trim_backfall_on",
           # 2026-11-05：KICKOFF 加了禁忌段与「过肩单人五参数」，05 新增第九节 76 条
           "过肩单人五参数", "下缘三分之一留空",
           # 2026-11-18：接入东旭真人分镜规范的调度层（references/11），KICKOFF 加第 8 条八项
           "空间调度与机位几何", "整幕只有一个「镜头角度」字段"]

# 前端标记：verify 以前只看 server.py，导致「后端新、前端旧」的包能过验收
# （2026-10-26 23:49 加了音乐接口 404 提示，23:11 打的包就漏了它）。
UI_MARKERS = [
    "音乐工坊",                       # 左侧导航入口
    "后端还没有音乐接口",              # /api/music/gen 404 时的专用提示
    "musLyrics", "musSecs",           # 音乐工坊表单
    "actPosterUrl",                   # 封面按 mtime 复用
    "musReuse",                       # 音乐库「回填参数」
]

SECRET_RE = re.compile(r"(sk-[A-Za-z0-9]{16,}|eyJhbGciOi[A-Za-z0-9_\-\.]{20,})")


def log(msg):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def status(port):
    """读渲染状态。必须绕开系统代理，否则 Clash 会返 502。"""
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request("http://127.0.0.1:%d/api/render/status" % port)
    with op.open(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def wait_render(port, max_wait_min, expect_acts):
    deadline = time.time() + max_wait_min * 60
    calm = 0
    last_line = ""
    while time.time() < deadline:
        try:
            d = status(port)
        except Exception as e:
            log("⚠️ 读渲染状态失败（%s），30 秒后重试" % e)
            time.sleep(30)
            continue
        running = bool(d.get("running"))
        done = int(d.get("done") or 0)
        total = int(d.get("total") or 0)
        cur = d.get("current")
        line = "running=%s current=%s done=%s/%s" % (running, cur, done, total)
        if line != last_line:                    # 只在变化时打日志，别刷屏
            log("📊 " + line)
            last_line = line
        need = expect_acts if expect_acts else total
        if (not running) and total > 0 and done >= min(need, total):
            calm += 1
            if calm >= 3:
                log("✅ 渲染已结束（连续 3 次确认 done=%d/%d，running=False）" % (done, total))
                return True
        else:
            calm = 0
        time.sleep(20)
    log("⌛ 等待超时（%d 分钟）→ 仍继续打包，请人工确认渲染是否还在跑" % max_wait_min)
    return False


def run(cmd, tag):
    """跑一条构建命令，输出同时进 stdout 与日志文件。"""
    log("▶ %s" % " ".join(cmd))
    t0 = time.time()
    p = subprocess.Popen(cmd, cwd=SRC, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True,
                         encoding="utf-8", errors="replace")
    for ln in p.stdout:
        ln = ln.rstrip()
        if ln:
            print("   " + ln, flush=True)
    p.wait()
    dt = time.time() - t0
    if p.returncode != 0:
        log("❌ %s 失败（exit=%s，%.1f 秒）" % (tag, p.returncode, dt))
        return False
    log("✅ %s 完成（%.1f 秒）" % (tag, dt))
    return True


def verify():
    """静态验收：改动在不在、凭证清没清、本机数据有没有混进去。"""
    log("🔍 静态验收")
    bad = []

    sp = os.path.join(OUT, "server.py")
    if not os.path.isfile(sp):
        return ["交付版缺少 server.py"]
    txt = open(sp, encoding="utf-8", errors="replace").read()
    for m in MARKERS:
        if m not in txt:
            bad.append("server.py 缺少标记：%s" % m)
    log("   server.py %d 行，标记 %d/%d 命中" % (txt.count("\n") + 1,
                                              sum(1 for m in MARKERS if m in txt), len(MARKERS)))

    # 前端也要验：只验后端会让「后端新、前端旧」的包静默通过
    ih = os.path.join(OUT, "static", "index.html")
    if not os.path.isfile(ih):
        bad.append("交付版缺少 static/index.html")
    else:
        h = open(ih, encoding="utf-8", errors="replace").read()
        miss = [m for m in UI_MARKERS if m not in h]
        for m in miss:
            bad.append("index.html 缺少标记：%s" % m)
        log("   index.html %.0f KB，标记 %d/%d 命中%s"
            % (len(h.encode()) / 1024, len(UI_MARKERS) - len(miss), len(UI_MARKERS),
               "" if not miss else "，缺 " + "、".join(miss)))

    # 本机数据 / 凭证
    for rel in ("config/current_episode.json", "modules/render_progress.json",
                "config/act_sigs.json"):
        if os.path.isfile(os.path.join(OUT, rel)):
            bad.append("残留本机数据：%s" % rel)

    scan = [os.path.join(OUT, "server.py")]
    for sub in ("config", "modules"):
        d = os.path.join(OUT, sub)
        if os.path.isdir(d):
            for root, _dirs, files in os.walk(d):
                for f in files:
                    if f.endswith((".json", ".md", ".txt", ".bat")):
                        scan.append(os.path.join(root, f))
    hits = []
    for p in scan:
        try:
            s = open(p, encoding="utf-8", errors="ignore").read()
        except Exception:
            continue
        if SECRET_RE.search(s):
            hits.append(os.path.relpath(p, OUT))
    if hits:
        bad.append("疑似残留凭证：%s" % ", ".join(hits[:5]))
    log("   扫描 %d 个文件找凭证 → %s" % (len(scan), "有残留" if hits else "干净"))

    # 体积
    n = 0
    size = 0
    for root, _dirs, files in os.walk(OUT):
        for f in files:
            n += 1
            try:
                size += os.path.getsize(os.path.join(root, f))
            except Exception:
                pass
    log("   目录 %d 个文件 / %.0f MB" % (n, size / 1024 / 1024))
    if size < 100 * 1024 * 1024:
        bad.append("产物过小（%.0f MB），可能没带运行时" % (size / 1024 / 1024))

    zp = os.path.join(DIST_ROOT, "欧布布漫剧工作台_v4_桌面版.zip")
    if not os.path.isfile(zp):
        bad.append("没有桌面版 zip")
    else:
        zs = os.path.getsize(zp) / 1024 / 1024
        log("   zip %.0f MB（%s）" % (zs, time.strftime("%H:%M:%S",
                                                      time.localtime(os.path.getmtime(zp)))))
        if zs < 100:
            bad.append("zip 过小（%.0f MB）" % zs)

    exe = os.path.join(OUT, "欧布布漫剧工作台.exe")
    if not os.path.isfile(exe):
        bad.append("缺少 欧布布漫剧工作台.exe")
    else:
        log("   exe %.1f MB" % (os.path.getsize(exe) / 1024 / 1024))
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=7879)
    ap.add_argument("--max-wait", type=int, default=360, help="最长等待分钟数")
    ap.add_argument("--expect-acts", type=int, default=0,
                    help="本批幕数，0=以状态里的 total 为准")
    ap.add_argument("--now", action="store_true", help="不等渲染，立刻打包")
    ap.add_argument("--skip-exe", action="store_true")
    a = ap.parse_args()

    log("=" * 60)
    log("自动打包启动 pid=%s，日志 %s" % (os.getpid(), LOG))
    if a.now:
        log("⏭ --now：跳过等待")
    else:
        wait_render(a.port, a.max_wait, a.expect_acts)

    py = sys.executable
    ok = run([py, os.path.join("tools", "build_dist.py"), "--with-runtime"], "build_dist")
    if ok and not a.skip_exe:
        ok = run([py, os.path.join("tools", "build_exe.py"), "--zip"], "build_exe")
    if not ok:
        log("❌ 构建中断，未生成可用产物")
        return 2

    bad = verify()
    if bad:
        log("❌ 验收不通过：")
        for b in bad:
            log("   - " + b)
        return 3
    log("🎉 全部完成，交付版已更新：%s" % DIST_ROOT)
    log("   下一步（人工）：冒烟启动 exe → 清 _smoke.log/config/current_episode.json/logs/*.log → 重跑本脚本 --now")
    return 0


if __name__ == "__main__":
    sys.exit(main())

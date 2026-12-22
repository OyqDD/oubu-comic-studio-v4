# -*- coding: utf-8 -*-
"""命令行跑「小说 → 分镜包」五层管线（本机 Strata）。
用法：
  python tools/novel_pipeline_cli.py --novel <原文.txt> --ep 99 --acts 4 --style 真人写实
可选 --out <目录>（默认 工作空间/_gen/ep{ep}_{acts}幕） --resume 续跑上次中断的目录
"""
import argparse
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "core"))

from core import local_storyboard as ls  # noqa: E402
from core import novel_pipeline as nvp  # noqa: E402


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--novel", required=True)
    ap.add_argument("--ep", default="99")
    ap.add_argument("--acts", type=int, default=4)
    ap.add_argument("--style", default="真人写实")
    ap.add_argument("--out", default="")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--prev", default="", help="上一集生成目录（续集：继承资产图号/外形/状态台账/末幕摘要）")
    a = ap.parse_args()
    novel = open(a.novel, encoding="utf-8").read()
    out_dir = a.out or os.path.join(ROOT, "..", "..", "_gen", "ep%s_%d幕" % (a.ep, a.acts))
    out_dir = os.path.abspath(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    params = {"novel": novel, "ep": a.ep, "n_acts": a.acts, "style": a.style,
              "llm": "qwen4-local", "resume": a.resume, "prev_dir": a.prev}
    job, err = nvp.start_job(params, out_dir, ls.strata_chat)
    if not job:
        print("启动失败：", err)
        return 2
    jid = job["job_id"]
    seen = 0
    while True:
        time.sleep(3)
        j = nvp.get_job(jid)
        logs = j.get("logs") or []
        for ln in logs[seen:]:
            print(ln, flush=True)
        seen = len(logs)
        if j.get("status") != "running":
            print("STATUS:", j.get("status"), j.get("error") or "")
            res = j.get("result") or {}
            if res:
                print("RESULT:", {k: res.get(k) for k in ("json_path", "check_package", "check_storyboard", "placeholders", "acts", "rounds", "seconds")})
            return 0 if j.get("status") == "done" and (res.get("check_package") or {}).get("error") == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""彻底摘掉一幕的尾帧接力：删正文里的尾帧引用句 + 删 refs 里的尾帧槽。

为什么需要它
------------
`tail_relay` 只是管线层的二次闸（关掉后 `_is_group_head` 恒 True，走
`_strip_group_head_continuity`）。但它只认英文
`<Subject N>: previous act tail frame from <Picture M>` 和 `[Frame continuity]` 行，
**认不出豆包的中文写法** `<Subject 6>是上一幕尾帧，也是本幕的开场状态，from <Picture 6>`。

更关键的是 server.py 的 `_ensure_tail` / `_tail_img_for` **不看 tail_relay**：
只要 refs 里有「需补」或尾帧词，它就会把上一幕末帧抽出来填进槽，
再经 `_asset_map` 变成 `asset_paths` 里的真实文件、被 `apply_media_slots`
接成 `ref_image_{i}` —— 关开关也拦不住。

所以要「完全不接力」的干净基线，必须**改数据**：refs 里不留尾帧槽，正文里不留引用句。

用法
----
    python tools/strip_tail_slot.py --ep <目录> --dry
    python tools/strip_tail_slot.py --ep <目录>
    python tools/strip_tail_slot.py --ep <目录> --restore

幂等：没有尾帧槽的幕直接跳过；重复执行不会二次改动。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

DEFAULT_ROOT = os.environ.get("OUBU_EP_ROOT", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "剧集"))

# 带前缀的衔接句（add_tail_ref.py / 工作台自动追加）
RE_PREFIX_LINE = re.compile(r"^[ \t]*(?:首帧衔接|帧衔接)[：:].*$")
# 无前缀的 Subject 尾帧定义句（豆包按新 SKILL 出的包）
RE_SUBJECT_TAIL = re.compile(r"^[ \t]*<Subject\s*\d+>[^\n]*尾帧[^\n]*$")
# 安全网：任何含「尾帧」且含 from <Picture> 的行
RE_ANY_TAIL_PIC = re.compile(r"^[ \t]*.*尾帧.*(?:from\s*<Picture|@\s*图片).*$")

TAIL_WORDS = ("尾帧", "上段尾帧", "首帧衔接")


def load(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def dump(path: str, data: dict) -> None:
    txt = json.dumps(data, ensure_ascii=False, indent=2)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(txt)


def is_tail_ref(r) -> bool:
    s = str(r)
    return ("尾帧" in s) or s.startswith("需补")


def strip_prompt(prompt: str) -> tuple:
    """删掉所有尾帧引用行，返回 (新 prompt, 删了几行)。"""
    lines = prompt.split("\n")
    kept, dropped = [], 0
    for ln in lines:
        if (RE_PREFIX_LINE.match(ln) or RE_SUBJECT_TAIL.match(ln)
                or RE_ANY_TAIL_PIC.match(ln)):
            dropped += 1
            continue
        kept.append(ln)
    if not dropped:
        return prompt, 0
    out = "\n".join(kept)
    out = re.sub(r"\n{3,}", "\n\n", out)          # 删行留下的连续空行收一收
    if prompt.endswith("\n") and not out.endswith("\n"):
        out += "\n"
    if not prompt.endswith("\n"):
        out = out.rstrip("\n")
    return out, dropped


def find_json(ep_dir: str) -> str:
    for fn in sorted(os.listdir(ep_dir)):
        if fn.endswith(".json") and ".bak" not in fn:
            return os.path.join(ep_dir, fn)
    raise SystemExit("目录里没有分镜 JSON：%s" % ep_dir)


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--root", default=DEFAULT_ROOT, help="剧集根目录")
    ap.add_argument("--ep", required=True, help="剧集目录名或绝对路径")
    ap.add_argument("--dry", action="store_true", help="只看，不写盘")
    ap.add_argument("--restore", action="store_true", help="回滚最近一次备份")
    args = ap.parse_args()

    ep_dir = args.ep if os.path.isdir(args.ep) else os.path.join(args.root, args.ep)
    if not os.path.isdir(ep_dir):
        raise SystemExit("剧集目录不存在：%s" % ep_dir)
    name = os.path.basename(ep_dir)
    path = find_json(ep_dir)

    if args.restore:
        baks = sorted(fn for fn in os.listdir(ep_dir) if ".bak-striptail-" in fn)
        if not baks:
            print("%s 没有 striptail 备份" % name)
            return 0
        src = os.path.join(ep_dir, baks[-1])
        with open(src, "r", encoding="utf-8") as f:
            txt = f.read()
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(txt)
        print("[%s] 已回滚 ← %s" % (name, baks[-1]))
        return 0

    data = load(path)
    acts = data.get("acts") or []
    changed = 0
    detail = []

    for a in acts:
        no = a.get("no")
        refs = a.get("refs") or []
        metas = a.get("refs_meta") or []
        tail_idx = [i for i, r in enumerate(refs) if is_tail_ref(r)]
        new_p, dropped = strip_prompt(a.get("prompt") or "")
        if not tail_idx and not dropped:
            detail.append("  %-7s —  无尾帧槽/无引用句" % no)
            continue

        # 删槽：从后往前，避免索引漂移
        for i in reversed(tail_idx):
            refs.pop(i)
            if i < len(metas):
                metas.pop(i)
        a["refs"] = refs
        a["refs_meta"] = metas
        if dropped:
            a["prompt"] = new_p
        changed += 1
        detail.append("  %-7s ✅ 删槽 %s ｜ 删句 %d 行" % (no, tail_idx or "-", dropped))

    print("\n[%s] %d 幕 / 改动 %d 幕" % (name, len(acts), changed))
    for d in detail:
        print(d)

    if not changed:
        print("\n无需改动")
        return 0
    if args.dry:
        print("\n（--dry，未写盘）")
        return 0

    bak = path + ".bak-striptail-" + time.strftime("%Y%m%d_%H%M%S")
    with open(path, "rb") as f:
        raw = f.read()
    with open(bak, "wb") as f:
        f.write(raw)
    dump(path, data)
    print("\n已写入 %s\n备份   %s" % (os.path.basename(path), os.path.basename(bak)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

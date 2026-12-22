#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给「有尾帧槽」的幕补一条本地语法的开场状态句，让管线能接管尾帧槽。

背景（2026-10-25 实测，见 docs/豆包出包规格_v2.md 第 7 条）
--------------------------------------------------------------
本地工作流 config/minimax_api_workflow.json 41 个节点里没有首帧/末帧输入通道，
唯一图像入口是节点 186 MiniMaxH3ReferenceToVideo 的 ref_images.ref_image_0..8。
尾帧图上传后就是**本幕第 N 张参考图**，和角色卡走同一条路。

一张没有位置约束的参考图 + 每幕最后一镜写「末帧保持」＝ 模型在运动收敛、画面静止
的那一段把参考图落下来 → 每条视频末尾重现同一张尾帧图。

「末帧保持」已由 tools/strip_holdframe.py 全库清掉；本工具做另一半：
在正文里给尾帧槽一个落点，让模型知道这张图的语义是「本幕开场状态」。

为什么必须是这个写法
--------------------
ui/layout.pyc 里两条正则决定能不能被接管：

  _RE_SUBJECT_FROM_PIC = <Subject\\s+(\\d+)>[^\\n]*?from\\s*<Picture\\s+(\\d+)>
  _RE_TAIL_FRAME       = previous ... tail frame | 上[一上]\\s*[幕段镜]\\s*尾帧 | 前[一序]\\s*[幕段镜]?\\s*尾帧

所以一句合法的话必须同时满足：
  1. `<Subject K>` 和 `from <Picture N>` **在同一行**（[^\\n]*? 不跨行）；
  2. 同一行里出现「上一幕尾帧」这类词，否则 _rewrite_tail_seg 直接原样返回、不纠正编号。

豆包自动追加的衔接句写的是 `@图片N` —— 那是 RunningHub Enhanced 云端语法，
本地两条正则都匹配不上，既不纠正也不报错。这就是全库 208 个尾帧槽被正文引用 0 个的原因。

用法
----
    python tools/add_tail_ref.py --dry                    # 预览，不动文件
    python tools/add_tail_ref.py --ep 示例剧集_第1集_古遗迹双珠共鸣
    python tools/add_tail_ref.py --ep <目录> --include-group-heads
    python tools/add_tail_ref.py --ep <目录> --restore     # 回滚最近一次

分组硬切的组首默认**跳过**：render_settings 的 group_split 打开时，管线会丢弃组首的
尾帧图（日志「组首断链」），正文再写 from <Picture N> 就成了越界引用。组首要接力就加
--include-group-heads，但那样得同时把 group_split 关掉才有意义。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

DEFAULT_ROOT = os.environ.get("OUBU_EP_ROOT", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "剧集"))

# 与 ui/layout.pyc 的 _RE_TAIL_FRAME 对齐：写出来的句子必须能命中它
TAIL_WORD = "上一幕尾帧"

RE_HOLD = re.compile(r"^[ \t]*(?:首帧衔接|帧衔接)[：:].*$", re.M)
RE_ANY_LINE = re.compile(r"^.*(?:首帧衔接|帧衔接).*$", re.M)
RE_SUBJECT_ANY = re.compile(r"<Subject\s*(\d+)\s*>")
RE_PIC_IN_LINE = re.compile(r"(?:@\s*图片|<Picture\s+)(\d+)")
# 已经补过的句子：同一行既有 Subject...from <Picture> 又含尾帧词
RE_ALREADY = re.compile(r"<Subject\s+\d+>[^\n]*from\s*<Picture\s+\d+>")


def load(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def dump(path: str, data: dict) -> None:
    """保持原格式：indent=2、不转义中文、LF、结尾无换行。"""
    txt = json.dumps(data, ensure_ascii=False, indent=2)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(txt)


def act_dur(act: dict) -> float:
    def sec(s):
        if isinstance(s, (int, float)):
            return float(s)
        parts = str(s).replace(",", ".").split(":")
        try:
            v = 0.0
            for p in parts:
                v = v * 60 + float(p)
            return v
        except ValueError:
            return 0.0
    return round(sec(act.get("end", 0)) - sec(act.get("start", 0)), 2)


def tail_slot(act: dict) -> int:
    """返回尾帧在第几槽（1 起），没有则 0。"""
    for i, r in enumerate(act.get("refs") or [], 1):
        if "尾帧" in str(r):
            return i
    return 0


def group_heads(acts: list) -> set:
    """每个 group 的第一幕（按列表顺序，group 值变化即换组）。"""
    heads, prev = set(), object()
    for a in acts:
        g = a.get("group")
        g = 1 if g in (None, "") else g
        if g != prev:
            heads.add(a.get("no"))
            prev = g
    return heads


def build_line(k: int, slot: int) -> str:
    return ("首帧衔接：<Subject %d>是%s，也是本幕的开场状态，from <Picture %d>；"
            "本幕第一帧沿用它的构图、光线与人物位置，从静到动自然开始。"
            % (k, TAIL_WORD, slot))


def patch_prompt(prompt: str, slot: int) -> tuple:
    """返回 (新 prompt, 是否改动, 说明)。"""
    lines = [ln for ln in prompt.split("\n") if RE_HOLD.match(ln)]
    if lines:
        line = lines[0].strip()
        # 已经换成本地语法 → 幂等跳过
        if RE_ALREADY.search(line) and "尾帧" in line:
            return prompt, False, "已是本地语法"
        k = 1 + max([int(x) for x in RE_SUBJECT_ANY.findall(prompt)] or [0])
        new_line = build_line(k, slot)
        out = RE_HOLD.sub(lambda _m: new_line, prompt, count=1)
        return out, True, "改写衔接句（原写 @图片%s）" % (",".join(RE_PIC_IN_LINE.findall(line)) or "?")

    # 没有衔接句 → 末尾追加（前面留一个空行，和豆包生成的版式一致）
    k = 1 + max([int(x) for x in RE_SUBJECT_ANY.findall(prompt)] or [0])
    new_line = build_line(k, slot)
    body = prompt.rstrip("\n")
    out = body + "\n\n" + new_line
    if prompt.endswith("\n"):
        out += "\n"
    return out, True, "追加衔接句"


def find_json(ep_dir: str) -> str:
    for fn in sorted(os.listdir(ep_dir)):
        if fn.endswith(".json") and not fn.endswith(".bak"):
            return os.path.join(ep_dir, fn)
    raise SystemExit("目录里没有分镜 JSON：%s" % ep_dir)


def pick_eps(root: str, ep: str) -> list:
    if ep:
        p = ep if os.path.isdir(ep) else os.path.join(root, ep)
        if not os.path.isdir(p):
            raise SystemExit("剧集目录不存在：%s" % p)
        return [p]
    out = []
    for name in sorted(os.listdir(root)):
        p = os.path.join(root, name)
        if os.path.isdir(p) and not name.startswith("_"):
            try:
                find_json(p)
                out.append(p)
            except SystemExit:
                pass
    return out


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--root", default=DEFAULT_ROOT, help="剧集根目录")
    ap.add_argument("--ep", default="", help="只处理这一集（目录名或绝对路径）")
    ap.add_argument("--exclude", default="", help="逗号分隔，跳过这些剧集目录名")
    ap.add_argument("--include-group-heads", action="store_true",
                    help="连分组硬切的组首一起补（默认跳过）")
    ap.add_argument("--dry", action="store_true", help="只看，不写盘")
    ap.add_argument("--restore", action="store_true", help="回滚最近一次备份")
    args = ap.parse_args()

    eps = pick_eps(args.root, args.ep)
    skip = {s.strip() for s in args.exclude.split(",") if s.strip()}
    stamp = time.strftime("%Y%m%d_%H%M%S")
    total_acts = total_hit = total_files = 0

    for ep_dir in eps:
        name = os.path.basename(ep_dir)
        if name in skip:
            print("跳过 %s（--exclude）" % name)
            continue
        path = find_json(ep_dir)

        if args.restore:
            baks = sorted([fn for fn in os.listdir(ep_dir) if ".bak-tailref-" in fn])
            if not baks:
                print("%s 没有 tailref 备份" % name)
                continue
            src = os.path.join(ep_dir, baks[-1])
            with open(src, "r", encoding="utf-8") as f:
                txt = f.read()
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(txt)
            print("[%s] 已回滚 ← %s" % (name, baks[-1]))
            continue

        data = load(path)
        acts = data.get("acts") or []
        heads = group_heads(acts)
        changed = 0
        details = []

        for a in acts:
            slot = tail_slot(a)
            if not slot:
                details.append("  %-7s —  无尾帧槽" % a.get("no"))
                continue
            if a.get("no") in heads and not args.include_group_heads:
                details.append("  %-7s ⏭  组首（分组硬切，跳过组 %s）" % (a.get("no"), a.get("group")))
                continue
            new_p, hit, why = patch_prompt(a.get("prompt") or "", slot)
            if hit:
                a["prompt"] = new_p
                changed += 1
                details.append("  %-7s ✅ 槽%d  %s" % (a.get("no"), slot, why))
            else:
                details.append("  %-7s ⏭  槽%d  %s" % (a.get("no"), slot, why))

        total_acts += len(acts)
        total_hit += changed
        print("\n[%s] %d 幕 / 改动 %d 幕  (%.1fs)" % (name, len(acts), changed, sum(act_dur(a) for a in acts)))
        for d in details:
            print(d)

        if not changed:
            continue
        total_files += 1
        if args.dry:
            print("  （--dry，未写盘）")
            continue
        bak = path + ".bak-tailref-" + stamp
        with open(path, "rb") as f:
            raw = f.read()
        with open(bak, "wb") as f:
            f.write(raw)
        dump(path, data)
        print("  已写入 %s\n  备份   %s" % (os.path.basename(path), os.path.basename(bak)))

    print("\n合计：%d 集 / %d 幕，改动 %d 幕，写入 %d 个文件%s"
          % (len(eps), total_acts, total_hit, total_files, "（dry-run）" if args.dry else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())

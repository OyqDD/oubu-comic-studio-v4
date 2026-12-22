# -*- coding: utf-8 -*-
"""删掉「末帧保持…」这句收尾指令，只保留没有尾帧图可飘的幕。

为什么要有这个工具
------------------
2026-10-25 实测确认：本地工作流 `config/minimax_api_workflow.json` 41 个节点里
**没有任何首帧/末帧输入通道**，唯一图像入口是节点 186 `MiniMaxH3ReferenceToVideo`
的 `ref_images.ref_image_0..8`。所以「抽上一幕尾帧当下一幕首帧」只是设计意图：

    init_tail_frame_img → upload → last_frame_server_name
      → 填本幕尾帧槽 → apply_media_slots 接成 ref_image_{i}

它和普通角色卡走同一条路，只是第 N 张参考图。而正文里引用这个槽的幕是 **0 / 208**
（衔接句写的是 `@图片N`，RunningHub Enhanced 云端语法；本地 `_RE_TAIL_FRAME` 要求
`from <Picture N>`，匹配不上，既不改写也不校验）。

于是一张**没有位置约束**的参考图 + 每幕结尾都写「末帧保持」＝ 模型在运动收敛、
画面静止的那一段把参考图落下来。实测（天眼风水师 1–14 幕，灰度均值绝对差）：

    末帧 vs 注入的尾帧图   3.7 ~ 24.9   （近）
    首帧 vs 注入的尾帧图  14  ~ 59     （远）
    相邻幕 首帧vs首帧 40~48  /  末帧vs末帧 3.7~24.9

即：尾帧图落在结尾，没落在开头 —— 就是「每条视频末尾重现同一张尾帧图」。

本工具的做法
------------
按幕删掉「末帧保持…」。默认规则 `tail`：**只删有尾帧槽（即真的吃到了上一幕尾帧）的幕**；
没有尾帧槽的幕（全剧首幕 / 分组硬切的组首）保留，因为那时没有漂浮的参考图，定格收尾是安全的。

用法
----
    python tools/strip_holdframe.py --dry                    # 只看会改什么
    python tools/strip_holdframe.py                          # 全库执行（自动备份）
    python tools/strip_holdframe.py --ep 天眼风水师第一集
    python tools/strip_holdframe.py --rule seg-last          # 每段末幕保留
    python tools/strip_holdframe.py --rule all               # 全部删掉
    python tools/strip_holdframe.py --restore                # 回滚到最近一次备份

改完提示词 → act_sigs 指纹变化 → 这些幕会被判为过期并重渲，这是预期行为。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import sys
import time

DEFAULT_ROOT = os.environ.get("OUBU_EP_ROOT", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "剧集"))

# 「末帧保持」到最近的句号/分号。实测 167 处全部以 。(158) 或 ；(9) 收尾，
# 不跨行（都在最后一镜的行尾），所以这个边界是安全的。
RE_HOLD = re.compile(r"末帧保持[^。；\n]*[。；]?")
RE_HOLD_ANY = re.compile(r"末帧保持")


def _acts_of(d):
    return d.get("acts") or []


def _has_tail_slot(act):
    for r in (act.get("refs") or []):
        if "尾帧" in str(r):
            return True
    return False


def _seg_last_set(acts):
    """每段（group）的末幕 no 集合。group 缺失时按 1 段处理。"""
    last = {}
    for a in acts:
        g = a.get("group")
        g = 1 if g in (None, "") else g
        last[g] = a.get("no")
    return set(last.values())


def _strip_one(prompt, keep_all=False):
    """删掉所有「末帧保持…」，并丢掉因此变空的行。返回 (新文本, 删除条数)。"""
    hits = RE_HOLD.findall(prompt)
    if not hits:
        return prompt, 0
    before = prompt.split("\n")
    out = RE_HOLD.sub("", prompt)
    after = out.split("\n")
    # 只在「删之前这行有内容、删之后这行空了」时丢行，原文本自带的空行不动
    fixed = []
    for old, new in zip(before, after):
        if old.strip() and not new.strip():
            continue
        fixed.append(new)
    out = "\n".join(fixed)
    out = re.sub(r"\n{3,}", "\n\n", out)
    if prompt.endswith("\n") and not out.endswith("\n"):
        out += "\n"
    if not prompt.endswith("\n"):
        out = out.rstrip("\n")
    return out, len(hits)


def _episodes(root):
    for name in sorted(os.listdir(root)):
        d = os.path.join(root, name)
        if not os.path.isdir(d):
            continue
        js = [x for x in glob.glob(os.path.join(d, "*.json")) if ".bak" not in os.path.basename(x)]
        if js:
            yield name, js[0]


def main(argv=None):
    ap = argparse.ArgumentParser(description="删掉「末帧保持」收尾指令，避免尾帧图被钉在视频结尾")
    ap.add_argument("--root", default=DEFAULT_ROOT, help="分镜库根目录")
    ap.add_argument("--ep", default="", help="只处理指定剧集（目录名）")
    ap.add_argument("--exclude", default="", help="跳过指定剧集，逗号分隔")
    ap.add_argument("--rule", choices=("tail", "seg-last", "all"), default="tail",
                    help="tail=只删有尾帧槽的幕（默认）；seg-last=每段末幕保留；all=全删")
    ap.add_argument("--dry", action="store_true", help="只看会改什么，不落盘")
    ap.add_argument("--restore", action="store_true", help="回滚到最近一次备份")
    a = ap.parse_args(argv)

    if not os.path.isdir(a.root):
        print("找不到分镜库：%s" % a.root)
        return 2

    skip = {x.strip() for x in a.exclude.split(",") if x.strip()}

    if a.restore:
        n = 0
        for jf in sorted(glob.glob(os.path.join(a.root, "*", "*.json.bak-holdframe-*"))):
            cur = jf.split(".bak-holdframe-")[0]
            shutil.copy2(jf, cur)
            os.remove(jf)
            print("  已回滚 %s" % os.path.basename(cur))
            n += 1
        print("合计回滚 %d 个文件" % n)
        return 0

    stamp = time.strftime("%Y%m%d_%H%M%S")
    tot_acts = tot_hit = tot_rm = 0
    rendered_hit = 0
    print("规则：%s ｜ 模式：%s" % (a.rule, "预览（不落盘）" if a.dry else "写入"))
    print()

    for ep, jf in _episodes(a.root):
        if a.ep and ep != a.ep:
            continue
        if ep in skip:
            print("%-26s 跳过（--exclude）" % ep)
            continue
        try:
            d = json.load(open(jf, encoding="utf-8"))
        except Exception as e:
            print("%-26s 读不了：%s" % (ep, e))
            continue

        acts = _acts_of(d)
        seg_last = _seg_last_set(acts)
        changed = []
        for act in acts:
            p = act.get("prompt") or ""
            if "末帧保持" not in p:
                continue
            has_tail = _has_tail_slot(act)
            if a.rule == "tail" and not has_tail:
                continue
            if a.rule == "seg-last" and act.get("no") in seg_last:
                continue
            np_, n = _strip_one(p)
            if np_ != p:
                act["prompt"] = np_
                changed.append((act.get("no"), n))

        tot_acts += len(acts)
        tot_hit += len(changed)
        tot_rm += sum(x[1] for x in changed)

        if not changed:
            print("%-26s %2d 幕  无需改动" % (ep, len(acts)))
            continue

        detail = "  ".join("ACT-%02d" % no for no, _ in changed[:8])
        more = "" if len(changed) <= 8 else " …"
        print("%-26s %2d 幕  改 %2d 幕（删 %d 句）  [%s%s]"
              % (ep, len(acts), len(changed), sum(x[1] for x in changed), detail, more))

        if a.dry:
            continue

        bak = jf + ".bak-holdframe-" + stamp
        shutil.copy2(jf, bak)
        with open(jf, "w", encoding="utf-8", newline="\n") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        print("   已写入（备份 %s）" % os.path.basename(bak))

    print()
    print("合计：%d 幕，命中 %d 幕，删除 %d 句「末帧保持」" % (tot_acts, tot_hit, tot_rm))
    if a.dry:
        print("（--dry：未写盘。确认后去掉 --dry 再跑一次）")
    elif tot_hit:
        print("提示：提示词指纹已变，这些幕会被判为过期并重渲——这是预期行为。")
        print("      服务在跑的话，界面里重新打开一次剧集才会读到新文件。")
        print("      要回滚：python tools/strip_holdframe.py --restore")
    return 0


if __name__ == "__main__":
    sys.exit(main())

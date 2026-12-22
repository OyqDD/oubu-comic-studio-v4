#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""群像一致性检查：同一组群演在不同幕里的描述串、槽位是否一致。

为什么要这个
------------
主角色有角色卡锁着，群演什么都没有。H3 每幕独立生成，"三名雇佣兵"这种写法
每幕都会重新想象一张脸、一套衣服、一个队形。人工对 30 多幕根本对不完。

本工具按「群像主体名」把各幕的 Subject 定义行聚合起来，报三类问题：

1. **描述串不一致** —— 同一组人这幕写「黑色AK步枪」、下幕写「AK步枪」
2. **槽位漂移** —— 同一张群像图这幕占第 1 槽、下幕占第 3 槽（豆包按顺序数槽，会数错）
3. **该幕漏引群像图** —— 正文写了 `<Subject N>三名雇佣兵`，但 refs 里没有那张图

用法
----
    python tools/check_crowd.py                    # 全部剧集
    python tools/check_crowd.py --ep 示例剧集第八集_v3.51
    python tools/check_crowd.py --ep xxx --verbose  # 打印每幕原文

群像判据：定义行里出现「名/个/群/众/队/排」+ 人形词（人、兵、村民、保镖、守卫、
杀手、手下、弟子、百姓、护卫、尸…），且不含具体姓名以外的单人指代。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys

SB_PARENT = os.environ.get("OUBU_EP_ROOT", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "剧集"))
HERE = os.path.dirname(os.path.abspath(__file__))
if not os.path.isdir(SB_PARENT):
    SB_PARENT = os.path.join(os.path.dirname(HERE), "workspace")

# 人形词。加新题材往里补，比如「机兵」「傀儡」
PERSON_WORDS = ("人", "兵", "村民", "保镖", "守卫", "杀手", "手下", "弟子",
                "百姓", "护卫", "尸", "群演", "打手", "喽啰", "黑袍", "军")
# 群体信号
CROWD_HINT = re.compile(r"[一二三四五六七八九十百千两0-9]+\s*[名个位群队排]\D{0,4}(?:" +
                        "|".join(PERSON_WORDS) + r")|(?:群|众|人群|众人|一排|一群|成排)")

# <Subject 2>三名黑脸雇佣兵是<Picture 1>…… / <Subject2>…是<Picture 1>中…
DEF_RE = re.compile(r"<Subject\s*(\d+)>\s*([^<\n]{0,40}?)是\s*<Picture\s*(\d+)>\s*([^\n]*)")


def _episodes(only=""):
    if only:
        d = os.path.join(SB_PARENT, only)
        return [d] if os.path.isdir(d) else []
    out = []
    for d in sorted(glob.glob(os.path.join(SB_PARENT, "*"))):
        if not os.path.isdir(d) or os.path.basename(d).startswith(("_", ".")):
            continue
        if glob.glob(os.path.join(d, "*.json")):
            out.append(d)
    return out


def _json_of(ep_dir):
    cand = [f for f in glob.glob(os.path.join(ep_dir, "*.json"))
            if os.path.basename(f) != "review_marks.json"]
    if not cand:
        return ""

    def rank(f):
        n = os.path.basename(f)
        tier = 2 if ("圣经" in n or "storyboard" in n.lower()) else 1
        if any(k in n for k in ("测试", "test", "Test", "草稿", "tmp", "备份", "bak")):
            tier = 0
        return (tier, os.path.getmtime(f))
    return sorted(cand, key=rank)[-1]


def _norm(s):
    """去掉标点空白，只留字，用来比对"是否逐字一致"""
    return re.sub(r"[\s，,。、；;：:（）()【】\[\]！!？?·\-—]", "", s or "")


def _subjects(p):
    """抽出这一幕里所有 Subject 定义：(num, 名称, 槽位, 描述)"""
    out = []
    for m in DEF_RE.finditer(p):
        num, name, slot, desc = m.group(1), m.group(2).strip(), m.group(3), m.group(4)
        out.append((int(num), name, int(slot), desc))
    return out


def check(ep_dir, verbose=False):
    jf = _json_of(ep_dir)
    if not jf:
        return 0, 0
    try:
        d = json.load(open(jf, encoding="utf-8"))
    except Exception as e:
        print("  读取失败 %s: %s" % (jf, e))
        return 0, 0

    # {群像名: [(幕号, subject号, 槽位, 描述, refs)]}
    crowd = {}
    for a in d.get("acts") or []:
        no = a.get("no")
        p = a.get("prompt") or ""
        refs = a.get("refs") or []
        for num, name, slot, desc in _subjects(p):
            blob = name + desc
            if not CROWD_HINT.search(name) and not CROWD_HINT.search(desc[:60]):
                continue
            key = re.sub(r"^[一二三四五六七八九十百千两0-9]+\s*[名个位]", "", name).strip() or name
            crowd.setdefault(key, []).append((no, num, slot, desc, refs, name))

    if not crowd:
        return 0, 0

    problems = 0
    name = os.path.basename(ep_dir)
    for key, rows in sorted(crowd.items(), key=lambda kv: -len(kv[1])):
        if len(rows) < 2:
            continue          # 只出现一幕，谈不上跨幕一致
        descs = {}
        for no, num, slot, desc, refs, nm in rows:
            descs.setdefault(_norm(desc), []).append(no)
        slots = sorted(set(r[2] for r in rows))

        print("\n【%s】共 %d 幕引用：%s" % (
            key, len(rows), ", ".join("ACT-%02d" % r[0] for r in rows)))

        if len(descs) > 1:
            problems += 1
            print("  ⚠️ 描述串有 %d 种写法（应该逐字一致）：" % len(descs))
            for i, (nd, nos) in enumerate(sorted(descs.items(), key=lambda kv: -len(kv[1])), 1):
                sample = next(r[3] for r in rows if _norm(r[3]) == nd)
                print("     %d) %s  ← 用于 %s" % (
                    i, sample.strip()[:70], ", ".join("ACT-%02d" % x for x in nos[:6])))
        if len(slots) > 1:
            problems += 1
            print("  ⚠️ 槽位漂移：出现在第 %s 槽（应该全剧固定同一槽）"
                  % "、".join(str(s) for s in slots))
            for no, num, slot, desc, refs, nm in rows:
                hit = [r for r in refs if key[:2] in str(r)] if key else []
                print("     ACT-%02d → 第 %d 槽（Subject %d）" % (no, slot, num))

        # 该幕 refs 里根本找不到群像图
        miss = []
        for no, num, slot, desc, refs, nm in rows:
            if slot > len(refs):
                miss.append((no, slot, len(refs)))
        if miss:
            problems += 1
            print("  ⚠️ 槽位越界（正文指向的槽在 refs 里不存在）：")
            for no, slot, n in miss:
                print("     ACT-%02d 引用第 %d 槽，但 refs 只有 %d 个" % (no, slot, n))

        if verbose:
            print("  明细：")
            for no, num, slot, desc, refs, nm in rows:
                print("     ACT-%02d S%d 槽%d：%s" % (no, num, slot, desc.strip()[:80]))

    if problems:
        print("\n%s：%d 处群像一致性问题" % (name, problems))
    else:
        print("\n%s：群像描述与槽位一致 ✅" % name)
    return len(crowd), problems


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ep", default="")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()

    eps = _episodes(a.ep)
    if not eps:
        print("没找到剧集目录：%s" % SB_PARENT)
        return 1
    total = 0
    for ep in eps:
        _g, bad = check(ep, a.verbose)
        total += bad
    print("\n合计 %d 处问题" % total)
    return 0


if __name__ == "__main__":
    sys.exit(main())

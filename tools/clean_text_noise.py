# -*- coding: utf-8 -*-
"""把分镜提示词里反复堆叠的「文字/字幕/水印」禁止词降噪到 1 处。

为什么要有这个工具
------------------
2026-10-23 实测：新包（第九集 / 第八集_v2_5 / v3.51 / 反派逆子们第一集）每幕提示词里
「文字」「字幕」「水印」三个词一共出现 9~10 次：

    ...环境安静。画面无可读文字。                      ← 1
    【禁止项】
    文字/UI/水印/Logo/角标/可读文字/真实UI               ← 3
    【强制声明】
    ...;画面禁字幕/文字/水印/Logo;禁止可读文字(指...台词)  ← 4
    严禁出现字幕，水印，文字，台词，对话                   ← 4（部分包有）

H3 这类模型对**否定**几乎无感，只按 token 权重强化概念。同一批成片里已经复现：

  * ACT-21「伸手掀开自己的衣服下摆」第 4.9s → 手指捏衣摆处冒出黄底黑边乱码贴纸
  * ACT-11「看了看自己的手」第 4.5s        → 胸口浮出镜像白色乱码 + 红色下划线（台标形态）
  * ACT-14「擦拭老六后背上的伤口」         → 画面底部出现中文伪字幕「老疼六」

三处乱码的形态分别对应 贴纸 / 水印台标 / 字幕，位置全部落在提示词点名的手、衣摆、背部，
参考图本身干净无字（已核验 图片5 角色卡、图片9 房间空镜）。而老包（第六集 / 第八集 v2~v2_4）
一个「文字」字都没写，没出现过这个现象。

所以：把重复的禁止词压到 1 处，音效约束保留，其余删掉。

用法
----
    python tools/clean_text_noise.py --dry              # 只看会改什么，不落盘
    python tools/clean_text_noise.py                    # 全库执行（自动备份）
    python tools/clean_text_noise.py --ep 反派逆子们第一集
    python tools/clean_text_noise.py --restore          # 回滚到最近一次备份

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

SB_PARENT = os.environ.get("OUBU_EP_ROOT", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "剧集"))
HERE = os.path.dirname(os.path.abspath(__file__))
if not os.path.isdir(SB_PARENT):
    SB_PARENT = os.path.join(os.path.dirname(HERE), "workspace")

# ---------------- 规则 ----------------
# 每条: (说明, 正则, 替换)
RULES = [
    # 1. 站位段尾的冗余句：「...环境安静。画面无可读文字。」→「...环境安静。」
    #    保留前半句原本的句读，别把「环境安静。」的句号一起吃掉
    ("站位行尾 画面无可读文字",
     re.compile(r"([。；！？,，])\s*画面无可读文字[。；！？]?"), r"\1"),

    # 2. 【禁止项】整块七连词 → 两个词（顿号分隔，不用斜杠）
    ("禁止项 七连词→文字、水印",
     re.compile(r"(【禁止项】\s*\n\s*)文字/UI/水印/Logo/角标/可读文字/真实UI"), r"\1文字、水印"),

    # 3. 【强制声明】里的画面部分删掉，只留音频约束
    ("强制声明 删画面禁字部分",
     re.compile(r"[；;]?\s*画面禁字幕/文字/水印/Logo[；;]?\s*禁止可读文字[（(][^）)]*[）)]"), ""),

    # 4. v3.51 那套「严禁」块里的台词禁用句（把「台词/对话」写进禁止项等于点名要字幕）
    ("删 严禁出现字幕水印文字台词对话",
     re.compile(r"\n\s*严禁出现字幕[，,]?\s*水印[，,]?\s*文字[，,]?\s*台词[，,]?\s*对话"), ""),

    # 5. 兜底：孤立成行的「画面无可读文字」
    ("孤立行 画面无可读文字",
     re.compile(r"\n\s*画面无可读文字\s*(?=\n|$)"), ""),
]

# 斜杠并列 → 顿号。提示词里用 A/B/C 并列不符合中文写法，模型容易把它当分隔符残留。
# 只处理至少一侧含中文的，避免误伤 URL、路径、英文缩写、纯数字比例。
_SLASH = re.compile(r"([^\s/、，。；：（）()<>\[\]{}|\\\"'`]+)/([^\s/、，。；：（）()<>\[\]{}|\\\"'`]+)")
_CJK = re.compile(r"[\u4e00-\u9fa5]")


def _deslash(p: str) -> str:
    def rep(m):
        a, b = m.group(1), m.group(2)
        if not (_CJK.search(a) or _CJK.search(b)):
            return m.group(0)
        return a + "、" + b
    prev = None
    while prev != p:          # a/b/c 需要多轮才能全部替换
        prev = p
        p = _SLASH.sub(rep, p)
    return p


def _count(p: str) -> int:
    return len(re.findall(r"文字|字幕|水印", p))


def _clean_one(p: str):
    """返回 (新prompt, 命中规则名列表)"""
    hits = []
    for name, pat, rep in RULES:
        new = pat.sub(rep, p)
        if new != p:
            hits.append(name)
            p = new
    # 斜杠并列统一成顿号
    dl = _deslash(p)
    if dl != p:
        hits.append("斜杠并列→顿号")
        p = dl
    # 收尾：压缩连续空行，去掉尾随空白。
    # 注意：不要强行补结尾换行 —— 原 prompt 本来就不带，硬补会让每幕多出一个空行
    p = re.sub(r"\n{3,}", "\n\n", p).rstrip()
    return p, hits


def _episodes(only: str = "") -> list:
    if only:
        d = os.path.join(SB_PARENT, only)
        return [d] if os.path.isdir(d) else []
    out = []
    for d in sorted(glob.glob(os.path.join(SB_PARENT, "*"))):
        if not os.path.isdir(d):
            continue
        if os.path.basename(d).startswith(("_", ".")):
            continue
        if glob.glob(os.path.join(d, "*.json")):
            out.append(d)
    return out


def _json_of(ep_dir: str) -> str:
    """挑这个剧集目录里的分镜 JSON（与 server.py 的 _json_rank 同思路：整集圣经优先）"""
    cand = [f for f in glob.glob(os.path.join(ep_dir, "*.json"))
            if os.path.basename(f) not in ("review_marks.json",)]
    if not cand:
        return ""

    def rank(f):
        n = os.path.basename(f)
        tier = 2 if ("圣经" in n or "storyboard" in n.lower()) else 1
        if any(k in n for k in ("测试", "test", "Test", "草稿", "tmp", "备份", "bak")):
            tier = 0
        return (tier, os.path.getmtime(f))
    return sorted(cand, key=rank)[-1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ep", default="", help="只处理某一集（目录名）")
    ap.add_argument("--exclude", default="", help="跳过这些集，逗号分隔（正在渲染的集不要动）")
    ap.add_argument("--dry", action="store_true", help="只报告，不写盘")
    ap.add_argument("--restore", action="store_true", help="回滚到最近一次备份")
    a = ap.parse_args()

    eps = _episodes(a.ep)
    _ex = set(x.strip() for x in a.exclude.split(",") if x.strip())
    if _ex:
        _kept = [e for e in eps if os.path.basename(e) not in _ex]
        _hit = [os.path.basename(e) for e in eps if os.path.basename(e) in _ex]
        if _hit:
            print("跳过（按 --exclude）：%s\n" % "、".join(_hit))
        eps = _kept
    if not eps:
        print("没找到剧集目录：%s" % SB_PARENT)
        return 1

    if a.restore:
        n = 0
        for ep in eps:
            baks = sorted(glob.glob(os.path.join(ep, "*.json.bak-textnoise-*")))
            if not baks:
                continue
            js = [f for f in glob.glob(os.path.join(ep, "*.json"))
                  if ".bak-" not in f]
            if not js:
                continue
            shutil.copy2(baks[-1], js[0])
            print("回滚 %s ← %s" % (os.path.basename(js[0]), os.path.basename(baks[-1])))
            n += 1
        print("回滚 %d 个文件" % n)
        return 0

    grand_acts = grand_hit = 0
    grand_before = grand_after = 0
    stamp = time.strftime("%Y%m%d_%H%M%S")

    for ep in eps:
        jf = _json_of(ep)
        if not jf:
            continue
        try:
            d = json.load(open(jf, encoding="utf-8"))
        except Exception as e:
            print("跳过（读取失败）%s: %s" % (jf, e))
            continue
        acts = d.get("acts") or []
        if not acts:
            continue

        changed = []
        before = after = 0
        for act in acts:
            p = act.get("prompt") or ""
            if not p:
                continue
            before += _count(p)
            np_, hits = _clean_one(p)
            after += _count(np_)
            if hits:
                act["prompt"] = np_
                changed.append((act.get("no"), act.get("title"), hits, _count(p), _count(np_)))

        name = os.path.basename(ep)
        grand_acts += len(acts)
        grand_hit += len(changed)
        grand_before += before
        grand_after += after

        if not changed:
            print("%-26s %2d幕  无需改动（当前 %d 处提及）" % (name, len(acts), before))
            continue

        detail = "  ".join("ACT-%02d:%d→%d" % (no, b, af) for no, _t, _h, b, af in changed[:6])
        more = "" if len(changed) <= 6 else " ..."
        print("%-26s %2d幕  改 %2d 幕 · 提及 %d→%d 次  [%s%s]"
              % (name, len(acts), len(changed), before, after, detail, more))

        if a.dry:
            continue

        bak = jf + ".bak-textnoise-" + stamp
        shutil.copy2(jf, bak)
        with open(jf, "w", encoding="utf-8", newline="\n") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        print("   已写入（备份 %s）" % os.path.basename(bak))

    print()
    print("合计：%d 幕，命中 %d 幕；「文字/字幕/水印」提及 %d → %d 次"
          % (grand_acts, grand_hit, grand_before, grand_after))
    if a.dry:
        print("（--dry：未写盘。确认后去掉 --dry 再跑一次）")
    elif grand_hit:
        print("提示：提示词指纹已变，这些幕会被判为过期并重渲——这是预期行为。")
        print("      服务在跑的话，界面里重新打开一次剧集才会读到新文件。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

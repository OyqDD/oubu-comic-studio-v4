# -*- coding: utf-8 -*-
"""提示词体检：在提交 ComfyUI 之前，把「会让 H3 自己编人声/乱语」的结构性问题找出来。

用法：
    python tools/lint_prompts.py                          # 体检当前剧集
    python tools/lint_prompts.py D:\\路径\\分镜圣经.json    # 体检指定文件

检查项（都是实测踩过的坑）：
  S1 无声幕缺「无人说话/无台词」声明        → H3 会按语义自己编一句台词
  S2 强制声明里出现「人声」字样             → 一边说无人说话一边点名要人声，等于邀请它开口
  S3 有 <d> 却又写「严禁台词/对话」          → 正负指令打架，常出半句乱语
  S4 <d> 内混入角色名/（低声）类标注/中英混排 → 念出来就是乱码
  S5 有 <d> 却没有 [语言] 标签               → 音色/语种漂移
  S6 无声幕没有具体音效锚点                  → 没东西可写就编人声
只读，不改任何文件。
"""
import json
import os
import re
import sys

HAN = re.compile(r"[\u4e00-\u9fff]")
LAT = re.compile(r"[A-Za-z]{2,}")
EFFECT = re.compile(r"(声|响|炸|破空|沙沙|噼啪|咔嚓|咚|砰|嗡|嘶|摩擦|脚步|呼吸|风)")
DLG_TAGS = re.compile(r"（[^）]{0,8}(低声|小声|大声|喊|说|道|唱)[^）]{0,8}）|【[^】]{0,6}】|^\s*[^\s：:]{1,6}\s*[：:]")


def sections(p):
    m = re.search(r"\[Shot\s*(\d+)\]", p)
    return m


def acts_of(data):
    if isinstance(data, dict) and isinstance(data.get("acts"), list):
        return data["acts"]
    if isinstance(data, list):
        return data
    out = []
    for v in (data or {}).values():
        if isinstance(v, dict) and isinstance(v.get("acts"), list):
            out = v["acts"]
    return out


def lint_one(a):
    p = a.get("prompt") or ""
    no = a.get("no")
    dlgs = re.findall(r"<d>(.*?)</d>", p, re.S)
    silent_note = any(k in p for k in ("无人说话", "无台词", "本幕无声"))
    issues = []

    # S1
    if not dlgs and not silent_note:
        issues.append(("S1", "无声幕但没有『本幕无人说话』声明 → 模型会自己编台词"))

    # S2（强制声明正文可能换行，要跨行取到下一个【或结尾）
    for seg in re.findall(r"【强制声明】\s*([^【]{0,400})", p):
        if "人声" in seg:
            hit = [l.strip() for l in seg.splitlines() if "人声" in l]
            issues.append(("S2", "强制声明里写了『人声』：%s" % (hit[0] if hit else seg.strip())[:70]))
            break

    # S3
    if dlgs:
        for bad in re.findall(r"[^\n]{0,12}(?:严禁|禁止)[^\n]{0,16}(?:台词|对话)[^\n]{0,12}", p):
            issues.append(("S3", "有台词却又禁止台词：%s" % bad.strip()[:50]))
            break

    # S4 / S5
    for d in dlgs:
        if not re.match(r"^\[[A-Za-z]{2,7}\]", d.strip()):
            issues.append(("S5", "<d> 缺 [语言] 标签：%s" % d.strip()[:40]))
        inner = re.sub(r"^\[[A-Za-z]{2,7}\]", "", d.strip())
        if re.search(r"（|）|【|】|：|:", inner):
            issues.append(("S4", "<d> 内含标注/冒号，会被一起念出来：%s" % inner[:40]))
        if HAN.search(inner) and LAT.search(inner):
            issues.append(("S4", "<d> 内中英混排：%s" % inner[:40]))
        if re.match(r"^\s*[^\s，。！？]{1,4}\s*(说|道|：|:)", inner):
            issues.append(("S4", "<d> 内写了『角色名：』：%s" % inner[:40]))

    # S6
    if not dlgs:
        shots = p.split("[Shot")
        eff = len(EFFECT.findall(p))
        if eff < 2 or (len(shots) > 1 and eff / max(1, len(shots) - 1) < 1.5):
            issues.append(("S6", "无声幕只写了 %d 处音效锚点，模型没东西可写就会编人声" % eff))

    return no, a.get("title", ""), dlgs, issues


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else None
    if not path:
        try:
            cfg = json.load(open(os.path.join(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))), "config", "current_episode.json"), encoding="utf-8"))
            root = cfg.get("root") or cfg.get("path") or ""
        except Exception:
            root = ""
        cands = [f for f in os.listdir(root) if f.endswith(".json")] if os.path.isdir(root) else []
        if not cands:
            print("找不到剧集 JSON，请把路径作为参数传进来")
            return 2
        path = os.path.join(root, cands[0])
    data = json.load(open(path, encoding="utf-8"))
    acts = acts_of(data)
    print("体检：%s" % path)
    print("共 %d 幕\n" % len(acts))

    total = 0
    by_code = {}
    rows = []
    for a in acts:
        no, title, dlgs, issues = lint_one(a)
        total += len(issues)
        for c, _ in issues:
            by_code[c] = by_code.get(c, 0) + 1
        if issues:
            rows.append((no, title, len(dlgs), issues))

    for no, title, nd, issues in rows:
        print("ACT-%02d %s  （台词 %d 条）" % (no, title, nd))
        for c, msg in issues:
            print("    [%s] %s" % (c, msg))
    if not rows:
        print("✅ 没有发现结构性问题")

    print("\n汇总：%d 幕有问题，共 %d 条" % (len(rows), total))
    name = {"S1": "无声幕缺声明", "S2": "声明里出现『人声』", "S3": "有台词却禁台词",
            "S4": "<d> 内含杂质", "S5": "<d> 缺语言标签", "S6": "无声幕缺音效锚点"}
    for c in ("S1", "S2", "S3", "S4", "S5", "S6"):
        if by_code.get(c):
            print("   %s %-16s %d 条" % (c, name[c], by_code[c]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

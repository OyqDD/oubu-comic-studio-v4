# -*- coding: utf-8 -*-
"""修「台词漫出说话镜」：按 4.2 字/秒重排镜头时间轴，并清掉无效标签。

只动两样东西：
  1. 【a-bs 标题】里的 a/b（时间轴），不动标题与正文
  2. <scenetrans> 及其后的「声音延续」括号

改完镜头数可能变少（非台词镜被合并），但正文一个字都不删 —— 被合并的段落
内容会接在相邻段落后面，用「；」连接。

用法：
  python tools/fix_line_owner.py "<剧集目录>" --dry     # 只看 diff
  python tools/fix_line_owner.py "<剧集目录>"           # 写回
  python tools/fix_line_owner.py "<剧集目录>" --restore # 从 .bak_linefix_* 还原
"""
import json, re, sys, os, glob, shutil

CN_RATE = 4.2
PUNCT_PAUSE = 0.18
TAIL = 0.25
MIN_OTHER = 0.5      # 非台词镜最短时长
TOTAL = 5.0

SHOT_RE = re.compile(r"【\s*([\d.]+)\s*-\s*([\d.]+)\s*s\s*([^】]*)】")
D_RE = re.compile(r"<d>\s*(?:\[[^\]]*\])?\s*(.*?)</d>", re.S)
SCENETRANS_RE = re.compile(r"</?scenetrans>")
CONT_TAIL_RE = re.compile(r"（(?:声音延续至下一幕[^）]*|承接上一幕[^）]*|声音不间断[^）]*)）")


def chars(s):
    return sum(1 for c in s if "\u4e00" <= c <= "\u9fff" or c.isalnum())


def puncts(s):
    return sum(1 for c in s if c in "，。！？；、…—：,.")


def need_sec(text):
    return chars(text) / CN_RATE + puncts(text) * PUNCT_PAUSE + TAIL


def act_need(ds):
    """整幕所有台词串起来的所需时长（共用一次收尾余量）"""
    if not ds:
        return 0.0
    return (sum(chars(t) for t in ds) / CN_RATE
            + sum(puncts(t) for t in ds) * PUNCT_PAUSE + TAIL)


def parse(prompt):
    """→ (前缀, [ {a,b,head,body} ], 是否变化)"""
    ms = list(SHOT_RE.finditer(prompt))
    if not ms:
        return prompt, [], False
    prefix = prompt[:ms[0].start()]
    shots = []
    for i, m in enumerate(ms):
        end = ms[i + 1].start() if i + 1 < len(ms) else len(prompt)
        shots.append({
            "a": float(m.group(1)), "b": float(m.group(2)),
            "head": m.group(3), "body": prompt[m.end():end],
        })
    return prefix, shots, True


def dump(prefix, shots):
    out = [prefix]
    for s in shots:
        out.append("【%g-%gs %s】%s" % (s["a"], s["b"], s["head"], s["body"]))
    return "".join(out)


def rebalance(shots):
    """按台词所需时长重排，必要时合并非台词镜。返回 (新 shots, 说明, 拒绝原因)"""
    for s in shots:
        ds = D_RE.findall(s["body"])
        s["ds"] = [re.sub(r"^\[[^\]]*\]", "", t).strip() for t in ds]
        s["need"] = act_need(s["ds"]) if s["ds"] else 0.0
        s["has_d"] = bool(s["ds"])

    notes = []
    if not any(s["has_d"] for s in shots):
        return shots, notes, None

    alld = [t for s in shots for t in s["ds"]]
    # 整幕台词纯念时长（不算收尾余量）已超幕长 → 重排无解
    raw_need = (sum(chars(t) for t in alld) / CN_RATE
                + sum(puncts(t) for t in alld) * PUNCT_PAUSE)
    if raw_need > TOTAL - 0.15:
        return shots, notes, "整幕台词纯念需 %.2fs（>%.2fs），重排无解" % (raw_need, TOTAL - 0.15)
    # 单句超过整幕可用时长同样无解
    if max(s["need"] for s in shots) > TOTAL - MIN_OTHER + 1e-6:
        return shots, notes, "单句需 %.2fs，一幕装不下" % max(s["need"] for s in shots)

    # 已经装得下就别动它
    if all(s["b"] - s["a"] >= s["need"] - 0.05 for s in shots if s["has_d"]):
        return shots, notes, "SKIP_OK"

    def min_total(ss):
        return sum(max(s["need"], MIN_OTHER) if s["has_d"] else MIN_OTHER for s in ss)

    # 合并非台词镜，直到装得下
    while min_total(shots) > TOTAL + 1e-6 and len(shots) > 1:
        merged = False
        # 优先合并相邻的两个非台词镜
        for i in range(len(shots) - 1):
            if not shots[i]["has_d"] and not shots[i + 1]["has_d"]:
                a, b = shots[i], shots[i + 1]
                notes.append("合并 %g-%gs 与 %g-%gs" % (a["a"], a["b"], b["a"], b["b"]))
                a["head"] = a["head"].rstrip() + "／" + b["head"].strip()
                a["body"] = a["body"].rstrip() + b["body"].lstrip()
                del shots[i + 1]
                merged = True
                break
        if merged:
            continue
        # 只剩台词镜 + 单侧非台词镜 → 把最长的那段非台词并进最近的台词镜
        cand = [i for i, s in enumerate(shots) if not s["has_d"]]
        if not cand:
            break
        # 并入相邻台词镜
        i = max(cand, key=lambda k: shots[k]["b"] - shots[k]["a"])
        tgt = i + 1 if i + 1 < len(shots) and shots[i + 1]["has_d"] else i - 1
        if tgt < 0 or tgt >= len(shots) or not shots[tgt]["has_d"]:
            break
        notes.append("并入 %g-%gs → %g-%gs" % (shots[i]["a"], shots[i]["b"], shots[tgt]["a"], shots[tgt]["b"]))
        shots[tgt]["body"] = shots[i]["body"].rstrip().rstrip("。") + "。" + shots[tgt]["body"].lstrip()
        del shots[i]

    # 分配：台词镜只拿「刚好够」，余量全给非台词镜（反应镜要看得清）
    fixed = [s["need"] if s["has_d"] else MIN_OTHER for s in shots]
    spare = TOTAL - sum(fixed)
    if spare < 0:
        spare = 0
    d_idx = [i for i, s in enumerate(shots) if s["has_d"]]
    o_idx = [i for i, s in enumerate(shots) if not s["has_d"]]
    add = [0.0] * len(shots)
    if o_idx:
        for i in o_idx:
            add[i] = spare / len(o_idx)
    elif d_idx:
        for i in d_idx:
            add[i] = spare / len(d_idx)
    # 写回，四舍五入到 0.1，最后一段补足到 5.0
    t = 0.0
    for i, s in enumerate(shots):
        dur = fixed[i] + add[i]
        s["a"] = round(t, 1)
        t = round(t + dur, 1)
        s["b"] = t
    shots[-1]["b"] = TOTAL
    return shots, notes, None


def clean(text):
    n0 = len(text)
    text = CONT_TAIL_RE.sub("", text)
    text = SCENETRANS_RE.sub("", text)
    # 清理空括号与多余标点
    text = re.sub(r"（\s*）", "", text)
    text = re.sub(r"，\s*，", "，", text)
    return text, len(text) != n0


def fix_act(act):
    p = act.get("prompt") or ""
    p2, changed = clean(p)
    prefix, shots, ok = parse(p2)
    notes = []
    skip = None
    if ok and shots:
        before = [(s["a"], s["b"]) for s in shots]
        shots, notes, skip = rebalance(shots)
        if not skip:
            after = [(s["a"], s["b"]) for s in shots]
            if after != before:
                changed = True
                p2 = dump(prefix, shots)
    return p2, changed or bool(notes), notes, skip


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    root = args[0] if args else "."
    js = [x for x in glob.glob(os.path.join(root, "*.json")) if "分镜" in os.path.basename(x)]
    if not js:
        print("没找到分镜 JSON"); return 1
    path = js[0]

    if "--restore" in flags:
        baks = sorted(glob.glob(path + ".bak_linefix_*"))
        if not baks:
            print("没有备份"); return 1
        shutil.copy2(baks[-1], path)
        print("已还原自", os.path.basename(baks[-1]))
        return 0

    data = json.load(open(path, encoding="utf-8"))
    acts = data.get("acts") or []
    n_changed = 0
    skipped = []
    for a in acts:
        new, changed, notes, skip = fix_act(a)
        if skip and skip != "SKIP_OK":
            skipped.append((a.get("no"), a.get("title"), skip))
            continue
        if skip == "SKIP_OK":
            # 时间轴不动，但 clean 过的正文（删 scenetrans 等）仍要写回
            if not changed:
                continue
            if "--dry" in flags:
                print("=" * 74)
                print("ACT-%s %s —— 时间轴本来就够，只清无效标签" % (a.get("no"), a.get("title")))
            a["prompt"] = new
            n_changed += 1
            continue
        if not changed:
            continue
        n_changed += 1
        if "--dry" in flags:
            print("=" * 74)
            print("ACT-%s %s" % (a.get("no"), a.get("title")))
            for n in notes:
                print("   ·", n)
            print("   旧时间轴：" + " ".join(re.findall(r"【([\d.]+-[\d.]+s)", a.get("prompt") or "")))
            print("   新时间轴：" + " ".join(re.findall(r"【([\d.]+-[\d.]+s)", new)))
        a["prompt"] = new

    print("=" * 74)
    print("%s：%d/%d 幕被修改" % ("[dry]" if "--dry" in flags else "[已写回]", n_changed, len(acts)))
    if skipped:
        print("\n重排无解，需改台词或拆幕（%d 幕）：" % len(skipped))
        for no, title, why in skipped:
            print("  ACT-%s %s —— %s" % (no, title, why))
    if "--dry" not in flags:
        json.dump(data, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print("写回", path)
    return 0


if __name__ == "__main__":
    sys.exit(main())

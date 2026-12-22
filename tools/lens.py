# -*- coding: utf-8 -*-
"""镜头语言体检（运镜 / 角度 / 构图 / 景别）

用法：
    python tools/lens.py "示例剧集_第02集/分镜圣经_xxx.json"
    python tools/lens.py <包目录>            # 自动找包内唯一的分镜 JSON

只读，不改任何文件。输出四张表：
    1) 运镜分布    —— 一个包用了几种运镜，哪种被重复到发腻
    2) 相邻重复    —— 连续两段同运镜 / 同景别 / 同角度
    3) 构图重复    —— 多段共用同一句构图（呆板的头号元凶）
    4) 泄漏        —— 运镜行里混进景别词或角度词（会把 infer 的判定带跑）

规则来源：.workbuddy/memory/参考-运镜与镜头语言.md
"""
import json
import os
import re
import sys

# ── 运镜十一式：内部键 → (中文, 英文, 写法骨架, 什么时候用, 别用在哪) ──
MOVES = {
    "static":   ("固定",     "static shot",     "固定镜头，机位不动",
                 "情绪悬停、空气凝住、等一个反应", "连续动作段（会显得死）"),
    "dolly-in": ("推近",     "dolly in",        "镜头匀速向前推近，主体在画面里变大",
                 "情绪收紧、逼近答案、台词落点", "已经是大特写的脸（再推就顶脸）"),
    "dolly-out": ("拉远",    "dolly out",       "镜头匀速向后拉远，主体在画面里变小",
                 "抽离、孤立、交代他与环境的比例", "需要看清表情的段"),
    "pan":      ("横摇",     "pan left/right",  "机位不动，镜头水平摇过",
                 "扫过一排人、交代横向空间", "主体在动（摇不住）"),
    "tilt":     ("纵摇",     "tilt up/down",    "机位不动，镜头上下摇",
                 "从脚到头、从脸到手上的物件", "5 秒内摇超过 60 度"),
    "truck":    ("横移",     "truck left/right", "镜头侧向平移，与主体平行",
                 "跟人走过一段、平视掠过人群", "空间太窄（会撞前景）"),
    "pedestal": ("升降",     "pedestal up/down", "机位垂直升降，视角保持水平",
                 "从腰部升到头部、露出脚下的地形", "同时还要转向（易散）"),
    "zoom":     ("变焦",     "zoom in/out",     "机位不动，只改变焦距",
                 "要压缩空间、把远处的东西「抽」过来", "要空间感（那是推，不是变焦）"),
    "crane":    ("摇臂",     "crane shot",      "摇臂升起（或划弧），视角大幅抬高",
                 "结尾揭示场面、从人到全景的转场", "5 秒长段（幅度太大晃）"),
    "aerial":   ("航拍",     "aerial shot",     "高空平滑掠过",
                 "开场交代城市／地形", "有台词的人物段"),
    "tracking": ("横移跟随", "tracking shot",   "镜头跟着主体往前走，保持同一距离",
                 "走路、奔跑、穿过人群", "原地不动的内心戏"),
    "arc":      ("环绕",     "arc shot",        "镜头绕主体划半圈，角度不超过 120 度",
                 "关系确立、对峙、把两人放进同一个弧", "角色卡单视图（会变形）"),
    "whip":     ("甩镜",     "whip pan",        "镜头急速横甩，中途带运动模糊，末了定住",
                 "转场、被打断、注意力硬切", "有台词的段（口型跟不上）"),
    "handheld": ("手持",     "handheld",        "手持轻微晃动",
                 "混乱、追逐、纪实", "对话与特写（会像手机拍的）"),
    "focus":    ("焦点转移", "rack focus",      "机位不动，焦点从一处拉到另一处",
                 "一镜交代两件事、递注意力", "两个主体都虚（像没对上焦）"),
}

# 关键词 → 运镜（顺序即优先级；与 server.py 的 _infer_shot 保持同一套词）
MOVE_RE = [
    ("focus",    r"焦点.*(移|落|转|递)|跟焦|焦点从"),
    ("whip",     r"甩镜|急甩|横甩"),
    ("arc",      r"环绕|绕拍|划弧|半圈"),
    ("aerial",   r"航拍|无人机|高空掠过"),
    ("crane",    r"摇臂"),
    ("pedestal", r"升降|垂直升|垂直降"),
    ("tracking", r"跟拍|跟随|跟着.*走|追着"),
    ("truck",    r"横移|侧移|平移"),
    ("tilt",     r"纵摇|上下摇|往上摇|往下摇"),
    ("pan",      r"横摇|摇过|摇镜"),
    ("zoom",     r"变焦"),
    ("dolly-in", r"推近|推进|推向|缓缓推|往.*推|往前压|向前压|压过去"),
    ("dolly-out", r"拉远|后拉|往后拉|拉开|拉成|往后退镜"),
    ("static",   r"固定|静止|定格|不动"),
    ("handheld", r"手持|抖动"),
]

SIZE_WORDS = r"大特写|特写|近景|中近景|中景|中全景|全景|远景|大远景"
ANGLE_WORDS = r"低角度仰拍|仰拍|仰视|俯拍|俯视|顶拍|过肩|荷兰角"

FIELDS = ("画面基调", "景别", "构图", "镜头焦段", "镜头角度", "运镜", "主体定义",
          "任务概述", "详细描述", "表演落点", "武戏物理落点", "情绪落点",
          "全片环境音", "画外配乐")


def _field(prompt, name):
    m = re.search(r"(?m)^%s：(.+)$" % name, prompt)
    return m.group(1).strip() if m else ""


def _section(prompt, name):
    """从「name：」开始截到下一个已知字段之前（可跨行）。

    详细描述在本工作台是「详细描述：\\n【0.0-0.8s …】…」，用行内取值会取空，
    退化成整段 prompt 猜运镜，会读到主体定义里的「推向」「摇」等词，判断必错。
    """
    labels = "|".join(FIELDS)
    m = re.search(r"(?m)^%s：[ \t]*\n?(.*?)(?=\n(?:%s)：|\Z)" % (name, labels), prompt, re.S)
    return m.group(1).strip() if m else ""


CAM = re.compile(r"镜头|机位|摄像机|画面从|视角从")


def _cam_clauses(text):
    """只保留「镜头做主语」的分句。

    动作段里满是「往外推」「不动」「往下压」，这些是人与物的动作，不是运镜。
    直接对整段正则匹配，会把段15 的「气环一圈一圈往外推」当成推镜、
    把段04 的「汗珠不动」当成固定镜头 —— 判断必错。
    """
    parts = re.split(r"[；。，、：\n]", text)
    return "；".join(x for x in parts if CAM.search(x))


def _guess_move(prompt):
    """优先看「运镜：」行；退到「镜头做主语的描述」；都没有就算未声明。"""
    line = _field(prompt, "运镜")
    if line:
        for key, pat in MOVE_RE:
            if re.search(pat, line):
                return key, True
        return "undecided", True
    cam = _cam_clauses(_section(prompt, "详细描述"))
    if cam:
        for key, pat in MOVE_RE:
            if re.search(pat, cam):
                return key, False
    return "undecided", False


def load(path):
    if os.path.isdir(path):
        cands = [os.path.join(path, f) for f in os.listdir(path)
                 if f.endswith(".json") and ("分镜" in f or "storyboard" in f.lower())]
        if not cands:
            sys.exit("包目录里没找到分镜 JSON：%s" % path)
        path = cands[0]
    with open(path, encoding="utf-8") as f:
        return json.load(f), path


def report(data, path):
    acts = data.get("acts") or []
    rows = []
    for a in acts:
        p = a.get("prompt") or ""
        mv, declared = _guess_move(p)
        rows.append(dict(
            no=a.get("no"), title=(a.get("title") or "").strip(),
            size=_field(p, "景别"), comp=_field(p, "构图"), lens=_field(p, "镜头焦段"),
            angle=_field(p, "镜头角度"), move_line=_field(p, "运镜"),
            move=mv, declared=declared, chars=len(p)))

    print("=" * 78)
    print("镜头语言体检  %s" % os.path.basename(path))
    print("段数 %d ／ 总长 %.1f 秒 ／ 正文 %d–%d 字" % (
        len(rows), sum(a.get("dur") or 0 for a in acts),
        min(r["chars"] for r in rows), max(r["chars"] for r in rows)))
    print("=" * 78)

    # 1) 运镜分布
    print("\n[1] 运镜分布")
    from collections import Counter
    dec = [r for r in rows if r["move"] != "undecided"]
    und = [r["no"] for r in rows if r["move"] == "undecided"]
    c = Counter(r["move"] for r in dec)
    for k, n in c.most_common():
        zh, en = MOVES.get(k, (k, k))[:2]
        print("  %-10s %-14s %2d 段  %s" % (zh, en, n, "#" * n))
    if und:
        print("  未声明      （镜头没交代怎么动）%2d 段  %s"
              % (len(und), "#" * len(und)))
    kinds = len([k for k in c if k != "undecided"])
    if kinds <= 3 and len(rows) >= 10:
        print("  !! 只用 %d 种运镜 —— 这是『呆板』的直接原因，一集 15 段至少要 5 种"
              % kinds)
    if dec:
        top, tn = c.most_common(1)[0]
        if tn / max(len(dec), 1) > 0.4:
            print("  !! 「%s」占 %.0f%%，超过 40%% 就会让全片像同一个镜头在重复"
                  % (MOVES.get(top, ("?",))[0], 100.0 * tn / len(dec)))
    miss = [r["no"] for r in rows if not r["declared"]]
    if miss:
        print("  !! 缺「运镜：」行 %d 段（段 %s%s）—— 只剩散文里的弱指令，H3 容易干脆不动"
              % (len(miss), "、".join(str(x) for x in miss[:10]),
                 " 等" if len(miss) > 10 else ""))

    # 2) 相邻重复
    print("\n[2] 相邻重复")
    bad = 0
    for i in range(1, len(rows)):
        a, b = rows[i - 1], rows[i]
        hit = []
        if a["move"] == b["move"] and a["move"] == "undecided":
            hit.append("两段都没写运镜")
        elif a["move"] == b["move"] and a["move"] != "static":
            hit.append("运镜同为%s" % MOVES.get(a["move"], ("?",))[0])
        if a["angle"] == b["angle"] and a["angle"]:
            hit.append("角度同")
        if a["size"].split("→")[-1] == b["size"].split("→")[-1] and a["size"]:
            hit.append("末镜景别同")
        if hit:
            bad += 1
            print("  段%02d→%02d  %s" % (a["no"], b["no"], "、".join(hit)))
    if not bad:
        print("  无（连续两段没有撞同一套镜头）")

    # 3) 构图重复
    print("\n[3] 构图重复")
    cc = Counter(r["comp"] for r in rows if r["comp"])
    if not cc:
        print("  没有「构图：」行 —— 构图等于没写，模型只能自己摆")
    for txt, n in cc.most_common():
        if n > 1:
            segs = [str(r["no"]) for r in rows if r["comp"] == txt]
            print("  %d 段共用同一句（段 %s）：" % (n, "、".join(segs)))
            print("    「%s」" % (txt[:60] + ("…" if len(txt) > 60 else "")))
    if cc and max(cc.values()) == 1:
        print("  每段构图都不同，合格")

    # 4) 泄漏
    print("\n[4] 字段泄漏")
    leak = 0
    for r in rows:
        line = r["move_line"]
        if not line:
            continue
        if re.search(SIZE_WORDS, line):
            leak += 1
            print("  段%02d 运镜行里有景别词，会把景别判定带跑：%s" % (r["no"], line[:44]))
        if re.search(ANGLE_WORDS, line):
            leak += 1
            print("  段%02d 运镜行里有角度词，会把机位判定带跑：%s" % (r["no"], line[:44]))
        if len(re.findall(r"推|拉|摇|移|升|降|甩|绕|变焦", line)) > 2:
            leak += 1
            print("  段%02d 一行里塞了多个运镜（只留一个主运镜）：%s" % (r["no"], line[:44]))
    if not leak:
        print("  无")

    print("\n[5] 逐段速览")
    for r in rows:
        print("  %02d %-12s %-9s %-7s %-9s %s" % (
            r["no"], r["title"][:12], r["size"][:9], r["angle"][:7],
            MOVES.get(r["move"], ("?",))[0], (r["move_line"] or "—")[:40]))


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    data, path = load(sys.argv[1])
    report(data, path)


if __name__ == "__main__":
    main()

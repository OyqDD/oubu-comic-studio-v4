# -*- coding: utf-8 -*-
"""从分镜 JSON 生成「豆包生图任务清单」

为什么需要它：`assets_meta` 里往往只有个 key 和英文名（图片8 / Blackwater street），
desc 是空的，拿这个去让豆包出图基本靠猜。真正的外观描述藏在每幕 prompt 的
`subject_definitions` 段里，而且带 `<Picture N>` 指回本幕第 N 张参考图 —— 可以精确回填到 key。

用法：
    python tools/gen_asset_tasks.py "D:\\...\\分镜圣经_第八集_v2.json"
    python tools/gen_asset_tasks.py <json> -o docs/第八集生图清单.md
"""
import argparse
import json
import os
import re
import sys
from collections import Counter, OrderedDict

TYPE_CN = {"character": "角色", "scene": "场景", "prop": "道具"}
ROLE_CN = {"character": "角色", "scene": "场景", "prop": "道具"}


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def norm_amap(d):
    """assets_meta 兼容 dict / list 两种写法"""
    am = d.get("assets_meta")
    if isinstance(am, dict):
        return am
    out = {}
    if isinstance(am, list):
        for it in am:
            if isinstance(it, dict) and it.get("key"):
                out[str(it["key"])] = {"name": it.get("name") or "",
                                       "type": it.get("type") or "other",
                                       "desc": it.get("desc") or ""}
    return out


def subject_block(prompt):
    """取 subject_definitions 段（到 summary 之前）"""
    m = re.search(r"subject_definitions\s*:(.*?)\n\s*summary\s*:", prompt or "", re.S)
    if m:
        return m.group(1)
    m = re.search(r"subject_definitions\s*:(.*?)(?:\n\s*\n|\Z)", prompt or "", re.S)
    return m.group(1) if m else ""


SUB_RE = re.compile(r"-\s*<Subject\s*(\d+)>\s*:\s*([^\n]+)")


def parse_subjects(block):
    """返回 [(subject_no, 描述, [picture_no...])]

    描述里末尾的 `, from <Picture 1>, <Picture 3>` 去掉，但图片序号保留 —— 它决定描述属于哪个 key。
    """
    out = []
    for m in SUB_RE.finditer(block):
        no = int(m.group(1))
        body = m.group(2).strip()
        pics = [int(x) for x in re.findall(r"<Picture\s*(\d+)>", body)]
        # 去掉 `from <Picture 1>, <Picture 3>` 和 `Generate purely from this description.` 这类尾巴
        body = re.sub(r",?\s*from\s*<Picture\s*\d+>(?:\s*,?\s*<Picture\s*\d+>)*", "", body)
        body = re.sub(r"<Picture\s*\d+>", "", body)
        body = re.sub(r"\.?\s*Generate purely from this description\.?", "", body).strip(" ,;.")
        out.append((no, body, pics))
    return out


def collect(d):
    """key → {cn, type, roles, descs(Counter), acts:[]}

    两条映射通道，各管一类资产：
      A. 角色：描述以 assets_meta.name（英文人名）开头 → 直接归到该 key。最可靠。
      B. 场景/道具：本幕第 N 张参考图 ↔ <Subject N> / from <Picture N>。
         （Subject 序号是「按幕」的，不能全局复用，所以只在同幕内对应）
    """
    amap = norm_amap(d)
    info = OrderedDict()

    def slot(k):
        if k not in info:
            info[k] = {"cn": Counter(), "type": "", "roles": Counter(),
                       "descs": Counter(), "acts": []}
        return info[k]

    en_name = {}
    for k, v in amap.items():
        s = slot(k)
        s["type"] = v.get("type") or s["type"]
        nm = (v.get("name") or "").strip()
        if nm and not re.search(r"[\u4e00-\u9fff]", nm):
            en_name[k] = nm.lower()
            s["en"] = nm

    acts = d.get("acts") or []
    for a in acts:
        no = a.get("no")
        rmeta = a.get("refs_meta") or []
        keyed = []          # 本幕第 i 张参考图（1-based）→ (key, note, role)
        if rmeta:
            for rm in rmeta:
                if isinstance(rm, dict) and rm.get("key"):
                    keyed.append((str(rm["key"]), rm.get("note") or "", rm.get("role") or ""))
        if not keyed:
            for r in (a.get("refs") or []):
                s2 = str(r)
                k = re.split(r"[：:]", s2, 1)[0].strip()
                note = s2.split("：", 1)[1] if "：" in s2 else ""
                keyed.append((k, note, ""))

        for k, note, role in keyed:
            s = slot(k)
            if note:
                s["cn"][note.strip()] += 1
            if role:
                s["roles"][role] += 1
            if no not in s["acts"]:
                s["acts"].append(no)

        subs = parse_subjects(subject_block(a.get("prompt") or ""))

        # A) 角色：描述以英文人名开头
        for sno, body, pics in subs:
            low = body.lower()
            for k, nm in en_name.items():
                if low.startswith(nm):
                    slot(k)["descs"][body] += 1
                    break

        # B) 场景 / 道具：同幕内 Picture N ↔ 第 N 张参考图
        for sno, body, pics in subs:
            for pno in (pics or [sno]):
                if not (1 <= pno <= len(keyed)):
                    continue
                k, note, role = keyed[pno - 1]
                typ = (slot(k)["type"] or role)
                if typ not in ("scene", "prop"):
                    continue
                slot(k)["descs"][body] += 1
    return info


def pick_cn(s):
    """中文名：优先 refs_meta 的中文 note（assets_meta.name 常是英文）"""
    cands = [(n, c) for n, c in s["cn"].items() if c > 0 and re.search(r"[\u4e00-\u9fff]", n)]
    if cands:
        return max(cands, key=lambda x: x[1])[0]
    en = [n for n, c in s["cn"].items() if c > 0]
    if en:
        return max(en, key=lambda x: s["cn"][x])
    return ""


def pick_desc(s):
    """外观描述：优先和资产英文名重合度高的，其次出现次数多的，最后取最长

    场景类光靠「第 N 张参考图 ↔ Subject N」会错位（不同幕 refs 顺序不一样），
    用英文名关键词重合度能把它拉回来，比如 Blackwater street ↔ "the border town's main street…"。
    """
    if not s["descs"]:
        return ""
    words = re.findall(r"[a-z]{3,}", (s.get("en") or "").lower())

    def score(kv):
        body, cnt = kv
        low = body.lower()
        ov = sum(1 for w in words if w in low)
        return (ov, cnt, len(body))

    return max(s["descs"].items(), key=score)[0]


def sort_key(k):
    m = re.search(r"(\d+)", k)
    return (int(m.group(1)) if m else 9999, k)


def build_md(d, src):
    info = collect(d)
    amap = norm_amap(d)
    keys = sorted(set(list(amap.keys()) + list(info.keys())), key=sort_key)

    rows_assets = []
    for k in keys:
        s = info.get(k) or {"cn": Counter(), "type": "", "roles": Counter(), "descs": Counter(), "acts": []}
        cn = pick_cn(s)
        typ = s["type"] or (s["roles"].most_common(1)[0][0] if s["roles"] else "other")
        desc = pick_desc(s)
        rows_assets.append((k, cn, typ, desc, s["acts"]))

    n_char = sum(1 for r in rows_assets if r[2] == "character")
    n_scene = sum(1 for r in rows_assets if r[2] == "scene")
    n_prop = sum(1 for r in rows_assets if r[2] == "prop")

    L = []
    L.append("# 生图任务清单（由分镜 JSON 自动生成）")
    L.append("")
    L.append("源文件：`%s`" % os.path.basename(src))
    L.append("")
    L.append("- 共 **%d** 个资产：角色 %d / 场景 %d / 道具 %d"
             % (len(rows_assets), n_char, n_scene, n_prop))
    L.append("- 幕数 %d，总时长 %.1f 秒"
             % (len(d.get("acts") or []),
                sum((_dur(a) for a in (d.get("acts") or [])), 0.0)))
    L.append("")
    L.append("## 一、直接粘给豆包的指令")
    L.append("")
    L.append("> 你是短剧美术指导。按下面的清单逐张出图，**每张单独输出一张图**，")
    L.append("> 文件名严格用清单里的编号（`图片1`、`图片2`…），不要改名、不要加前缀、不要拼四宫格。")
    L.append(">")
    L.append("> 规则：")
    L.append("> - **角色** = 单人四视图（正面特写 / 正面全身 / 侧面 / 背面）+ 纯白背景，全身完整不裁切，服装发型首饰严格一致；")
    L.append("> - **场景** = **空镜，画面里绝对不能有人**，只交代建筑结构、陈设、光源方向、时间；")
    L.append("> - **道具** = 单件特写，干净背景，看得清材质与纹样；")
    L.append("> - 全部 16:9，实拍电影质感（ARRI 摄影机、35mm 镜头、自然皮肤纹理、胶片颗粒），")
    L.append(">   禁止动漫、禁止 3D 渲染、禁止插画感。")
    L.append(">")
    L.append("> 清单：")
    for i, (k, cn, typ, desc, acts) in enumerate(rows_assets, 1):
        label = TYPE_CN.get(typ, typ)
        body = desc or "（JSON 里没有外观描述，按名字理解：%s）" % (cn or k)
        L.append("> %d. `%s` — %s：%s%s" % (i, k, label, (cn + "，") if cn else "", body))
    L.append("")
    L.append("## 二、逐条明细（核对用）")
    L.append("")
    L.append("| key | 中文名 | 类型 | 引用幕数 | 外观 / 画面描述 |")
    L.append("|---|---|---|---|---|")
    for k, cn, typ, desc, acts in rows_assets:
        d1 = (desc or "").replace("|", "\\|")
        if len(d1) > 260:
            d1 = d1[:260] + "…"
        L.append("| `%s` | %s | %s | %d | %s |"
                 % (k, cn or "—", TYPE_CN.get(typ, typ), len(acts), d1 or "—"))
    L.append("")
    L.append("## 三、出完图之后")
    L.append("")
    L.append("1. 文件名必须是 `图片1.png` … `图片%d.png`（和上表 key 一致）；" % len(rows_assets))
    L.append("2. 全部放进分镜目录下的 `assets/`；")
    L.append("3. 分镜 JSON 一个字都不用改（`assets` 字段已经写好了对应关系）；")
    L.append("4. 自检：`python tools/check_package.py \"<分镜目录或zip>\"`；")
    L.append("5. 工作台里「📁 分镜源」重载即可看到资产库。")
    L.append("")
    return "\n".join(L)


def _dur(a):
    v = a.get("duration")
    if isinstance(v, (int, float)) and v > 0:
        return float(v)
    def tc(s):
        p = re.findall(r"\d+", str(s or ""))[:3]
        return int(p[0]) * 60 + int(p[1]) + int(p[2]) / 1000.0 if len(p) >= 3 else 0.0
    d = tc(a.get("end")) - tc(a.get("start"))
    return d if d > 0 else 5.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("json_path")
    ap.add_argument("-o", "--out", default="")
    a = ap.parse_args()
    if not os.path.isfile(a.json_path):
        print("找不到文件:", a.json_path)
        return 1
    d = load(a.json_path)
    if not d.get("acts"):
        print("这不是分镜 JSON（没有 acts）")
        return 1
    md = build_md(d, a.json_path)
    out = a.out or os.path.join(os.path.dirname(os.path.abspath(a.json_path)), "生图任务清单.md")
    with open(out, "w", encoding="utf-8") as f:
        f.write(md)
    print("已生成:", out, "(%.1f KB)" % (len(md) / 1024.0))
    return 0


if __name__ == "__main__":
    sys.exit(main())

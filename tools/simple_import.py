# -*- coding: utf-8 -*-
"""极简导入：一堆图片 + 一段段提示词 → 欧布布能直接跑的标准分镜包。

    python tools/simple_import.py <输入目录或zip> --out <剧集目录> [选项]

设计目标：**输入侧零格式要求**。
你不需要写 JSON、不需要数槽位、不需要记 <Picture N> 还是 @图片N，
只要把「这一幕用哪些图」和「这一幕说什么」放在一起，剩下的自动做掉。

支持的输入结构（自动识别，谁先命中用谁）
---------------------------------------------
A. 子目录模式（最推荐）
   输入/01/  ← 图片随便几、随便叫；提示词放 01.txt 或 prompt.md
   输入/02/
   ...

B. 同前缀平铺
   输入/01_凌风.png  输入/01_苏清.png  输入/01.txt
   输入/02_1.png     输入/02_2.png       输入/02.prompt.md

C. 数量配对
   图片 N 张、文本 N 个，各自自然排序后一一对应

D. 提示词总表
   输入/prompts.json（[{"prompt":"..."}, ...] 或 {"1":"...","2":"..."}）
   + 图片按 A/B/C 规则分组

自动做的事
---------------------------------------------
1. 幕号、时间码：按顺序累加，每幕时长 = 提示词里的时间片最大值，没有就用 --sec
2. 参考图：全部复制进 <out>/assets/，按 md5 去重，跨幕同一张图**复用同一个图片N**
3. 引用编号：提示词里 @图片3 / 图片3 / <Picture 3> / 【图片3】 全部认，
   按本幕 refs 自动换成本幕槽位号（写资产号也不会错位）
4. 一句图都没提：自动在开头补 <Subject N> 绑定，正文一个字不动
5. role：按文件名关键词判 character / scene，判不准的留 ref

选项
---------------------------------------------
  --sec 8.0          没有时间片时每幕时长
  --title NAME       剧集标题（默认取输入目录名）
  --dry              只报告，不写任何文件
  --force            目标目录已有文件时覆盖
  --bind             提示词一句图都没提时，自动补 <Subject N> 绑定段
                     **默认关闭**：提示词原样进 ComfyUI，不加任何一段文字

提示词处理原则
---------------------------------------------
原样。一个字都不改、不加六段式、不补 summary / retention_analysis / 声音声明。
唯一被动的是「指图编号」——你写 @图片3 / 图片3 / <Picture 3> / 【图片3】，
软件按本幕 refs 自己算成槽位号，因为 ComfyUI 只认槽位号，不改就指错图。
这一步只动数字，不碰任何文字。

输出
---------------------------------------------
  <out>/assets/图片1.png ...
  <out>/分镜圣经_<title>.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import zipfile

IMG_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
TXT_EXT = (".txt", ".md", ".prompt", ".text")

# 时间片：四种写法都认（跟 preflight_pkg 保持一致）
_TC_RANGE = [
    re.compile(r"\[\s*Shot\s*\d+[^\]\d]*(\d+(?:\.\d+)?)\s*[-–~至]\s*(\d+(?:\.\d+)?)\s*s?"),
    re.compile(r"【[^】\d]*(\d+(?:\.\d+)?)\s*[-–~至]\s*(\d+(?:\.\d+)?)\s*s?[^】]*】"),
    re.compile(r"^\s*(\d+(?:\.\d+)?)\s*[-–~至]\s*(\d+(?:\.\d+)?)\s*s?\s*[：:]?", re.M),
]

SCENE_KW = ("场景", "空镜", "背景", "环境", "地图", "远景", "bg", "background", "scene", "环境图", "全景")
CHAR_KW = ("角色", "人物", "卡", "character", "char", "portrait", "设定", "立绘", "形象")


# ---------------------------------------------------------------- 小工具
def natkey(s):
    """自然排序：'a10' 排在 'a9' 后面。"""
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", str(s))]


def md5_of(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def guess_role(fname, ref_text=""):
    """按文件名 + 引用描述猜 role。只影响两件事：
    character → 台词说话人解析、同音错字纠正；
    scene     → 跨场景时不做首帧锚定（避免把上一场的人带进新场景）。
    """
    s = (fname + " " + ref_text).lower()
    if any(k in s for k in SCENE_KW):
        return "scene"
    if any(k in s for k in CHAR_KW):
        return "character"
    stem = os.path.splitext(os.path.basename(fname))[0]
    if re.fullmatch(r"[\u4e00-\u9fff]{2,4}", stem):
        return "character"          # 纯 2~4 汉字且不含场景词，大概率是人名
    return "ref"


def _tc_secs(s):
    """'2.5' / '00:04.000' / '1:02.5' → 秒"""
    v = 0.0
    for p in str(s).split(":"):
        v = v * 60 + float(p)
    return v


# 一个时间片段：「起点 - 终点」，两端都允许 mm:ss.mmm 或纯秒
_RANGE_IN = re.compile(
    r"(\d{1,2}:\d{2}(?:\.\d+)?|\d+(?:\.\d+)?)\s*[-–~至]\s*"
    r"(\d{1,2}:\d{2}(?:\.\d+)?|\d+(?:\.\d+)?)")


def detect_duration(text, default=8.0):
    """从提示词里推断时长：取最晚的时间片结束点。

    只在三种「确定是时间片」的上下文里找，避免把「3-5只恶魔」当成时间：
      ① [Shot N | 00:00.000-00:02.500] 方括号内
      ② 【0-2.5s 抬头】 / 【0—2.6 连续战斗】 方头括号内
      ③ 行首独立时间行  0—2.5
    """
    t = text or ""
    mx = 0.0

    for m in re.finditer(r"\[\s*Shot\s*\d+([^\]]*)\]", t, re.I):
        for _, b in _RANGE_IN.findall(m.group(1)):
            try:
                mx = max(mx, _tc_secs(b))
            except Exception:
                pass

    for m in re.finditer(r"【([^】]*)】", t):
        for _, b in _RANGE_IN.findall(m.group(1)):
            try:
                mx = max(mx, _tc_secs(b))
            except Exception:
                pass

    for m in re.finditer(r"^\s*(\d{1,2}:\d{2}(?:\.\d+)?|\d+(?:\.\d+)?)\s*[-–~至]\s*"
                         r"(\d{1,2}:\d{2}(?:\.\d+)?|\d+(?:\.\d+)?)\s*s?\s*$", t, re.M):
        try:
            mx = max(mx, _tc_secs(m.group(2)))
        except Exception:
            pass

    if 1.0 <= mx <= 15.0:
        return round(mx, 2), "提示词时间片"
    return float(default), "默认"


def has_pic_ref(text):
    return bool(re.search(r"<\s*Picture|@\s*(?:图片|图|Picture)|【\s*图片|\[\s*图片", text or "", re.I))


# ---------------------------------------------------------------- 扫描输入
def _is_img(fn):
    return os.path.splitext(fn)[1].lower() in IMG_EXT


def _is_txt(fn):
    return os.path.splitext(fn)[1].lower() in TXT_EXT


def _read_text(path):
    for enc in ("utf-8-sig", "utf-8", "gbk", "utf-16"):
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read().strip()
        except Exception:
            continue
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read().strip()


# 一个文本文件里分多幕的标记。只认明确的，避免把 markdown 小标题当分幕。
_SCENE_MARK = re.compile(
    r"^\s*(?:"
    r"-{3,}|={3,}|"
    r"#{1,4}\s*(?:第\s*\d+\s*[幕段场]|ACT[-\s_]?\d+|场景\s*\d+|[Ss]cene\s*\d+)|"
    r"【\s*第?\s*\d+\s*[幕段场]\s*】|"
    r"第\s*\d+\s*[幕段场]\s*[:：]?\s*$|"
    r"\[?\s*ACT[-\s_]?\d+\s*\]?\s*[:：]?\s*$"
    r")")


def split_scenes(text):
    """把「一个文本里写了 N 幕」切成 N 段。切不出来就返回 [原文]。"""
    t = (text or "").strip()
    if not t:
        return []
    lines = t.splitlines()
    hit = [i for i, ln in enumerate(lines) if _SCENE_MARK.match(ln)]
    if not hit:
        return [t]
    out = []
    head = "\n".join(lines[:hit[0]]).strip()
    if head:
        out.append(head)
    for a, b in zip(hit, hit[1:] + [len(lines)]):
        seg = "\n".join(lines[a + 1:b]).strip()
        if seg:
            out.append(seg)
    return out or [t]


def scan_groups(src):
    """返回 [{label, images:[path], text:str, text_src:path}]"""
    groups = []

    # ---- A 子目录模式
    subs = [d for d in sorted(os.listdir(src), key=natkey)
            if os.path.isdir(os.path.join(src, d))]
    if subs:
        for d in subs:
            full = os.path.join(src, d)
            files = sorted(os.listdir(full), key=natkey)
            imgs = [os.path.join(full, f) for f in files if _is_img(f)]
            txts = [os.path.join(full, f) for f in files if _is_txt(f)]
            if not imgs and not txts:
                continue
            text = ""
            # 优先 prompt.*
            pref = [t for t in txts if "prompt" in os.path.basename(t).lower()]
            pick = (pref or txts or [None])[0]
            if pick:
                text = _read_text(pick)
            groups.append({"label": d, "images": imgs, "text": text,
                           "text_src": pick, "mode": "子目录"})
        if groups:
            return groups, "子目录"

    # ---- 顶层平铺
    files = [f for f in sorted(os.listdir(src), key=natkey)
             if os.path.isfile(os.path.join(src, f))]
    imgs = [f for f in files if _is_img(f)]
    txts = [f for f in files if _is_txt(f)]

    # 全局提示词总表
    jf = [f for f in files if f.lower().endswith((".json", ".jsonl"))]
    table = None
    for f in jf:
        try:
            raw = _read_text(os.path.join(src, f))
            if f.lower().endswith(".jsonl"):
                obj = [json.loads(x) for x in raw.splitlines() if x.strip()]
            else:
                obj = json.loads(raw)
            if isinstance(obj, list) and obj and (isinstance(obj[0], str) or "prompt" in obj[0]):
                table = [x if isinstance(x, str) else x.get("prompt", "") for x in obj]
            elif isinstance(obj, dict):
                items = obj.get("acts") or obj.get("prompts") or None
                if isinstance(items, list):
                    table = [x.get("prompt", "") if isinstance(x, dict) else str(x) for x in items]
                elif all(str(k).isdigit() for k in obj):
                    table = [obj[k] for k in sorted(obj, key=lambda x: int(x))]
            if table:
                break
        except Exception:
            continue

    # 同前缀平铺
    pref_map = {}
    for f in imgs:
        stem = os.path.splitext(f)[0]
        m = re.match(r"^(\d+|[a-zA-Z]+\d+)[-_ .]", stem)
        key = m.group(1) if m else None
        if key:
            pref_map.setdefault(key, []).append(f)
    pref_txt = {}
    for f in txts:
        stem = os.path.splitext(f)[0]
        for suf in (".prompt", ".text"):
            if stem.lower().endswith(suf):
                stem = stem[: -len(suf)]
        m = re.match(r"^(\d+|[a-zA-Z]+\d+)$", stem)
        if m:
            pref_txt[m.group(1)] = f

    if pref_map and (set(pref_map) & set(pref_txt)):
        for k in sorted(pref_map, key=natkey):
            text = _read_text(os.path.join(src, pref_txt[k])) if k in pref_txt else ""
            groups.append({"label": k,
                           "images": [os.path.join(src, x) for x in pref_map[k]],
                           "text": text,
                           "text_src": os.path.join(src, pref_txt[k]) if k in pref_txt else None,
                           "mode": "同前缀"})
        return groups, "同前缀"

    # 提示词总表 + 图片顺序配对
    if table:
        n = min(len(table), len(imgs))
        for i in range(n):
            groups.append({"label": "%02d" % (i + 1), "images": [os.path.join(src, imgs[i])],
                           "text": table[i], "text_src": None, "mode": "总表配对"})
        if len(table) != len(imgs):
            print("  ⚠️ 提示词 %d 段 vs 图片 %d 张，按少的配对，多出的忽略"
                  % (len(table), len(imgs)))
        return groups, "总表配对"

    # 顺序配对
    if imgs and len(imgs) == len(txts):
        for i, (im, tx) in enumerate(zip(imgs, txts)):
            groups.append({"label": "%02d" % (i + 1), "images": [os.path.join(src, im)],
                           "text": _read_text(os.path.join(src, tx)),
                           "text_src": os.path.join(src, tx), "mode": "顺序配对"})
        return groups, "顺序配对"

    # ---- 单文本：整个目录算一幕（多图 = 这一幕的多张参考图）
    # 这是最常见的用法：「这集的图都出了，提示词也写好了」，图和词都在一个文件夹里。
    if len(txts) == 1 and imgs:
        raw = _read_text(os.path.join(src, txts[0]))
        segs = split_scenes(raw)
        if len(segs) <= 1:
            return [{"label": "01",
                     "images": [os.path.join(src, x) for x in imgs],
                     "text": raw, "text_src": os.path.join(src, txts[0]),
                     "mode": "单幕多图"}], "单幕多图（1 幕 %d 图）" % len(imgs)
        # 文本里写了多幕：段数必须等于图片数，否则不猜
        if len(segs) == len(imgs):
            for i, (sg, im) in enumerate(zip(segs, imgs)):
                groups.append({"label": "%02d" % (i + 1),
                               "images": [os.path.join(src, im)], "text": sg,
                               "text_src": os.path.join(src, txts[0]),
                               "mode": "文本切幕"})
            return groups, "文本切幕（%d 幕）" % len(segs)
        return [], ("一个文本里切出 %d 幕，但目录里有 %d 张图，数量对不上。\n"
                    "两种改法：① 把图也分成 %d 组（每幕一个子目录）；"
                    "② 每幕拆成单独的提示词文件（01.txt/02.txt…）"
                    % (len(segs), len(imgs), len(segs)))

    # ---- 只有图没有词
    if imgs:
        for i, im in enumerate(imgs):
            groups.append({"label": "%02d" % (i + 1), "images": [os.path.join(src, im)],
                           "text": "", "text_src": None, "mode": "仅图片"})
        return groups, "仅图片（%d 张，都没有提示词）" % len(imgs)

    return [], "未识别"


# ---------------------------------------------------------------- 主流程
def build(src, out, sec=8.0, title=None, dry=False, force=False, bind=False):
    if src.lower().endswith(".zip"):
        tmp = os.path.join(os.environ.get("TEMP", "."), "_simple_import_" + md5_of(src)[:8])
        if not os.path.isdir(tmp):
            os.makedirs(tmp, exist_ok=True)
            with zipfile.ZipFile(src) as z:
                z.extractall(tmp)
        # zip 里若只有一层目录，钻进去
        inner = [d for d in os.listdir(tmp) if os.path.isdir(os.path.join(tmp, d))]
        top = [f for f in os.listdir(tmp) if os.path.isfile(os.path.join(tmp, f))
               and not f.startswith("__MACOSX")]
        if len(inner) == 1 and not top:
            tmp = os.path.join(tmp, inner[0])
        src = tmp

    if not os.path.isdir(src):
        return {"ok": False, "msg": "输入目录不存在：%s" % src}

    groups, mode = scan_groups(src)
    if not groups:
        if mode and mode != "未识别":
            return {"ok": False, "msg": mode}
        return {"ok": False, "msg": "没认出任何一幕。目录里要放图片 + 提示词文本：\n"
                                    "  · 一幕一个子目录（01/ 里放图 + prompt.txt）\n"
                                    "  · 或 01_1.png / 01_2.png / 01.txt\n"
                                    "  · 或 图片和文本数量一一对应\n"
                                    "  · 或 一个文本文件 + 若干图（= 1 幕多图）"}

    title = title or os.path.basename(os.path.normpath(src)) or "未命名剧集"

    # ---- 图片去重 + 全局编号
    pool = {}          # md5 -> 图片N
    ext_of = {}
    assets = {}        # 图片N -> 文件名
    plan = []          # 每幕：{label, img_keys:[图片N], text, dur, role_of}
    n_img = 0
    for g in groups:
        keys = []
        for p in g["images"]:
            h = md5_of(p)
            if h not in pool:
                n_img += 1
                key = "图片%d" % n_img
                pool[h] = key
                ext_of[key] = os.path.splitext(p)[1].lower() or ".png"
                assets[key] = key + ext_of[key]
            keys.append(pool[h])
        dur, dur_why = detect_duration(g["text"], sec)
        plan.append({"label": g["label"], "keys": keys, "text": g["text"],
                     "dur": dur, "dur_why": dur_why, "srcs": g["images"],
                     "text_src": g.get("text_src"), "mode": g.get("mode")})
        g["_keys"] = keys

    # ---- 组装 acts
    acts = []
    t = 0.0
    warnings = []
    for i, it in enumerate(plan):
        no = i + 1
        keys = it["keys"]
        refs, refs_meta = [], []
        for k in keys:
            src_path = next(p for p, kk in zip(it["srcs"], it["keys"]) if kk == k) if keys else ""
            stem = os.path.splitext(os.path.basename(src_path))[0]
            role = guess_role(stem, stem)
            refs.append("%s：%s" % (k, stem))
            refs_meta.append({"slot": len(refs), "key": k, "role": role, "note": stem})

        text = it["text"] or ""
        if not text:
            warnings.append("第 %d 幕没有提示词（%s），只有图" % (no, it["label"]))
        if text and not has_pic_ref(text) and keys:
            # 默认不动原文。只有显式 --bind 才补绑定段。
            if bind:
                head = "\n".join(
                    "<Subject %d> 是<Picture %d>（参考图：%s），保留参考图中的面部特征、发型、服装与身材比例。"
                    % (j + 1, j + 1, os.path.splitext(os.path.basename(p))[0])
                    for j, (k, p) in enumerate(zip(keys, it["srcs"])))
                text = head + "\n\n" + text
                it["injected"] = True
            else:
                it["no_ref"] = True

        st, en = t, t + it["dur"]
        acts.append({
            "no": no,
            "group": (no - 1) // 5 + 1,
            "title": str(it["label"]),
            "start": _tc(st),
            "end": _tc(en),
            "prompt": text,
            "refs": refs,
            "refs_meta": refs_meta,
            "dialogue": None,
            "shots": None,
        })
        t = en

    data = {
        "meta": {
            "title": title,
            "style": "",
            "acts": len(acts),
            "granularity": "%ds" % int(round(plan[0]["dur"])) if plan else "8s",
            "source": "极简导入 · %s" % mode,
        },
        "assets": assets,
        "assets_meta": [{"key": k, "role": guess_role(os.path.splitext(v)[0]),
                         "note": os.path.splitext(v)[0]} for k, v in assets.items()],
        "acts": acts,
    }

    # ---- 报告
    report = {
        "ok": True, "mode": mode, "acts": len(acts), "assets": len(assets),
        "total_sec": round(t, 2), "dry": dry,
        "groups": [{"no": i + 1, "label": p["label"], "imgs": p["keys"],
                    "sec": p["dur"], "why": p["dur_why"],
                    "refs": bool(p["text"] and has_pic_ref(p["text"])),
                    "injected": bool(p.get("injected")),
                    "no_ref": bool(p.get("no_ref")),
                    "chars": len(p["text"] or "")}
                   for i, p in enumerate(plan)],
        "warnings": warnings,
    }

    if dry:
        return report

    # ---- 落盘
    adir = os.path.join(out, "assets")
    os.makedirs(adir, exist_ok=True)
    written = 0
    for key, fn in assets.items():
        dst = os.path.join(adir, fn)
        if os.path.exists(dst) and not force:
            continue
        # 找到这张图第一次出现的源路径
        srcp = None
        for it in plan:
            for k, p in zip(it["keys"], it["srcs"]):
                if k == key:
                    srcp = p
                    break
            if srcp:
                break
        if srcp:
            shutil.copy2(srcp, dst)
            written += 1

    jname = "分镜圣经_%s.json" % re.sub(r'[\\/:*?"<>|]', "_", title)
    jpath = os.path.join(out, jname)
    if os.path.exists(jpath) and not force:
        report["warnings"].append("JSON 已存在，未覆盖：%s（加 --force 覆盖）" % jname)
    else:
        with open(jpath, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    report["json"] = jpath
    report["assets_dir"] = adir
    report["copied"] = written
    return report


def _tc(sec):
    m = int(sec // 60)
    s = sec - m * 60
    return "%02d:%06.3f" % (m, s)


def main():
    ap = argparse.ArgumentParser(description="极简导入：图片 + 提示词 → 标准分镜包")
    ap.add_argument("src", help="输入目录或 zip")
    ap.add_argument("--out", required=True, help="输出剧集目录")
    ap.add_argument("--sec", type=float, default=8.0, help="没有时间片时每幕时长（默认 8）")
    ap.add_argument("--title", default=None)
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--bind", action="store_true",
                    help="提示词没提图时自动补 <Subject N>（默认不补，原文照传）")
    a = ap.parse_args()

    r = build(a.src, a.out, sec=a.sec, title=a.title,
              dry=a.dry, force=a.force, bind=a.bind)
    if not r.get("ok"):
        print("✘", r.get("msg"))
        return 2

    print("识别模式：%s   幕数 %d   去重后图片 %d   总长 %.2fs%s"
          % (r["mode"], r["acts"], r["assets"], r["total_sec"],
             "  [DRY RUN，未写文件]" if r["dry"] else ""))
    print("-" * 74)
    for g in r["groups"]:
        flags = []
        if g["injected"]:
            flags.append("已补绑定")
        elif g["no_ref"] and g["chars"]:
            flags.append("原文无图引用")
        if not g["chars"]:
            flags.append("⚠无提示词")
        print("  #%-3d %-10s %-28s %5.2fs(%s) %4d字 %s"
              % (g["no"], g["label"][:10],
                 ",".join(g["imgs"])[:28] or "-",
                 g["sec"], g["why"], g["chars"], " ".join(flags)))
    if r["warnings"]:
        print("-" * 74)
        for w in r["warnings"]:
            print("  ⚠", w)
    if not r["dry"]:
        print("-" * 74)
        print("  JSON  :", r.get("json"))
        print("  资产  :", r.get("assets_dir"), "（复制 %d 张）" % r.get("copied", 0))
        print()
        print("  接下来：把剧集目录指到这个文件夹，刷新页面点「🔄 同步并重载」即可出片。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

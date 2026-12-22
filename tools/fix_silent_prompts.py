#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把「无台词的幕」的固定尾部从母本版换成静默版。

问题：母本【强制声明】写的是
    无背景音乐,仅保留环境音与**人声**和音效;…;禁止可读文字(指画面字幕文字,**不含人声台词**)
这句是给台词幕写的。静默幕照抄，等于在提示词接近末尾处授权"可以有人声"，
而「本幕无人说话」写在正文中间、离末尾更远 —— H3 生成音轨时更听靠后的音频描述，
结果画面里凭空冒出无关说话声、喘息、低声呢喃。

本脚本只改「无 <d> 且无 says:」的幕，把：
    「仅保留环境音与人声和音效」 → 「无对白,无旁白,无人声;仅保留环境音与物理音效」
    「(指画面字幕文字,不含人声台词)」 → 「(指画面字幕文字)」
台词幕一个字不动。

用法：
    python tools/fix_silent_prompts.py --dry                 # 只报，不写
    python tools/fix_silent_prompts.py                      # 全部剧集
    python tools/fix_silent_prompts.py --ep 示例剧集第九集    # 只改一集
    python tools/fix_silent_prompts.py --zip 包.zip          # 改 zip（输出 *_silent.zip）

幂等：已经改过的幕再跑不会二次改动。改前自动备份 <json>.bak-silent-<时间戳>。
⚠️ 改 prompt 会让该幕的渲染指纹失效 → 下次渲染会重渲这几幕（这是正确行为）。
"""
import argparse
import glob
import io
import json
import os
import re
import shutil
import sys
import time
import zipfile

ROOT = os.environ.get("OUBU_EP_ROOT", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "剧集"))

# 母本尾部 → 静默版尾部（逐字替换，只碰这两段）
SUB_A = re.compile(r"仅保留环境音与人声和音效")
REP_A = "无对白,无旁白,无人声;仅保留环境音与物理音效"
SUB_B = re.compile(r"[,，]?\s*[（(]\s*指画面字幕文字\s*[,，]\s*不含人声台词\s*[）)]")
REP_B = "(指画面字幕文字)"


def is_silent_act(act):
    """无 <d> 且无 says: 才算静默幕"""
    p = act.get("prompt") or ""
    if not p.strip():
        return False, p
    if "<d>" in p:
        return False, p
    if re.search(r"\(S\d+\)\s*says\s*:", p):
        return False, p
    return True, p


def fix_prompt(p):
    """返回 (新文案, 是否改动)"""
    n = SUB_A.sub(REP_A, p)
    n = SUB_B.sub(REP_B, n)
    return n, (n != p)


def has_human_voice(p):
    """改完之后还有人声授权吗（用于报告）"""
    for seg in re.split(r"[;；。\n]", p):
        if "人声" not in seg:
            continue
        if re.search(r"(无人声|禁用人声|禁止人声|不得出现人声|不得有人声|没有人声|杜绝人声)", seg):
            continue
        return seg.strip()[:40]
    return ""


def scan_json(path, dry=True):
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
        data = json.loads(raw)
    except Exception as e:
        return {"ok": False, "err": "读不了：%s" % e}
    acts = data.get("acts") or []
    hits = []
    for a in acts:
        silent, p = is_silent_act(a)
        if not silent:
            continue
        n, changed = fix_prompt(p)
        if changed:
            hits.append((int(a.get("no") or 0), p, n))
    if not hits or dry:
        return {"ok": True, "acts": len(acts), "hits": len(hits), "written": False,
                "nos": [h[0] for h in hits]}
    # 落盘
    bak = path + ".bak-silent-%s" % time.strftime("%Y%m%d_%H%M%S")
    shutil.copy2(path, bak)
    for no, _old, new in hits:
        for a in acts:
            if int(a.get("no") or 0) == no:
                a["prompt"] = new
    crlf = "\r\n" in raw
    blob = json.dumps(data, ensure_ascii=False, indent=1)
    if crlf:
        blob = blob.replace("\n", "\r\n")
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(blob)
    return {"ok": True, "acts": len(acts), "hits": len(hits), "written": True,
            "nos": [h[0] for h in hits], "bak": bak}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ep", help="只处理这一集（目录名，如 示例剧集第九集）")
    ap.add_argument("--exclude", default="", help="跳过这些集，逗号分隔（正在渲染的集不要动）")
    ap.add_argument("--zip", help="改 zip 包，输出 <原名>_silent.zip")
    ap.add_argument("--dry", action="store_true", help="只报不改")
    a = ap.parse_args()

    if a.zip:
        src = a.zip
        if not os.path.isfile(src):
            print("找不到 zip：%s" % src)
            return 2
        z = zipfile.ZipFile(src)
        names = [n for n in z.namelist() if n.lower().endswith(".json") and "分镜" in n]
        if not names:
            print("zip 里没有分镜 JSON")
            return 2
        name = names[0]
        data = json.loads(z.read(name).decode("utf-8"))
        acts = data.get("acts") or []
        hits = [int(x.get("no") or 0) for x in acts if is_silent_act(x)[0] and fix_prompt(x["prompt"])[1]]
        print("zip: %s | 幕 %d | 待改 %d %s" % (os.path.basename(src), len(acts), len(hits), hits))
        if a.dry or not hits:
            return 0
        for x in acts:
            if int(x.get("no") or 0) in hits:
                x["prompt"] = fix_prompt(x["prompt"])[0]
        out = os.path.splitext(src)[0] + "_silent.zip"
        zo = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED)
        for n in z.namelist():
            if n == name:
                zo.writestr(n, json.dumps(data, ensure_ascii=False, indent=1))
            else:
                zo.writestr(n, z.read(n))
        zo.close()
        print("已写出：%s" % out)
        return 0

    pattern = os.path.join(ROOT, (a.ep or "*"), "分镜*.json")
    _ex = set(x.strip() for x in (a.exclude or "").split(",") if x.strip())
    files = sorted(f for f in glob.glob(pattern) if "_已删除_剧集" not in f and "backups" not in f)
    if _ex:
        _keep = [f for f in files
                 if os.path.basename(os.path.dirname(f)) not in _ex]
        _hit = sorted(set(os.path.basename(os.path.dirname(f)) for f in files
                          if os.path.basename(os.path.dirname(f)) in _ex))
        if _hit:
            print("跳过（按 --exclude）：%s\n" % "、".join(_hit))
        files = _keep
    if not files:
        print("没找到分镜 JSON：%s" % pattern)
        return 2
    tot = 0
    for f in files:
        r = scan_json(f, dry=a.dry)
        if not r.get("ok"):
            print("✗ %s  %s" % (os.path.basename(f), r.get("err")))
            continue
        tag = os.path.dirname(f).replace(ROOT + os.sep, "")
        if not r["hits"]:
            print("· %-26s 幕 %3d  无需改" % (tag, r["acts"]))
            continue
        tot += r["hits"]
        print("%s %-26s 幕 %3d  改 %2d 幕  %s" %
              ("改" if r["written"] else "待改", tag, r["acts"], r["hits"], r["nos"]))
    print("\n%s %d 幕" % ("已修改" if not a.dry else "待修改", tot))
    if a.dry and tot:
        print("去掉 --dry 才会真的写盘（会先备份 .bak-silent-<时间戳>）")
    return 0


if __name__ == "__main__":
    sys.exit(main())

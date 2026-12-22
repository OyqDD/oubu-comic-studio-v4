#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分镜包体检 —— 出 zip 之后、点渲染之前先跑这个。

设计原则：**只读，不改包**。
目的不是「要求你必须怎么写」，而是「不管你写成什么样，先告诉你软件实际读到了什么」。
凡是软件读不懂、读歪了的地方，这里都会指出是第几幕、哪一项、原写法是什么、会有什么后果。

用法：
    python tools/preflight_pkg.py <分镜JSON | 剧集目录>
    python tools/preflight_pkg.py <路径> --act 25        # 只看某一幕
    python tools/preflight_pkg.py <路径> --json          # 机器可读（给前端用）
    python tools/preflight_pkg.py <路径> --quiet         # 只输出结论行

退出码：0 = 无 ERROR；1 = 有 ERROR
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

MAX_REFS = 9                 # H3 参考图上限
MAX_SEC = 15                 # 单幕时长上限
# 区间连字符：半角 - / EN DASH – / EM DASH — / ~ / 〜 / 至
# 实测坑：武戏 9 幕写的是 `0—1.33`（EM DASH 独立成行），文戏写 `[Shot 1]`，
# 只认半角 - 就会把 9 幕全判成「无镜头标记」。
DASH = r"[\-–—~〜至]"
CPS = 5.0                    # 中文语速 字/秒（H3 实测偏慢，取 5）
LEN_WARN, LEN_ERR = 4500, 6000   # 单幕提示词字符数阈值

ERR, WARN, INFO = "ERROR", "WARN", "INFO"


# ---------------------------------------------------------------- 时间码
def parse_tc(v):
    """时间码 → 秒；认不了返回 None（绝不静默当 0）。与 server.py 同一套规则。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    s = s.replace("：", ":").replace("，", ",").replace("。", ".")
    s = re.sub(r"(秒|sec|s)$", "", s, flags=re.I).strip()
    s = s.replace(",", ".")
    if ":" in s:
        parts = [x.strip() for x in s.split(":")]
        if len(parts) > 3 or any(x == "" for x in parts):
            return None
        nums, ok = [], True
        for i, p in enumerate(parts):
            last = (i == len(parts) - 1)
            if not re.fullmatch(r"\d+(?:\.\d+)?$" if last else r"\d+$", p):
                ok = False
                break
            nums.append(float(p) if last else int(p))
        if not ok:
            return None
        if len(nums) == 3:
            return nums[0] * 3600 + nums[1] * 60 + nums[2]
        if len(nums) == 2:
            return nums[0] * 60 + nums[1]
        return nums[0]
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return float(s)
    return None


def tc_style(v):
    """给用户看的写法分类，用于「软件是按哪种格式读的」统计。"""
    s = str(v or "").strip()
    if isinstance(v, (int, float)) or re.fullmatch(r"\d+(?:\.\d+)?", s):
        return "纯秒数"
    if re.fullmatch(r"\d+:\d{2}:\d{2}(?:\.\d+)?", s):
        return "HH:MM:SS.mmm"
    if re.fullmatch(r"\d+:\d{2}\.\d{3}", s):
        return "MM:SS.mmm"
    if re.fullmatch(r"\d+:\d{2}\.\d{1,2}", s):
        return "MM:SS.s"
    if re.fullmatch(r"\d+:\d{2}", s):
        return "MM:SS"
    return "非常见写法"


def fmt_tc(sec):
    if sec is None:
        return "—"
    return "%02d:%06.3f" % (int(sec // 60), sec % 60)


# ---------------------------------------------------------------- 引用
REF_KEY_RE = re.compile(r"(图片\s*\d+)")


def ref_key(r):
    """refs 里的一项 → 资产键（图片N）。兼容 '图片9：说明' / '图片9' / dict。"""
    if isinstance(r, dict):
        for k in ("key", "asset", "name"):
            if r.get(k):
                m = REF_KEY_RE.search(str(r[k]))
                return re.sub(r"\s+", "", m.group(1)) if m else None
        return None
    m = REF_KEY_RE.search(str(r))
    return re.sub(r"\s+", "", m.group(1)) if m else None


def slot_num(r):
    """refs 里的一项 → 它自己写的资产号；没有返回 None。"""
    k = ref_key(r)
    if not k:
        return None
    return int(re.sub(r"\D", "", k))


def asset_files(d):
    """顶层 assets → {图片N: 相对路径}。兼容 dict 与 list。"""
    out = {}
    am = d.get("assets")
    if isinstance(am, dict):
        for k, v in am.items():
            kk = re.sub(r"\s+", "", str(k))
            if isinstance(v, dict):
                v = v.get("file") or v.get("path") or ""
            out[kk] = str(v or "")
    elif isinstance(am, list):
        for it in am:
            if not isinstance(it, dict):
                continue
            k = it.get("key") or it.get("name") or ""
            f = it.get("file") or it.get("path") or it.get("filename") or ""
            if k:
                out[re.sub(r"\s+", "", str(k))] = str(f or "")
    return out


def asset_descs(d):
    """顶层 assets_meta → {图片N: 说明}。dict / list 两种结构都认。"""
    out = {}
    am = d.get("assets_meta")
    if isinstance(am, dict):
        for k, v in am.items():
            if isinstance(v, dict):
                out[re.sub(r"\s+", "", str(k))] = str(v.get("desc") or v.get("note") or "")
            elif isinstance(v, str):
                out[re.sub(r"\s+", "", str(k))] = v
    elif isinstance(am, list):
        for it in am:
            if isinstance(it, dict):
                k = it.get("key") or it.get("name")
                if k:
                    out[re.sub(r"\s+", "", str(k))] = str(it.get("desc") or it.get("note") or "")
    return out


# ---------------------------------------------------------------- 写法识别
def detect_style(p):
    """识别本幕提示词用的是哪种写法。返回 dict（用于报告首段）。"""
    p = p or ""
    st = {}

    # 图引用
    if re.search(r"<Picture\s*\d+>", p):
        st["引用"] = "<Picture N>"
    elif re.search(r"@图片\s*\d+", p):
        st["引用"] = "@图片N（RH Enhanced 写法）"
    elif re.search(r"@Picture\s*\d+", p):
        st["引用"] = "@Picture N"
    elif re.search(r"图片\s*\d+", p):
        st["引用"] = "纯「图片N」文字（无标记）"
    else:
        st["引用"] = "无图引用"

    # 主体
    if re.search(r"subject_definitions\s*[:：]", p):
        st["主体"] = "subject_definitions 标签式"
    elif re.search(r"<Subject\s*\d+>", p):
        st["主体"] = "<Subject N> 内联式"
    else:
        st["主体"] = "无主体定义"

    # 台词
    if "<d>" in p or re.search(r"<d\s", p):
        st["台词"] = "<d> 内嵌"
    elif re.search(r"【\s*台词\s*】", p):
        st["台词"] = "【台词】块（H3 不认）"
    elif re.search(r"无人说话|没有人说话|无台词|SILENT", p):
        st["台词"] = "声明无人说话"
    elif re.search(r"[“\"「][^”\"」]{4,}[”\"」]", p):
        st["台词"] = "散落引号对白（H3 不认）"
    else:
        st["台词"] = "无任何台词标记"

    # 镜头（写法无关：四种都认）
    if re.search(r"\[Shot\s*\d+\s*[\]|｜]", p):
        st["镜头"] = "[Shot N] 标记"
    elif re.search(r"【[^】]*?\d+(?:\.\d+)?\s*" + DASH + r"\s*\d+(?:\.\d+)?[^】]*】", p):
        st["镜头"] = "【起-止】时间片"
    elif re.search(r"^\s*\d+(?:\.\d+)?\s*" + DASH + r"\s*\d+(?:\.\d+)?\s*s?\s*[：:]", p, re.M):
        st["镜头"] = "「起-止：」行首"
    elif re.search(r"^\s*\d+(?:\.\d+)?\s*" + DASH + r"\s*\d+(?:\.\d+)?\s*$", p, re.M):
        st["镜头"] = "「起—止」独立时间行"
    else:
        st["镜头"] = "无镜头标记"
    return st


def count_shots(p):
    """镜头数：四种写法都数，任取其一。"""
    p = p or ""
    # [Shot 1] 与 [Shot 1 | 00:00.000-00:02.500] 都是官方写法，后者带时间戳
    n1 = len(re.findall(r"\[Shot\s*\d+\s*[\]|｜]", p))
    if n1:
        return n1, "[Shot N]"
    n2 = len(re.findall(r"【[^】]*?\d+(?:\.\d+)?\s*" + DASH + r"\s*\d+(?:\.\d+)?[^】]*】", p))
    if n2:
        return n2, "【时间片】"
    n3 = len(re.findall(r"^\s*\d+(?:\.\d+)?\s*" + DASH + r"\s*\d+(?:\.\d+)?\s*s?\s*[：:]",
                        p, re.M))
    if n3:
        return n3, "时间行+冒号"
    n4 = len(re.findall(r"^\s*\d+(?:\.\d+)?\s*" + DASH + r"\s*\d+(?:\.\d+)?\s*$", p, re.M))
    if n4:
        return n4, "独立时间行"
    return 0, "无"


DLG_RE = re.compile(r"<d>\s*(?:\[[^\]]{1,12}\])?\s*(.*?)</d>", re.S)


def dialogue_text(p):
    return "".join(m.group(1) for m in DLG_RE.finditer(p or ""))


def zh_len(s):
    return len(re.sub(r"\s", "", s or ""))


# ---------------------------------------------------------------- 主检查
def check(path, only_act=None):
    issues = []      # (level, act_no, tag, msg, hint)

    def add(level, no, tag, msg, hint=""):
        issues.append({"level": level, "act": no, "tag": tag, "msg": msg, "hint": hint})

    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        add(ERR, 0, "结构", "JSON 读不出来：%s" % e, "确认文件是合法 JSON（UTF-8，无尾逗号）")
        return {"ok": False, "issues": issues, "summary": {}}

    if not isinstance(d, dict):
        add(ERR, 0, "结构", "顶层不是对象（是 %s）" % type(d).__name__,
            "分镜 JSON 顶层必须是 {meta, assets, assets_meta, acts}")
        return {"ok": False, "issues": issues, "summary": {}}

    acts = d.get("acts")
    if not isinstance(acts, list) or not acts:
        add(ERR, 0, "结构", "顶层没有 acts 或为空", "软件靠 acts 出片，空列表会静默不出片")
        return {"ok": False, "issues": issues, "summary": {}}

    files = asset_files(d)
    root = os.path.dirname(os.path.abspath(path))
    # 资产目录候选（与 server._asset_dirs 一致）
    adirs = [os.path.join(root, x) for x in
             ("assets", os.path.join("build", "assets"),
              "assets_staging", os.path.join("build", "assets_staging"))]
    adir = next((x for x in adirs if os.path.isdir(x)), None)

    # ---- 资产声明与文件
    if not files:
        add(WARN, 0, "资产", "顶层 assets 缺失或为空",
            "没有资产表，refs 里的「图片N」无法定位到文件")
    else:
        missing = []
        for k, f in files.items():
            if not f:
                missing.append(k + "（未写文件名）")
                continue
            hit = False
            for base in ([adir] if adir else []) + [root]:
                if base and os.path.exists(os.path.join(base, f)):
                    hit = True
                    break
            if not hit:
                missing.append("%s→%s" % (k, f))
        if missing:
            add(ERR, 0, "资产", "声明了但找不到文件：%s" % "、".join(missing[:8]) +
                ("…" if len(missing) > 8 else ""),
                "缺图会让整幕参考图错位；把文件放进剧集根/assets/ 或修正 assets 里的文件名")

    styles = {}
    tstyles = {}
    seen_no = {}
    prev_end = None
    # 总长独立算：--act 只看一幕时，包总长/幕数也必须是全包的
    total = 0.0
    for _a in acts:
        if isinstance(_a, dict):
            _e = parse_tc(_a.get("end"))
            if _e is not None and _e > total:
                total = _e
    acts_info = []

    for idx, a in enumerate(acts):
        if not isinstance(a, dict):
            add(ERR, 0, "结构", "acts[%d] 不是对象" % idx)
            continue
        no = a.get("no")
        try:
            no = int(no)
        except Exception:
            add(ERR, 0, "结构", "acts[%d] 缺 no（幕号）" % idx, "幕号用于排序与成片文件名")
            no = 0
        if no in seen_no:
            add(ERR, no, "结构", "幕号 %d 重复" % no, "重复幕号会覆盖成片")
        seen_no[no] = 1
        if only_act and no != only_act:
            continue

        # ---- 时间码
        s_raw, e_raw = a.get("start"), a.get("end")
        s, e = parse_tc(s_raw), parse_tc(e_raw)
        if s is None:
            add(ERR, no, "时间码", "start 读不懂：%s" % repr(s_raw),
                "支持 00:07.000 / 00:07.5 / 00:07 / 7.5 / 00:00:07.000")
        if e is None:
            add(ERR, no, "时间码", "end 读不懂：%s" % repr(e_raw),
                "同上；读不懂会被当 0 秒")
        for r in (s_raw, e_raw):
            tstyles[tc_style(r)] = tstyles.get(tc_style(r), 0) + 1
        dur = None
        if s is not None and e is not None:
            dur = round(e - s, 3)
            if dur <= 0:
                add(ERR, no, "时间码", "时长 %.3fs ≤ 0（%s → %s）" % (dur, s_raw, e_raw),
                    "end 必须大于 start")
            elif dur > MAX_SEC:
                add(ERR, no, "时间码", "时长 %.2fs 超过 H3 上限 %ds" % (dur, MAX_SEC))
            elif dur < 1:
                add(WARN, no, "时间码", "时长只有 %.2fs，太短" % dur)
            if prev_end is not None and abs(s - prev_end) > 0.01:
                gap = s - prev_end
                add(WARN, no, "时间码",
                    "与上一幕不连续：上一幕结束 %s，本幕开始 %s（%s %.3fs）"
                    % (fmt_tc(prev_end), fmt_tc(s), "重叠" if gap < 0 else "空隙", abs(gap)),
                    "整包时间码被前移/后移过？成片顺序会错位")
            prev_end = e

        p = str(a.get("prompt") or "")
        if not p.strip():
            add(ERR, no, "提示词", "prompt 为空", "空提示词也会出片，但画面完全随机")
            continue
        if len(p) > LEN_ERR:
            add(ERR, no, "提示词", "长度 %d 字符 > %d，可能被截断" % (len(p), LEN_ERR))
        elif len(p) > LEN_WARN:
            add(WARN, no, "提示词", "长度 %d 字符偏长（>%d）" % (len(p), LEN_WARN),
                "历史 4121 字符实测可跑，再长有截断风险")

        st = detect_style(p)
        for k, v in st.items():
            styles.setdefault(k, {}).setdefault(v, 0)
            styles[k][v] += 1

        # ---- 参考图 / 编号
        refs = a.get("refs")
        if not isinstance(refs, list):
            add(ERR, no, "参考图", "refs 不是数组（是 %s）" % type(refs).__name__,
                "refs 必须是 ['图片1：说明', '图片2：说明'] 这样的数组")
            refs = []
        if len(refs) > MAX_REFS:
            add(ERR, no, "参考图", "refs %d 张，超过 H3 上限 %d" % (len(refs), MAX_REFS))

        rm = a.get("refs_meta")
        if rm is None:
            add(WARN, no, "参考图", "缺 refs_meta",
                "首帧锚定/抗漂移按 role 分配槽位，缺了会退化成全都当角色")
        elif not isinstance(rm, list):
            add(WARN, no, "参考图", "refs_meta 不是数组（是 %s）" % type(rm).__name__)
        elif len(rm) != len(refs):
            add(ERR, no, "参考图", "refs %d 条 vs refs_meta %d 条，数量不一致"
                % (len(refs), len(rm)), "role 会整体错位")

        slots = {}
        for i, r in enumerate(refs, 1):
            k = ref_key(r)
            if k is None:
                add(WARN, no, "参考图", "第 %d 条 refs 认不出「图片N」：%s" % (i, str(r)[:40]))
                continue
            slots[i] = k
            if files and k not in files:
                add(ERR, no, "参考图", "第 %d 槽引用 %s，但 assets 里没有这个键" % (i, k),
                    "要么补 assets 声明，要么改 refs 里的键名")
        slot_of = {}       # 资产号 → 槽位号
        for sl, k in slots.items():
            n = int(re.sub(r"\D", "", k))
            slot_of[n] = sl

        # <Picture N> 是槽位号还是资产号？
        pic = [int(x) for x in re.findall(r"<Picture\s*(\d+)>", p)]
        if pic:
            used = set(pic)
            over = {x for x in used if x > max(len(refs), 1)}
            if refs and used <= set(slot_of) and used != set(range(1, len(refs) + 1)) \
                    and not (used & set(range(1, len(refs) + 1)) - set(slot_of)):
                # 全落在资产号集合里，且都不是合法槽位号 → 判为资产号写法
                if any(a_ != s_ for a_, s_ in slot_of.items() if a_ in used):
                    add(WARN, no, "编号",
                        "prompt 里 <Picture N> 用的是**资产号**（%s），不是槽位号"
                        % ",".join(str(x) for x in sorted(used)),
                        "软件会自动重排成槽位号，但混合写法会静默指错图；"
                        "建议统一写槽位号 1..%d" % len(refs))
            if over:
                add(ERR, no, "编号",
                    "<Picture N> 越界：出现 %s，本幕只有 %d 张参考图"
                    % (",".join(str(x) for x in sorted(over)), len(refs)),
                    "越界编号会被当资产号兜底，容易指错图")

        # <Subject N> 对账：整幕收集，只要有一处绑定了 Picture 就算绑定
        # （同一 Subject 通常出现两次：定义行 + 声音声明行，后者天然没有 Picture）
        subj_pics = {}
        for b in re.split(r"(?=<Subject\s*\d+>)", p):
            m = re.match(r"<Subject\s*(\d+)>", b)
            if not m:
                continue
            sn = int(m.group(1))
            subj_pics.setdefault(sn, set())
            for x in re.findall(r"<Picture\s*(\d+)>", b):
                subj_pics[sn].add(int(x))
        for sn, ps in sorted(subj_pics.items()):
            if not ps:
                add(WARN, no, "编号",
                    "<Subject %d> 全程没有绑定任何 <Picture N>" % sn,
                    "该主体没有参考图，会按文字描述自由发挥（容易换人）；"
                    "场景/群像也要绑，例如「从<Picture N>参考」")
            for x in sorted(ps):
                if refs and x > len(refs):
                    add(WARN, no, "编号",
                        "<Subject %d> 指向 <Picture %d>，本幕只有 %d 张图" % (sn, x, len(refs)),
                        "编号越界会被当资产号兜底，容易指错图")

        # ---- 台词
        dtext = dialogue_text(p)
        has_d = bool(DLG_RE.search(p))
        dl = a.get("dialogue") or []
        silent_decl = any(w in p for w in ("无人说话", "没有人说话", "无台词", "SILENT"))
        if not has_d and not silent_decl:
            if dl:
                add(INFO, no, "台词",
                    "prompt 里没有 <d>，但 dialogue 字段有 %d 条" % len(dl),
                    "软件会自动拼成 <d>，正常")
            elif "【台词】" in p:
                add(ERR, no, "台词", "台词写在【台词】块里，H3 只认 <d>",
                    "改成 <d>[Chinese]原文</d>，否则台词不会被念")
            else:
                add(ERR, no, "台词", "没有 <d>，也没声明「本幕无人说话」",
                    "H3 会按正文语义自编台词（实测事故）；补一句「本幕无人说话，只有环境声」")
        if has_d:
            for m in DLG_RE.finditer(p):
                t = m.group(1)
                if re.search(r"[（(][^）)]{1,8}[）)]", t):
                    add(WARN, no, "台词", "<d> 里带括号标注：%s" % t[:24],
                        "括号里的字会被念出来，移到 <d> 外")
                if re.search(r"[：:]", t):
                    add(WARN, no, "台词", "<d> 里带冒号（像「角色：台词」）：%s" % t[:24],
                        "角色名写在 <d> 外，<d> 内只放台词原文")
                zh = len(re.findall(r"[\u4e00-\u9fff]", t))
                en = len(re.findall(r"[A-Za-z]", t))
                if zh and en >= 3 and zh >= 3:
                    add(WARN, no, "台词", "<d> 内中英混排：%s" % t[:24],
                        "必读乱；一句只用一种语言")
            if dur:
                need = zh_len(dtext) / CPS
                usable = dur * 0.85
                if need > usable:
                    add(WARN, no, "台词",
                        "台词 %d 字，需约 %.1fs，本幕 %.2fs 里可用于说话的只有约 %.1fs"
                        % (zh_len(dtext), need, dur, usable),
                        "语速会被拉快，或者后半句被截断；要么删字，要么把这一幕拆成两幕")

        # ---- 镜头密度
        nshot, how = count_shots(p)
        if dur:
            lo, hi = {5: (4, 6), 8: (4, 7), 10: (5, 7), 15: (6, 8)}.get(
                int(round(dur)), (max(3, int(dur * 0.55)), int(dur * 0.95) + 2))
            if nshot == 0:
                add(WARN, no, "镜头", "没有识别到镜头标记（%s）" % how,
                    "没有时间片，模型自己切镜，节奏不可控")
            elif nshot > hi:
                add(WARN, no, "镜头", "%d 个镜头 / %.1fs，平均 %.2fs 一镜，切太碎"
                    % (nshot, dur, dur / nshot), "5s 建议 4~5 镜，0.5s 的片段只有 12 帧，会糊")
            elif nshot < lo:
                add(INFO, no, "镜头", "%d 个镜头 / %.1fs，镜头偏少" % (nshot, dur),
                    "节奏可能偏慢，非错误")

        acts_info.append({
            "no": no, "dur": dur, "shots": nshot, "shot_style": how,
            "refs": len(refs), "slots": slots, "chars": len(p),
            "dlg_chars": zh_len(dtext), "style": st,
        })

    # ---- 跨幕：同一角色名绑了不同**资产键** → 换人/漂移
    # ⚠️ 不能用 <Picture N> 的槽位号比：同一角色在不同幕的槽位必然不同，
    # 按槽位号比会 100% 误报（第一版就栽在这）。必须换成 refs 里的资产键（图片N）。
    # 另外只比英文名：中文名容易把「是群像」「是熔炉殿场景」误抓成角色。
    name_bind = {}
    if not only_act:
        for a in acts:
            if not isinstance(a, dict):
                continue
            p = str(a.get("prompt") or "")
            sk = {}
            for i, r in enumerate(a.get("refs") or [], 1):
                k = ref_key(r)
                if k:
                    sk[i] = k
            if not sk:
                continue
            for b in re.split(r"(?=<Subject\s*\d+>)", p):
                m = re.match(r"<Subject\s*(\d+)>\s*(?:是\s*)?([A-Za-z][A-Za-z .'\-]{1,24})", b)
                if not m:
                    continue
                nm = m.group(2).strip().rstrip("是").strip()
                pn = re.search(r"<Picture\s*(\d+)>", b)
                if not nm or not pn:
                    continue
                k = sk.get(int(pn.group(1)))
                if k:
                    name_bind.setdefault(nm, {}).setdefault(k, []).append(a.get("no"))
        desc = asset_descs(d)
        for nm, m in name_bind.items():
            if len(m) > 1:
                det = "，".join("%s「%s」（幕 %s）"
                                % (k, (desc.get(k) or "无说明")[:20],
                                   "/".join(str(x) for x in v[:5]))
                                for k, v in sorted(m.items()))
                # 「凌风·械臂成型战态」与「凌风常态」是同一角色的不同形态，属刻意设计
                heads = {(re.sub(r"[·・].*$", "", desc.get(k) or "").strip() or "?")[:2] for k in m}
                if len(heads) == 1 and "?" not in heads:
                    add(INFO, 0, "跨幕", "角色「%s」在不同幕用了不同形态卡：%s" % (nm, det),
                        "同角色的常态/战态分卡是允许的；但 H3 仍可能认成两个人，"
                        "相邻两幕要连戏时建议统一成一张")
                else:
                    add(WARN, 0, "跨幕", "角色「%s」在不同幕绑了不同资产：%s" % (nm, det),
                        "跨幕同一角色必须用同一张「图片N」角色卡，否则会换人/漂移")

    # ---- 结论
    n_err = sum(1 for x in issues if x["level"] == ERR)
    n_warn = sum(1 for x in issues if x["level"] == WARN)
    return {
        "ok": n_err == 0,
        "path": path,
        "issues": issues,
        "summary": {
            "acts": len([x for x in acts if isinstance(x, dict)]),
            "total_sec": round(total, 3),
            "total_tc": fmt_tc(total),
            "assets": len(files),
            "asset_dir": adir or "",
            "errors": n_err,
            "warns": n_warn,
            "styles": styles,
            "tc_styles": tstyles,
            "acts_info": acts_info,
            "meta_title": (d.get("meta") or {}).get("title", "") if isinstance(d.get("meta"), dict) else "",
        },
    }


# ---------------------------------------------------------------- 输出
def resolve(path):
    if os.path.isdir(path):
        cands = [os.path.join(path, f) for f in os.listdir(path)
                 if f.lower().endswith(".json") and "分镜" in f]
        if not cands:
            cands = [os.path.join(path, f) for f in os.listdir(path)
                     if f.lower().endswith(".json")]
        if not cands:
            raise SystemExit("目录里没有分镜 JSON：%s" % path)
        cands.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        return cands[0]
    return path


def render_text(r, only_act=None):
    s = r.get("summary") or {}
    out = []
    if s:
        out.append("=== 包体检 · %s ===" % os.path.basename(r.get("path") or ""))
        out.append("  幕数 %d · 总长 %s · 资产 %d 张 · 资产目录 %s"
                   % (s.get("acts", 0), s.get("total_tc", "—"), s.get("assets", 0),
                      s.get("asset_dir") or "（未找到）"))
        out.append("")
        out.append("【写法识别】软件实际读到的格式")
        for k in ("引用", "主体", "台词", "镜头"):
            v = (s.get("styles") or {}).get(k) or {}
            if not v:
                continue
            seg = "、".join("%s ×%d" % (kk, vv) for kk, vv in sorted(v.items(), key=lambda x: -x[1]))
            alert = ""
            if k == "台词" and any("不认" in kk for kk in v):
                alert = "   ← 有 H3 认不了的写法"
            if k == "引用" and any("无标记" in kk or "RH" in kk for kk in v):
                alert = "   ← 软件会转成 <Picture N>"
            out.append("  %-4s %s%s" % (k, seg, alert))
        if s.get("tc_styles"):
            seg = "、".join("%s ×%d" % (kk, vv) for kk, vv in sorted(s["tc_styles"].items()))
            out.append("  %-4s %s" % ("时间码", seg))
        out.append("")

    lv = {ERR: [], WARN: [], INFO: []}
    for it in r.get("issues") or []:
        lv.setdefault(it["level"], []).append(it)

    for level, title in ((ERR, "【ERROR】必须改，否则出片会错"),
                         (WARN, "【WARN】能跑，但会难看/出错风险"),
                         (INFO, "【INFO】提示")):
        rows = lv.get(level) or []
        if not rows:
            if level == ERR:
                out.append("【ERROR】0 项")
            continue
        out.append("%s — %d 项" % (title, len(rows)))
        rows.sort(key=lambda x: (x["act"], x["tag"]))
        for it in rows:
            head = ("ACT-%02d " % it["act"]) if it["act"] else ""
            out.append("  %s[%s] %s" % (head, it["tag"], it["msg"]))
            if it.get("hint"):
                out.append("          → %s" % it["hint"])
        out.append("")

    # 槽位映射（有 --act 时打印）
    if only_act:
        ai = next((x for x in (s.get("acts_info") or []) if x["no"] == only_act), None)
        if ai and ai.get("slots"):
            out.append("【槽位映射】ACT-%02d（软件把第 N 张参考图放在第 N 槽）" % only_act)
            for sl, k in sorted(ai["slots"].items()):
                out.append("  槽%d ← %s" % (sl, k))
            out.append("  prompt 里写 <Picture N> 时，N 必须是上面的**槽位号**")
            out.append("")

    n_e, n_w = s.get("errors", 0), s.get("warns", 0)
    out.append("=== 结论：%s（ERROR %d / WARN %d）===" % ("通过" if n_e == 0 else "有必修项", n_e, n_w))
    return "\n".join(out)


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("path", help="分镜 JSON 或剧集目录")
    ap.add_argument("--act", type=int, default=None, help="只检查某一幕")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--quiet", action="store_true", help="只输出结论")
    a = ap.parse_args()

    p = resolve(a.path)
    r = check(p, a.act)
    if a.json:
        print(json.dumps(r, ensure_ascii=False, indent=1))
    elif a.quiet:
        s = r.get("summary") or {}
        print("%s  ERROR %d / WARN %d" % (
            "OK  " if r.get("ok") else "FAIL", s.get("errors", 0), s.get("warns", 0)))
    else:
        print(render_text(r, a.act))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())

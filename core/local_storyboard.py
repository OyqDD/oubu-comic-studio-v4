# -*- coding: utf-8 -*-
"""本机 LLM（Strata）试生成分镜包：小说片段 → 分镜圣经 JSON（占位资产）→ 自动跑校验。

定位：给「本地能否替代豆包/WorkBuddy 写分镜包」做小样试跑用。产出是草稿：
- 只写 1 份 分镜圣经_第N集.json（契约结构）+ assets/占位图（256×256 灰底 PNG）
- 不生成任何真正的参考图；占位图只为让校验器不报「缺图」
- 生成后自动跑 tools/check_package.py 与 oubu-storyboard/scripts/check_storyboard.py 并回传报告

入口：
  命令行： python tools/local_storyboard_gen.py --novel <原文.txt/md> --ep 99 --acts 4 --style 真人写实 --out <目录>
  工作台： POST /api/agent/storyboard_gen {novel, ep, acts, style, out_dir?}
"""
import json
import os
import re
import struct
import subprocess
import sys
import time
import zlib

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REBUILD = HERE  # core/ 的上一级就是 rebuild-v4

SYSTEM = """你是欧布布漫剧的资深分镜编剧。把用户给的小说片段，一次性改写成可直接导入工作台渲染的「分镜圣经」JSON（v2 契约）。

【铁律】
1. 只输出一个合法 JSON 对象，不要 Markdown 代码块、不要解释、不要注释。
2. 每一幕正好 5 秒、正好 3 个镜头（3 个时间片：0.0-1.5s / 1.5-3.2s / 3.2-5.0s）。一镜只写一个主导动作和一个可见物理后果；相邻两镜必须不同景别、不同角度；有台词的镜不短于 1.5 秒；说话镜后一镜不给另一人正脸。
3. 每幕 prompt 用中文「六段全中文版式」，行首标签逐字保留，顺序为：
   画面基调：<一句话画风/质感>
   景别：<景别 转 景别>
   构图：<一句话，先写地点再写人物站位>
   镜头焦段：<标准 35 毫米，光圈 2.8>
   镜头角度：<平拍/仰拍/俯拍/斜拍/过肩/主观 之一>
   主体定义：
   【主体-名字】（源自【图片K】：只取正面单人全身这一个视角的外形要点；一帧一人）。注意：「只取」二字必须逐字写出，缺了校验报 SUBJECT_VIEW_GUARD
   【场景-地点】（源自【图片M】：只取环境要点；机位以正文为准）。
   音色定义（音色1）：<说话人，音色形容，语速 1.0>。
   任务概述：参考生成。各参考图分别提供身份、道具形制与环境；无参考视频，无音频输入。
   详细描述：
   【0.0-1.5s 拍名】景别角度运镜：<动作与可见后果>
   【1.5-3.2s 拍名】……
   【3.2-5.0s 拍名】……
   声音：<环境声与物理声>。配乐：无。
4. 不写【禁止项】【强制声明】；不用否定句描述画面，正面写要什么。
5. 台词由你结合剧情编写：有过场白/对白就用原句或压缩，没有就按剧情和人物口吻自己写（不改意图和关系）。有台词就并入对应时间片：「角色，语气：「原句」<d>[Chinese]原句</d>」；单句 9.1 字/秒，5 秒幕每幕 8–16 字、单句 ≤16 字、最多 2 人开口；包袱句 ≤12 字，说完留反应镜。无台词写「本幕无人说话」即可。
6. 从第 2 幕起，详细描述第一个时间片前先写一句「承接上一幕：X 仍在<地点>，<延续状态>。」；同场景相邻幕人物不得无故瞬移、换装、道具消失。
7. 资产：只从小说里抽取必需的 角色/场景/道具，编号 图片1..N 连续不跳号。
   assets 的 key 为 图片N，值为「图片N_名字.png」；assets_meta 每项 {"name","type":"character|scene|prop","ref_usage":"h3_single|h3_scene_sheet|none","desc":"外形或环境要点，不含人名"}。
8. 每幕 refs 为「图片K：用途」字符串数组，只能引用 assets 里已有的 key，每幕最多 6 张；refs_meta 与 refs 等长，slot 从 1 连续，key 与同位置 refs 的图片K逐字一致，role 取 character|scene|prop，note 同用途。正文主体定义出现的图片必须在 refs 里。
9. 每幕字段（缺一不可）：
   no 整数幕号；title 「文戏 幕名」或「武戏 幕名」；genre "文戏"|"武戏"；beat 幕名短词；scene 场景名；group 整数=ceil(no/4)；start/end 时间码 MM:SS.mmm；dur 5.0；
   size 景别组合字符串；angle 角度；move dolly|follow|static；lens 焦段；comp 构图一句话；
   prompt 六段正文；refs；refs_meta；shots：3 项 {"no":1,"size":"FS|WS|MS|MCU|CU","angle":"…","move":"…","start":"00:00.000","end":"00:00.000"}；
   beats：3 项 ["0.0–1.5s 拍名","描述"]；dialogue：每项 {"who","speaker","tone","rate":1.0,"text","t0","t1","dur","chan":"画内","shot":镜号}，无台词输出 []。
10. meta：{"title":"… 第 N 集","episode":"EP<N>","acts":幕数,"granularity":"5s","segment_sec":"5.0","shots_per_act":3,"format":"06-六段全中文版式"}。

只输出 JSON 对象，第一字符必须是 {。"""


def _extract_json(txt):
    t = (txt or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        return None
    cand = t[i:j + 1]
    try:
        return json.loads(cand)
    except Exception:
        pass
    # 去掉尾逗号再试一次
    try:
        return json.loads(re.sub(r",\s*([}\]])", r"\1", cand))
    except Exception:
        return None


def _png_gray(path, w=256, h=256, v=236):
    """写一张纯灰 PNG（不依赖 PIL）——只作占位图。"""
    raw = b"".join(b"\x00" + bytes([v]) * w for _ in range(h))

    def _chunk(tag, data):
        c = tag + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xffffffff)

    png = b"\x89PNG\r\n\x1a\n"
    png += _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
    png += _chunk(b"IDAT", zlib.compress(raw, 9))
    png += _chunk(b"IEND", b"")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(png)


def _tc(sec):
    m = int(sec // 60)
    s = sec - m * 60
    return "%02d:%06.3f" % (m, s)


def _normalize(obj, ep, n_acts, style, tpl_root):
    """尽量把模型输出补齐成校验器要求的形状（不替它重写正文）。返回 (data, fixes)。"""
    fixes = []
    if not isinstance(obj, dict):
        raise RuntimeError("模型输出不是 JSON 对象")
    acts = obj.get("acts") or []
    if not isinstance(acts, list) or not acts:
        raise RuntimeError("JSON 里没有 acts 数组")
    assets = obj.get("assets") if isinstance(obj.get("assets"), dict) else {}
    ameta_raw = obj.get("assets_meta")
    ameta = {}
    if isinstance(ameta_raw, dict):
        ameta = ameta_raw
    elif isinstance(ameta_raw, list):
        # 模型偶尔把 assets_meta 写成数组（按 assets 顺序）——按编号顺序对回去
        keys = sorted(assets.keys(), key=lambda x: int(re.sub(r"\D", "", x) or 0))
        for _k, _md in zip(keys, ameta_raw):
            if isinstance(_md, dict):
                ameta[_k] = _md
        fixes.append("assets_meta 被模型写成数组，已按 assets 顺序对回字典")

    # 1) 幕号 / 时间轴 / 基础字段顺序保证
    out_acts = []
    for i, a in enumerate(acts[:n_acts]):
        if not isinstance(a, dict):
            continue
        a = dict(a)
        no = a.get("no")
        try:
            no = int(no)
        except Exception:
            no = i + 1
            fixes.append("第%d幕 no 缺失/非整数，已补 %d" % (i + 1, no))
        a["no"] = no
        a.setdefault("title", ("文戏 " if a.get("genre") != "武戏" else "武戏 ") + str(a.get("beat") or "未命名"))
        if not a.get("genre"):
            a["genre"] = "武戏" if str(a.get("title", "")).startswith("武戏") else "文戏"
            fixes.append("第%d幕 genre 缺失，按标题补 %s" % (no, a["genre"]))
        if not isinstance(a.get("group"), int):
            try:
                a["group"] = int(a.get("group"))
            except Exception:
                a["group"] = (no - 1) // 4 + 1
                fixes.append("第%d幕 group 非整数，已按 4 幕一组补 %d" % (no, a["group"]))
        a.setdefault("dur", 5.0)
        if not a.get("start") or not a.get("end"):
            a["start"] = _tc((i) * 5.0)
            a["end"] = _tc((i + 1) * 5.0)
            fixes.append("第%d幕 start/end 缺失，已按 5 秒顺排" % no)
        a.setdefault("beat", a.get("title", ""))
        a.setdefault("scene", "")
        a.setdefault("size", "")
        a.setdefault("angle", "")
        a.setdefault("move", "")
        a.setdefault("lens", "标准 35 毫米，光圈 2.8")
        a.setdefault("comp", "")
        if not a.get("prompt"):
            a["prompt"] = str(a.get("comp") or "")
            fixes.append("第%d幕 prompt 为空，用 comp 占位（必 ERROR）" % no)
        # refs / refs_meta 归一：只保留 assets 里有的 key
        refs = a.get("refs") if isinstance(a.get("refs"), list) else []
        rmeta = a.get("refs_meta") if isinstance(a.get("refs_meta"), list) else []
        new_refs, new_meta = [], []
        for idx, r in enumerate(refs):
            key = str(r).split("：")[0].split(":")[0].strip()
            note = str(r).split("：", 1)[-1] if "：" in str(r) else str(r)
            if key not in assets:
                fixes.append("第%d幕 refs 引用了不存在的 %s，已剔除" % (no, key))
                continue
            new_refs.append("%s：%s" % (key, note))
            md = rmeta[idx] if idx < len(rmeta) and isinstance(rmeta[idx], dict) else {}
            role = md.get("role") or (ameta.get(key) or {}).get("type") or "character"
            new_meta.append({"slot": len(new_refs), "key": key, "role": role,
                             "note": md.get("note") or note})
        a["refs"], a["refs_meta"] = new_refs, new_meta
        if not isinstance(a.get("shots"), list):
            a["shots"] = []
        if not isinstance(a.get("beats"), list):
            a["beats"] = []
        if not isinstance(a.get("dialogue"), list):
            a["dialogue"] = []
        out_acts.append(a)

    # 2) assets / assets_meta：保证编号与文件名一致、有对应占位文件
    if not assets:
        raise RuntimeError("JSON 里没有 assets 映射（参考图全空）")
    new_assets, new_ameta = {}, {}
    for k in sorted(assets.keys(), key=lambda x: int(re.sub(r"\D", "", x) or 0)):
        fn = str(assets[k])
        base = os.path.basename(fn)
        # 文件名必须以「图片N」开头；不一致就改到一致并记 fixes
        if not re.match(r"^图片\s*%s(?![0-9])" % re.sub(r"\D", "", k), base):
            ext = os.path.splitext(base)[1] or ".png"
            nm = "%s_%s%s" % (k, re.sub(r"[^\w\u4e00-\u9fa5-]", "", os.path.splitext(base)[0])[:16] or "占位", ext)
            fixes.append("assets[%s] 文件名 %s 与编号不一致，已改为 %s" % (k, base, nm))
            base = nm
        new_assets[k] = base
        md = ameta.get(k) if isinstance(ameta.get(k), dict) else {}
        new_ameta[k] = {
            "name": md.get("name") or k,
            "type": md.get("type") or "character",
            "ref_usage": md.get("ref_usage") or "h3_single",
            "desc": md.get("desc") or "",
        }
    meta = obj.get("meta") if isinstance(obj.get("meta"), dict) else {}
    meta = dict(meta)
    meta.setdefault("title", "本机试生成 第 %s 集" % ep)
    meta["episode"] = meta.get("episode") or ("EP%s" % ep)
    meta["acts"] = len(out_acts)
    meta.setdefault("granularity", "5s")
    meta.setdefault("segment_sec", "5.0")
    meta.setdefault("shots_per_act", 3)
    meta.setdefault("format", "06-六段全中文版式")
    data = {"meta": meta, "assets": new_assets, "assets_meta": new_ameta, "acts": out_acts}
    try:
        _fix_view_guards(data, fixes)
    except Exception as _e:
        fixes.append("视图限定词自动补全失败：%s" % _e)
    return data, fixes


def _fix_view_guards(data, fixes):
    """给模型草稿补「只取…」「机位以正文为准」等正向限定词（只动主体/场景定义行，不改正文剧情）。"""
    am = data.get("assets_meta") or {}
    direct_use = ("h3_multi_view", "h3_scene_sheet")
    cell_re = re.compile(r"(?:左|右|中|上|下)?\s*第?\s*[1-5一二三四五]\s*格|左[1-5一二三]格|右[上下]?格|上[左右]?格|下[一二三]?格|格位")
    n = 0
    for a in data.get("acts") or []:
        p = a.get("prompt") or ""
        out = []
        for ln in p.split("\n"):
            m = re.match(r"^(【(主体|场景|道具)-[^】]+】（源自【图片(\d+)】：)(.*)$", ln)
            if not m:
                out.append(ln); continue
            head, kind, num, body = m.group(1), m.group(2), m.group(3), m.group(4)
            key = "图片%s" % num
            use = str((am.get(key) or {}).get("ref_usage") or "")
            direct = use in direct_use
            orig = body
            if kind == "场景":
                if "只取" not in body:
                    body = ("只取" + ("第1格（正面主图）的" if direct else "正面主视角的")) + body
                if direct and not cell_re.search(body):
                    body = "只取第1格（正面主图）的" + body.replace("只取", "", 1) if body.count("只取") > 1 else body
                if "机位以正文为准" not in body:
                    body = body.rstrip("。；; ）)") + "；机位以正文为准"
            elif kind == "道具":
                if "只取" not in body:
                    body = "只取完整形制的" + body
            else:
                if "只取" not in body:
                    body = ("只取" + ("第1格（正面单人）这一个视角的" if direct else "正面单人全身这一个视角的")) + body
                if direct and not cell_re.search(body):
                    body = body.replace("只取", "只取第1格（正面单人）这一个视角的", 1) if "这一个视角" not in body else body.replace("只取", "只取第1格", 1)
                if direct and "一帧一人" not in body:
                    body = body.rstrip("。；; ）)") + "；一帧一人"
                elif kind == "主体" and "这一个视角" not in body:
                    # 单视角卡也建议带「这一个视角」，不强制但补上更稳
                    body = body.replace("只取正面单人全身这一个视角的", "只取正面单人全身这一个视角的", 1)
            if not body.rstrip().endswith("）"):
                body = body.rstrip() + "）"
            if body != orig:
                n += 1
            out.append(head + body)
        a["prompt"] = "\n".join(out)
    if n:
        fixes.append("已给 %d 处主体/场景定义行补「只取…/机位以正文为准」正向限定" % n)
    return data


def _run_check(cmd, timeout=90):
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        out = (r.stdout or b"").decode("utf-8", "replace")
        err = (r.stderr or b"").decode("utf-8", "replace")
        return r.returncode, out, err
    except Exception as e:
        return -1, "", str(e)


def generate(novel_text, ep="99", n_acts=4, style="真人写实", out_dir=None,
             max_tokens=16000, temperature=0.45, keep_prompt_file=True, reasoning_budget=1200):
    """调用本机 Strata 生成分镜包草稿并跑校验。返回 dict 报告。"""
    import requests as _rq
    from core import local_storyboard as _self  # noqa
    novel_text = (novel_text or "").strip()
    if not novel_text:
        raise RuntimeError("小说原文为空")
    n_acts = max(1, min(int(n_acts or 4), 12))
    if not out_dir:
        out_dir = os.path.join(HERE, "..", "..", "_av", "local_gen", "ep%s_trial" % ep)
    out_dir = os.path.abspath(out_dir)
    os.makedirs(os.path.join(out_dir, "assets"), exist_ok=True)

    # 发现并调用 Strata（与服务端 _strata_discover 同一套规则）
    base = key = model = ""
    try:
        cf = os.path.join(HERE, "config", "strata_llm.json")
        if os.path.isfile(cf):
            c = json.load(open(cf, encoding="utf-8")) or {}
            base, key, model = c.get("base_url") or "", c.get("api_key") or "", c.get("model") or ""
    except Exception:
        pass
    if not base:
        import glob as _g
        inst_dir = os.path.expanduser(os.path.join("~", ".strata", "data", "native-instances"))
        for fp in sorted(_g.glob(os.path.join(inst_dir, "*.json")), key=os.path.getmtime, reverse=True):
            try:
                c = json.load(open(fp, encoding="utf-8"))
                port, ck = c.get("port"), c.get("api_key")
                if not port or not ck:
                    continue
                cb = "http://127.0.0.1:%d/v1" % int(port)
                r = _rq.get(cb.rstrip("/") + "/models", headers={"Authorization": "Bearer " + ck}, timeout=1.5)
                if r.status_code == 200:
                    base, key, model = cb, ck, c.get("model_name") or ""
                    break
            except Exception:
                continue
    if not base:
        raise RuntimeError("连不上本机 Strata（先打开 Strata 并加载模型）")

    user = ("【参数】集号 EP%s；总时长 %d 秒 → 共 %d 幕，每幕 5 秒；画风：%s；本集资产必须在正文里点名，不要出现未登记的图片号。\n\n【小说片段】\n%s\n\n请只输出 JSON 对象。"
            % (ep, n_acts * 5, n_acts, style, novel_text[:12000]))
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": user}]
    t0 = time.time()
    body = {"model": model or "qwen4-35b-a3b-ud-iq4_xs", "messages": messages,
            "temperature": temperature, "max_tokens": int(max_tokens)}
    if reasoning_budget is not None:
        # Strata/llama.cpp：单独限制思考 token（否则会吃满 max_tokens 把正文截断）
        body["reasoning_budget_tokens"] = int(reasoning_budget)
    r = _rq.post(base.rstrip("/") + "/chat/completions",
                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                 json=body, timeout=1200)
    dt = round(time.time() - t0, 1)
    if r.status_code != 200:
        raise RuntimeError("Strata 返回 %s：%s" % (r.status_code, (r.text or "")[:200]))
    j = r.json()
    msg = (((j.get("choices") or [{}])[0].get("message") or {}))
    raw = msg.get("content") or ""
    usage = j.get("usage") or {}
    finish_reason = ((j.get("choices") or [{}])[0].get("finish_reason") or "")
    if keep_prompt_file:
        with open(os.path.join(out_dir, "_gen_prompt.txt"), "w", encoding="utf-8") as f:
            f.write("=== SYSTEM ===\n" + SYSTEM + "\n\n=== USER ===\n" + user)
        with open(os.path.join(out_dir, "_gen_raw.txt"), "w", encoding="utf-8") as f:
            f.write(raw)

    report = {"ok": False, "ep": "EP%s" % ep, "acts": n_acts, "style": style,
              "model": body["model"], "seconds": dt, "usage": usage, "finish_reason": finish_reason,
              "out_dir": out_dir, "fixes": [], "json_valid": False}
    obj = _extract_json(raw)
    if not isinstance(obj, dict):
        report["error"] = "模型输出不是可解析 JSON（原始输出已存 _gen_raw.txt）"
        with open(os.path.join(out_dir, "_gen_report.json"), "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        return report
    report["json_valid"] = True
    try:
        data, fixes = _normalize(obj, ep, n_acts, style, out_dir)
    except Exception as e:
        report["error"] = "JSON 结构不足：%s" % e
        with open(os.path.join(out_dir, "_gen_report.json"), "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        return report
    report["fixes"] = fixes

    # 占位资产图（不留真图）
    for k, fn in data["assets"].items():
        _png_gray(os.path.join(out_dir, "assets", fn))
    jpath = os.path.join(out_dir, "分镜圣经_第%se集.json" % ep if str(ep).isdigit() else "分镜圣经_%s.json" % ep)
    if str(ep).isdigit():
        jpath = os.path.join(out_dir, "分镜圣经_第%d集.json" % int(ep))
    with open(jpath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    report["json_path"] = jpath

    # 校验 1：工作台 check_package.py
    rc1, out1, err1 = _run_check([sys.executable, os.path.join(HERE, "tools", "check_package.py"), out_dir])
    m = re.search(r"ERROR\s+(\d+)\s*/\s*WARN\s+(\d+)", out1 or "")
    report["check_package"] = {
        "rc": rc1, "error": int(m.group(1)) if m else None, "warn": int(m.group(2)) if m else None,
        "errors": [x.strip() for x in (out1 or "").splitlines() if "[ERROR]" in x][:40],
        "warns": [x.strip() for x in (out1 or "").splitlines() if "[WARN ]" in x][:40],
        "tail": (out1 or "")[-800:],
    }
    # 校验 2：oubu-storyboard/scripts/check_storyboard.py（R9/R10）
    sb = os.path.expanduser(os.path.join("~", ".workbuddy", "skills", "oubu-storyboard", "scripts", "check_storyboard.py"))
    if os.path.isfile(sb):
        rc2, out2, err2 = _run_check([sys.executable, sb, jpath], timeout=120)
        report["check_storyboard"] = {"rc": rc2, "out_tail": (out2 or err2 or "")[-1500:]}
    report["ok"] = bool(report["check_package"]["error"] == 0)
    with open(os.path.join(out_dir, "_gen_report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    return report


def main(argv=None):
    import argparse
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="本机 Strata 试生成分镜包（草稿）")
    ap.add_argument("--novel", required=True, help="小说片段文件路径（txt/md）")
    ap.add_argument("--ep", default="99")
    ap.add_argument("--acts", type=int, default=4)
    ap.add_argument("--reasoning-budget", type=int, default=1200)
    ap.add_argument("--style", default="真人写实")
    ap.add_argument("--out", default="")
    ap.add_argument("--max-tokens", type=int, default=16000)
    a = ap.parse_args(argv)
    txt = open(a.novel, encoding="utf-8").read()
    rep = generate(txt, a.ep, a.acts, a.style, a.out or None, max_tokens=a.max_tokens)
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    return 0 if rep.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())


# ---------------------------------------------------------------------------
# 本机 Strata 直连（供 novel_pipeline CLI / 其它脚本复用）
# ---------------------------------------------------------------------------
def find_strata():
    """返回 (base_v1, api_key, model_name)；找不到返回 ("","","")。"""
    import requests as _rq
    base = key = model = ""
    try:
        cf = os.path.join(HERE, "config", "strata_llm.json")
        if os.path.isfile(cf):
            c = json.load(open(cf, encoding="utf-8")) or {}
            base, key, model = c.get("base_url") or "", c.get("api_key") or "", c.get("model") or ""
    except Exception:
        pass
    if not base:
        import glob as _g
        inst_dir = os.path.expanduser(os.path.join("~", ".strata", "data", "native-instances"))
        for fp in sorted(_g.glob(os.path.join(inst_dir, "*.json")), key=os.path.getmtime, reverse=True):
            try:
                c = json.load(open(fp, encoding="utf-8"))
                port, ck = c.get("port"), c.get("api_key")
                if not port or not ck:
                    continue
                cb = "http://127.0.0.1:%d/v1" % int(port)
                r = _rq.get(cb.rstrip("/") + "/models", headers={"Authorization": "Bearer " + ck}, timeout=1.5)
                if r.status_code == 200:
                    base, key, model = cb, ck, c.get("model_name") or ""
                    break
            except Exception:
                continue
    return base.rstrip("/"), key, model


def strata_chat(messages, temperature=0.4, max_tokens=16000, reasoning_budget=1200, timeout=1800):
    """直连 Strata 的 chat_fn，返回 {content, usage, finish_reason}。"""
    import requests as _rq
    base, key, model = find_strata()
    if not base:
        raise RuntimeError("连不上本机 Strata（先打开 Strata 并加载模型）")
    body = {"model": model or "qwen4-35b-a3b-ud-iq4_xs", "messages": messages,
            "temperature": float(temperature), "max_tokens": int(max_tokens)}
    if reasoning_budget is not None:
        body["reasoning_budget_tokens"] = int(reasoning_budget)
    r = _rq.post(base + "/chat/completions",
                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                 json=body, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError("Strata 返回 %s：%s" % (r.status_code, (r.text or "")[:200]))
    j = r.json()
    ch = (j.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    return {"content": msg.get("content") or "", "usage": j.get("usage") or {},
            "finish_reason": ch.get("finish_reason") or ""}

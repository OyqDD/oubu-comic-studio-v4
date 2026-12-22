# -*- coding: utf-8 -*-
"""「小说 → 分镜包」生成管线（S1 拆幕大纲 → S2 资产清单 → S3 分组写词 → S4 组装+占位图 → S5 校验修复）。

设计：
- 多步、分组（4 幕/组）调模型，代码负责所有确定性字段（时间轴/幕号/group/refs_meta 对齐/文件名/编号）。
- 复用 local_storyboard._normalize 的 per-act 归一与 _fix_view_guards 正向限定补全。
- 两把尺：tools/check_package.py + oubu-storyboard/scripts/check_storyboard.py（后者带 --json 结构化错误）。
- 任务模式：后台线程 + 进度/日志/可取消；状态与中间产物写盘，支持同目录续跑。
- 出图不是 LLM 的活：管线只产出 分镜圣经 JSON + 出图清单.md + 占位 PNG（meta.placeholder_assets 标明）。

入口：
  - 工作台 API: POST /api/novel/gen, GET /api/novel/gen/status, POST /api/novel/gen/cancel
  - 命令行: python tools/novel_pipeline_cli.py --novel <原文> --ep 99 --acts 4 --style 真人写实
"""
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

from core import local_storyboard as LS  # noqa: E402

GROUP_SIZE = 4
MAX_ASSETS = 24

# ----------------------------------------------------------------------------
# 提示词
# ----------------------------------------------------------------------------
S1_SYSTEM = """你是漫剧分镜策划。把用户给的小说片段拆成 N 幕（每幕 5 秒），每幕只对应一个节拍、一个结果性事件。

输出 JSON 对象（不要 Markdown、不要解释）：
{"acts":[{"no":1,"beat":"4-6字拍名","scene":"场景名","summary":"这一幕发生什么（40-60字，按时间顺序写清谁做什么、结果如何）","speakers":["有台词的人，没有就 []"],"genre":"文戏"}]}

规则：
1. 正好输出 N 幕，no 从 1 连续到 N，一个都不能少、不能多。这是硬性要求：N 是多少就必须输出多少个 acts 元素。
2. 若原文已按 ACT-01、ACT-02… 标好幕号，则原文每标一幕就对应输出一幕，逐条照搬，禁止合并、禁止省略后面的幕。
3. 严格依据原文剧情，可压缩单幕篇幅；不添加原文没有的事件和人物（台词可自行编写来落到节拍上），也不能删掉末尾的幕。
4. genre 取 "文戏" 或 "武戏"：有实质攻防/打斗/法术对撞才写武戏，其余写文戏。
5. scene 用原文里的地点名（续集给了上一集名单时，用名单里的场景名写法）；speakers 写该幕开口说话的人（有台词就填，别漏）。
6. summary 里保留该幕的关键台词要点和喜剧点（谁打趣、谁吐槽、包袱是什么），不要只写干了什么。
7. 若提供了【上一集已有资产】名单：人物/场景/道具必须沿用名单里的名字写法。素材只写「他／主角／少年／众人」时，按名单对应到具体角色名，不能自己起「主角」「少年」这类新名；只有素材明确出现的新角色、新场景、新形态才用新名。
只输出 JSON。"""

S2_SYSTEM = """你是漫剧美术资产管理员。根据小说片段和分幕大纲，列出本集需要用到的资产（角色/场景/道具）。

输出 JSON 对象（不要 Markdown、不要解释）：
{"assets":[{"name":"阿满","type":"character","ref_usage":"h3_single","desc":"外形要点（30-60字，只写可见的外形/服装/材质/环境，不写人名、不写剧情）"}]}

规则：
1. type 只能是 character / scene / prop。
2. ref_usage：character 写 h3_single；scene 写 h3_scene_sheet；prop 写 h3_single。
3. 只列原文里真的会出现、会被画面用到的资产，4-18 个即可；不要凑数，也不要漏掉主要角色和主要场景。
4. name 用原文最常见称呼（不带「角色」「场景」后缀）；desc 不写剧情和情绪。
5. 【重要】角色发生形态变化（如人形化蛟龙/化兽/变身/换形态）时，变化后的形态必须单列为一个独立 character 资产，name 用新形态称呼（如「蛆傲天蛟龙形态」），desc 写清新形态的外形（角、鳞、袍色、体量）。绝不能只列原形态一个卡——否则续集会沿用旧人形图，形态变化出不来。
6. 同一角色的不同形态是不同资产，各自独立编号，不要合并。
7. 若用户给了【上一集已有资产】名单：本集会用到的那一项，name 必须逐字照抄名单里的写法（别改写、别缩写）；形态变化按规则 5/6 单列新 name。
只输出 JSON。"""

S3_SYSTEM_BASE = """你是欧布布漫剧的资深分镜编剧。现在只写指定的一组幕（每幕 5 秒、3 个镜头时间片）。只输出 JSON 对象。

【硬规则】
1. 每幕正好 3 个时间片：0.0-1.5s / 1.5-3.2s / 3.2-5.0s。一镜一个主导动作＋一个可见物理后果；相邻两镜不同景别、不同角度；有台词的镜不短于 1.5 秒；说话镜后一镜不给另一人正脸。
2. prompt 用中文「六段全中文版式」，行首标签逐字保留：
画面基调：<一句话画风/质感>
景别：<景别 转 景别>
构图：<一句话，先写地点再写人物站位>
镜头焦段：标准 35 毫米，光圈 2.8
镜头角度：<平拍/仰拍/俯拍/斜拍/过肩/主观 之一>
主体定义：
【主体-名字】（源自【图片K】：只取正面单人全身这一个视角的<外形要点>；一帧一人）。
【场景-地点】（源自【图片M】：只取第1格（正面主图）的<环境要点>；机位以正文为准）。
【道具-名字】（源自【图片J】：只取完整形制的<形制要点>）。
音色定义（音色1）：<说话人，音色形容，语速 1.0>（无台词写「本幕无人说话」）。
任务概述：参考生成。各参考图分别提供身份、道具形制与环境；无参考视频，无音频输入。
详细描述：
承接上一幕：<第2幕起必写，X 仍在<地点>，<延续状态>；第1幕若给了上一集末幕摘要，必须写跨集承接句（沿用摘要里的姿态/位置/道具），只有独立新集才写「承接：本集开场」。>
【0.0-1.5s 拍名】景别角度运镜：<动作与可见后果>
【1.5-3.2s 拍名】景别角度运镜：……
【3.2-5.0s 拍名】景别角度运镜：……
声音：<环境声与物理声>。配乐：无。
3. 不写【禁止项】【强制声明】；不用否定句描述画面，正面写要什么。
4. 主体/场景/道具定义行里的【图片K】必须来自参考图表的 key，且必须出现在本幕 refs 里；没挂的图不要写进主体定义。正文只出现本幕点名的人物。
5. 台词按新口径写（单句 9.1 字/秒；旧「每幕 12 字上限、只能 1 人开口」已废止）：
   - 台词由你结合剧情编写：素材有对白就用原句或自然压缩；素材只有叙述/大纲、没有直接引语时，按该幕剧情和人物口吻自己写一句短台词，不必照抄（不改人物意图、关系和结果）。
   - 写进对应时间片并带 <d>[Chinese]…</d>；谁说话谁必须是画内点名人物。
   - 每幕有效台词 8–16 字（5 秒幕上限 16 字），单句 ≤16 字；文戏幕最多 2 人开口、每人一句（一问一答），武戏/动作幕只留 1 人 1 句；说话镜时长 ≥ 字数 ÷ 9.1 + 标点 × 0.06 + 0.15 秒，且不短于 1.5 秒。
   - 台词密度：文戏幕必须开口；连续不超过 2 幕无台词（纯动作/特效/氛围幕除外）；素材里的打趣、吐槽、反讽、逗包袱要写成台词，不许压成叙述；素材没写的，自己补轻量打趣。
   - 笑点＝拍反应：包袱句 ≤12 字；包袱说完后面紧跟不说话的反应镜（≥1 秒）或下一幕反应；不解释笑点。一集安排 1 个主笑点 + 2–3 个单拍；素材没明写笑点时，自己挑合适的 2–4 幕设计轻量笑点（打趣、吐槽、反差），别整集干巴巴。
6. 跨幕连续：同场景相邻幕不得无故瞬移、换装、换道具；上一组台账写的人/位置/衣着/手里道具必须延续，发生变化必须写出动作。
7. 本组输出字段（每幕一个对象，按 no 升序）：
{"no":1,"size":"全景 转 特写","angle":"平拍","move":"dolly|follow|static","lens":"标准 35 毫米，光圈 2.8","comp":"构图一句话",
 "prompt":"六段正文全文","refs":["图片1：阿满身份与站位","图片3：城隍庙正殿环境"],
 "shots":[{"no":1,"size":"FS","angle":"平拍","move":"dolly","start":"00:00.000","end":"00:01.500"},{"no":2,"size":"MS","angle":"斜拍","move":"follow","start":"00:01.500","end":"00:03.200"},{"no":3,"size":"MCU","angle":"平拍","move":"static","start":"00:03.200","end":"00:05.000"}],
 "beats":[["0.0–1.5s 拍名","描述"],["1.5–3.2s 拍名","描述"],["3.2–5.0s 拍名","描述"]],
 "dialogue":[{"who":"说话人","speaker":"说话人","tone":"语气","rate":1.0,"text":"原句","t0":1.5,"t1":3.0,"dur":1.5,"chan":"画内","shot":2}]}
8. 顶层再带 "ledger"：本组结束时每个在场角色的状态台账（只列名字/位置/衣着/伤势/道具/朝向）：
[{"name":"阿满","pos":"城隍庙正殿供桌前","wear":"湿透粗麻短褐","hurt":"无","prop":"半块炊饼","face":"朝供桌下白狐"}]
只输出一个 JSON 对象：{"acts":[...],"ledger":[...]}，第一字符是 {。"""

FIX_SYSTEM = """你是分镜校验修复助手。下面给你若干幕的 prompt 正文和它们未通过的校验错误。请只修这些错误，尽量小改，不改剧情、不改人物、不改参考图 key。
只输出 JSON：{"fixes":[{"no":3,"prompt":"修好后的完整六段正文"}]}
要求：
- 主体/场景/道具定义行必须写成（源自【图片N】：只取…）并带「一帧一人」或「机位以正文为准」，缺了就补上。
- 六段标签逐字保留；3 个时间片保留；有台词保留 <d>[Chinese]…</d> 并写明说话人。
- 不输出任何解释，不省略任何一幕要修的 prompt。只输出 JSON。"""


# ----------------------------------------------------------------------------
# 小工具
# ----------------------------------------------------------------------------
def _tc(sec):
    m = int(sec // 60)
    s = sec - m * 60
    return "%02d:%06.3f" % (m, s)


def _extract_json_obj(txt):
    t = (txt or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        return None
    c = t[i:j + 1]
    try:
        return json.loads(c)
    except Exception:
        try:
            return json.loads(re.sub(r",\s*([}\]])", r"\1", c))
        except Exception:
            return None


def _safe_name(s, n=12):
    s = re.sub(r'[\\/:*?"<>|\s]', "", str(s or ""))
    return (s or "资产")[:n]


def _png_size(fp):
    """只读 PNG 头拿宽高，用来区分上一集是真图还是 256×256 占位灰图。"""
    try:
        with open(fp, "rb") as f:
            h = f.read(24)
        if h[:8] == b"\x89PNG\r\n\x1a\n" and h[12:16] == b"IHDR":
            return struct.unpack(">II", h[16:24])
    except Exception:
        pass
    return (0, 0)


def _out_json_name(ep):
    return "分镜圣经_第%d集.json" % int(ep) if str(ep).isdigit() else "分镜圣经_%s.json" % ep


# ----------------------------------------------------------------------------
# 续集继承（跨集）：上一集资产表 + 状态台账 + 末幕摘要 + 已出图文件
# ----------------------------------------------------------------------------
def _load_prev_series(prev_dir):
    """读上一集目录的资产表/台账/末幕摘要/资产图。失败返回 None，不阻塞正常生成。"""
    if not prev_dir or not os.path.isdir(prev_dir):
        return None
    info = {"dir": os.path.abspath(prev_dir), "assets_meta": {}, "ledger": [],
            "tail": "", "ep": "", "asset_files": {}, "file_by_key": {},
            "has_ledger": False}
    try:
        w = json.load(open(os.path.join(prev_dir, "_gen_work.json"), encoding="utf-8")) or {}
        am = w.get("assets_meta") or {}
        if isinstance(am, dict):
            info["assets_meta"] = am
        led = w.get("ledger") or []
        if isinstance(led, list):
            info["ledger"] = led[:12]
            info["has_ledger"] = bool(led)
    except Exception:
        pass
    try:
        _js = [f for f in os.listdir(prev_dir) if f.startswith("分镜圣经_") and f.endswith(".json")]
        if _js:
            _js.sort(key=lambda f: os.path.getmtime(os.path.join(prev_dir, f)), reverse=True)
            d = json.load(open(os.path.join(prev_dir, _js[0]), encoding="utf-8")) or {}
            info["ep"] = str((d.get("meta") or {}).get("episode") or "")
            # 旧版成品包（D 盘分镜成品）没有 _gen_work.json，从分镜圣经本身读资产表与文件名映射
            if not info["assets_meta"] and isinstance(d.get("assets_meta"), dict):
                info["assets_meta"] = d["assets_meta"]
            if isinstance(d.get("assets"), dict):
                info["file_by_key"] = {str(k): str(v) for k, v in d["assets"].items()}
            acts = d.get("acts") or []
            if acts:
                last = acts[-1]
                info["tail"] = (" / ".join(str(x) for x in (last.get("beats") or [])[-2:])[:300]
                                + " || " + (last.get("prompt") or "")[-260:])
    except Exception:
        pass
    ad = os.path.join(prev_dir, "assets")
    if os.path.isdir(ad):
        try:
            for fn in os.listdir(ad):
                if fn.lower().endswith(".png"):
                    info["asset_files"][fn] = os.path.join(ad, fn)
        except Exception:
            pass
    return info if (info["assets_meta"] or info["ledger"] or info["tail"]) else None


def _match_prev_name(n, by_name, pm=None):
    """新集资产名 → 上一集资产名；兼容旧包带「角色母版/单人卡/场景板」后缀的命名。
    注意：形态变化（化蛟/兽化/变身等）是不同资产，绝不按前缀沿用旧形态图。"""
    n = str(n or "").strip()
    # 形态/状态后缀：新名带这些词就当新资产，禁止匹配上一集旧形态卡
    FORM_SUFFIX = ("蛟龙形态", "化蛟", "蛟态", "真龙形态", "龙形态", "兽化", "化兽", "变身",
                   "第二形态", "最终形态", "觉醒形态", "蜕变形态", "新形态", "人形", "本体")
    for sf in FORM_SUFFIX:
        if sf in n and n != sf:
            return None
    if n in by_name:
        return by_name[n]
    for suf in ("角色母版", "单人身份卡", "单人卡", "场景参考图", "场景板", "群像板", "母版", "道具"):
        if n.endswith(suf) and n[:-len(suf)] in by_name:
            return by_name[n[:-len(suf)]]
    # 前缀模糊匹配只保留「旧名是母版/泛称」这种安全方向；新名比旧名长且带形态词已在上面拦掉
    cands = [by_name[k] for k in by_name if k.startswith(n) or (n.startswith(k) and len(k) >= 3)]
    if cands:
        cands.sort(key=lambda k: (0 if ((pm or {}).get(k) or {}).get("ref_usage") == "h3_multi_view" else 1, len(k)))
        return cands[0]
    return None


def _align_prev_assets(ordered, prev_info):
    """按 name 把上一集资产排到前面（沿用图号/描述/类型），新资产追加在后。
    返回 (ordered, reused_n, old_key_map)：old_key_map 是 新图片号 -> 上一集图片号。"""
    pm = (prev_info or {}).get("assets_meta") or {}
    if not pm:
        return ordered, 0, {}
    by_name = {}
    for k, v in pm.items():
        n = str((v or {}).get("name") or "").strip()
        if n:
            by_name[n] = k
    reused, extra, used, old_key_map = [], [], set(), {}
    for it in ordered:
        old_key = _match_prev_name(it["name"], by_name, pm)
        if old_key and old_key not in used:
            used.add(old_key)
            v = pm.get(old_key) or {}
            old_key_map["图片%d" % (len(reused) + 1)] = old_key
            # 沿用图＝连同外形描述一起继承：desc 必须描述「这张图本身」，
            # S2 按剧本新写的 desc 不能盖掉旧 desc（EP36 图片1 是白发白袍金角蛇形态，
            # 被 S2 的「玄青粗布少年」盖掉后图词不符）。形态变化必须单列独立资产并重出图。
            reused.append({"name": it["name"], "type": v.get("type") or it["type"],
                           "ref_usage": v.get("ref_usage") or it["ref_usage"],
                           "desc": v.get("desc") or it.get("desc") or "",
                           "desc_locked": bool(v.get("desc_locked"))})
        else:
            extra.append(it)
    return reused + extra, len(reused), old_key_map


# ----------------------------------------------------------------------------
# 校验
# ----------------------------------------------------------------------------
def _run_checks(out_dir, jpath):
    out = {"check_package": {"error": None, "warn": None, "errors": [], "warns": []},
           "check_storyboard": {"error": None, "warn": None, "errors": [], "warnings": []}}
    # 1) check_package.py
    try:
        p = subprocess.run([sys.executable, os.path.join(HERE, "tools", "check_package.py"), out_dir],
                           capture_output=True, timeout=120)
        so = (p.stdout or b"").decode("utf-8", "replace")
        m = re.search(r"ERROR\s+(\d+)\s*/\s*WARN\s+(\d+)", so)
        if m:
            out["check_package"]["error"] = int(m.group(1))
            out["check_package"]["warn"] = int(m.group(2))
        out["check_package"]["errors"] = [x.strip() for x in so.splitlines() if "[ERROR]" in x][:60]
        out["check_package"]["warns"] = [x.strip() for x in so.splitlines() if "[WARN ]" in x][:60]
    except Exception as e:
        out["check_package"]["errors"] = ["check_package 执行失败：%s" % e]
    # 2) check_storyboard.py --json
    sb = os.path.expanduser(os.path.join("~", ".workbuddy", "skills", "oubu-storyboard", "scripts", "check_storyboard.py"))
    jrep = os.path.join(out_dir, "_check_storyboard.json")
    if os.path.isfile(sb) and os.path.isfile(jpath):
        try:
            subprocess.run([sys.executable, sb, jpath, "--json", jrep], capture_output=True, timeout=120)
            if os.path.isfile(jrep):
                rep = json.load(open(jrep, encoding="utf-8"))
                errs = rep.get("errors") or []
                warns = rep.get("warnings") or []
                out["check_storyboard"] = {"error": len(errs), "warn": len(warns),
                                           "errors": errs[:80], "warnings": warns[:40]}
            else:
                out["check_storyboard"]["errors"] = ["check_storyboard 未生成报告"]
        except Exception as e:
            out["check_storyboard"]["errors"] = ["check_storyboard 执行失败：%s" % e]
    return out


def _error_acts_and_text(checks):
    """把两把尺的 ERROR 归类到幕号。返回 ({no: [msg,...]}, [无幕号错误...])。"""
    per = {}
    loose = []
    sb = checks.get("check_storyboard") or {}
    for e in sb.get("errors") or []:
        if not isinstance(e, dict):
            continue
        code = e.get("code") or ""
        msg = "[%s] %s" % (code, e.get("msg") or "")
        acts = e.get("act")
        if isinstance(acts, list):
            nos = [int(x) for x in acts if isinstance(x, int)]
        elif isinstance(acts, int):
            nos = [acts]
        else:
            nos = []
        if not nos:
            loose.append(msg)
        for no in nos:
            per.setdefault(no, []).append(msg)
    pk = checks.get("check_package") or {}
    for line in pk.get("errors") or []:
        m = re.search(r"ACT-(\d+)", line) or re.search(r"第(\d+)个幕", line)
        if m:
            per.setdefault(int(m.group(1)), []).append("[check_package] " + line[:200])
        else:
            loose.append("[check_package] " + line[:200])
    return per, loose


# ----------------------------------------------------------------------------
# 管线主体（在 task dict 上就地更新）
# ----------------------------------------------------------------------------
def _log(task, msg):
    now = time.strftime("%H:%M:%S")
    task.setdefault("logs", []).append("%s %s" % (now, msg))
    task["logs"] = task["logs"][-200:]
    task["updated"] = time.time()


def _save_task(out_dir, task):
    try:
        pub = {k: v for k, v in task.items() if not k.startswith("_")}
        with open(os.path.join(out_dir, "_gen_state.json"), "w", encoding="utf-8") as f:
            json.dump(pub, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _chat(task, messages, **kw):
    """统一调模型；chat_fn 由服务端/CLI 注入。"""
    t0 = time.time()
    res = task["_chat_fn"](messages, **kw)
    dt = round(time.time() - t0, 1)
    task["llm_calls"] = task.get("llm_calls", 0) + 1
    if isinstance(res, dict):
        content = res.get("content") or ""
        usage = res.get("usage") or {}
        # 累计 token/耗时，给工作台显示平均速度（Strata 实时 tok/s 另由日志接口给）
        toks = 0
        if isinstance(usage, dict):
            for key in ("completion_tokens", "output_tokens", "generated_tokens"):
                try:
                    toks = int(usage.get(key) or 0)
                except (ValueError, TypeError):
                    toks = 0
                if toks:
                    break
        if toks and dt > 0:
            perf = task.setdefault("perf", {"tokens": 0, "seconds": 0.0, "calls": 0})
            perf["tokens"] = int(perf.get("tokens") or 0) + toks
            perf["seconds"] = round(float(perf.get("seconds") or 0) + dt, 1)
            perf["calls"] = int(perf.get("calls") or 0) + 1
            perf["tok_s"] = round(perf["tokens"] / perf["seconds"], 1) if perf["seconds"] else 0.0
            task["speed_tok_s"] = perf["tok_s"]
            _log(task, "LLM 本轮 %d tok / %ss ≈ %.1f tok/s（累计 %d tok / %.1f tok/s）"
                 % (toks, dt, toks / dt, perf["tokens"], perf["tok_s"]))
        return content, usage, dt, res.get("finish_reason") or ""
    return str(res or ""), {}, dt, ""


def _worker_start(task, out_dir):
    try:
        _run(task, out_dir)
    except Exception as e:
        task["status"] = "failed"
        task["error"] = str(e)
        _log(task, "❌ 失败：%s" % e)
    finally:
        task["running"] = False
        task["finished"] = time.time()
        task.pop("_chat_fn", None)
        _save_task(out_dir, task)


def _run(task, out_dir):
    p = task["_params"]
    ep, n_acts, style = p["ep"], p["n_acts"], p["style"]
    novel = p["novel"]
    os.makedirs(os.path.join(out_dir, "assets"), exist_ok=True)
    work_path = os.path.join(out_dir, "_gen_work.json")
    work = task["_work"]
    chat = lambda msgs, **kw: _chat(task, msgs, **kw)  # noqa: E731

    def cancelled():
        return bool(task.get("_cancel"))

    # ---------------- S1 拆幕大纲 ----------------
    if not work.get("outline"):
        task["stage"] = "s1"
        task["stage_label"] = "S1 拆幕大纲"
        _log(task, "S1 拆幕大纲（目标 %d 幕 × 5 秒）…" % n_acts)
        _save_task(out_dir, task)
        prev_block1 = ""
        _prev = task.get("_prev")
        if _prev and _prev.get("assets_meta"):
            _rows = ["- %s｜%s" % ((v.get("name") or ""), (v.get("type") or ""))
                     for v in _prev["assets_meta"].values() if v.get("name")]
            prev_block1 = ("【上一集已有资产（本集人物/场景/道具必须沿用这里的名字写法；"
                           "素材只写「他／主角」就对应到名单里的人名，别另起新名）】\n"
                           + "\n".join(_rows[:60]) + "\n\n")
        user = ("【参数】集号 EP%s；总幕数 N=%d（每幕 5 秒，共 %d 秒）；画风：%s。\n\n%s【小说片段】\n%s\n\n请输出 %d 幕大纲 JSON。"
                % (ep, n_acts, n_acts * 5, style, prev_block1, novel[:12000], n_acts))
        outline = None
        for attempt in (1, 2, 3):
            _user = user
            if attempt == 2:
                _user = ("【硬性纠正】上一轮只输出了 %d 幕，目标必须是 %d 幕。\n"
                         "请重新完整输出 %d 幕，尤其不要漏掉原文末尾 ACT-%02d 及之后的幕。"
                         "原文每标一个 ACT 就是一幕，逐条对应。\n\n" % (len(outline or []), n_acts, n_acts, n_acts)
                         + user)
            elif attempt == 3:
                _user = ("【最后一次硬性要求】只输出 %d 幕 JSON 数组，从 no=1 到 no=%d 连续无缺，"
                         "直接照抄原文 ACT 编号对应的 %d 个节拍，一个不许少。\n\n" % (n_acts, n_acts, n_acts) + user)
            content, usage, dt, fr = chat([{"role": "system", "content": S1_SYSTEM},
                                           {"role": "user", "content": _user}],
                                          temperature=0.35 if attempt == 1 else 0.15,
                                          max_tokens=4000, reasoning_budget=700)
            obj = _extract_json_obj(content)
            acts = (obj or {}).get("acts") if isinstance(obj, dict) else None
            _log(task, "S1 第%d次返回 %d 字符，%s，%ss" % (attempt, len(content),
                                                     ("%d 幕" % len(acts)) if isinstance(acts, list) else "无 acts", dt))
            if isinstance(acts, list) and acts:
                outline = acts
                if len(acts) >= n_acts:
                    break
        if not outline:
            raise RuntimeError("S1 拆幕大纲失败：模型没有返回可解析的 acts")
        if len(outline) < n_acts:
            _log(task, "S1 三轮后仍只有 %d 幕（目标 %d），从原文 ACT 标记兜底补齐" % (len(outline), n_acts))
            # 兜底：从原文直接抓 ACT-xx 段落，补上缺失的幕
            have = len(outline)
            import re as _re
            blocks = _re.split(r"(?im)^\s*ACT[-\s]?(\d+)\b", novel)
            segs = {}
            for i in range(1, len(blocks) - 1, 2):
                try:
                    segs[int(blocks[i])] = blocks[i + 1].strip()
                except ValueError:
                    pass
            for no in range(have + 1, n_acts + 1):
                src = segs.get(no) or segs.get(no - 1) or ""
                outline.append({"no": no, "beat": "ACT-%02d" % no,
                                "scene": "原文场景",
                                "summary": src[:120].replace("\n", " ") or "原文第%d幕（需人工补全）" % no,
                                "speakers": [], "genre": "文戏"})
            task["fixes"].append("S1 模型只给 %d 幕，已从原文 ACT 标记兜底补到 %d 幕" % (have, n_acts))
        cleaned = []
        for i, a in enumerate(outline):
            if not isinstance(a, dict):
                continue
            cleaned.append({
                "no": i + 1,
                "beat": str(a.get("beat") or ("第%d幕" % (i + 1)))[:24],
                "scene": str(a.get("scene") or "场景")[:24],
                "summary": str(a.get("summary") or "")[:120],
                "speakers": [str(x) for x in (a.get("speakers") or []) if str(x).strip()][:4],
                "genre": "武戏" if str(a.get("genre") or "") == "武戏" else "文戏",
            })
        if len(cleaned) > n_acts:
            cleaned = cleaned[:n_acts]
        if not cleaned:
            raise RuntimeError("S1 大纲为空")
        if len(cleaned) != n_acts:
            task["fixes"].append("S1 返回 %d 幕（目标 %d），按 %d 幕继续" % (len(cleaned), n_acts, len(cleaned)))
        work["outline"] = cleaned
        json.dump(work, open(work_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        _save_task(out_dir, task)
    n_acts = len(work["outline"])

    # ---------------- S2 资产清单 ----------------
    if not work.get("assets"):
        task["stage"] = "s2"
        task["stage_label"] = "S2 资产清单"
        _log(task, "S2 资产清单…")
        _save_task(out_dir, task)
        ol_txt = "\n".join("%d. %s/%s：%s" % (a["no"], a["beat"], a["scene"], a["summary"]) for a in work["outline"])
        # 续集：把上一集资产名单喂给 S2，逼它同名沿用，别自己改叫法导致匹配不上当新角色重画
        prev_block = ""
        _prev_info = task.get("_prev")
        if _prev_info and _prev_info.get("assets_meta"):
            _plines = ["- %s｜%s" % ((v.get("name") or ""), (v.get("type") or ""))
                       for v in _prev_info["assets_meta"].values() if v.get("name")]
            prev_block = ("【上一集已有资产（本集要用到的同名资产必须逐字照抄这里的 name；"
                          "只有上一集没有的、或发生形态变化的才起新 name 并单列新资产；本集用不到的超集资产不要列）】\n"
                          + "\n".join(_plines[:60]) + "\n\n")
        user = ("【小说片段】\n%s\n\n【分幕大纲】\n%s\n\n%s列出本集资产清单 JSON。"
                % (novel[:12000], ol_txt, prev_block))
        assets = None
        for attempt in (1, 2):
            content, usage, dt, fr = chat([{"role": "system", "content": S2_SYSTEM},
                                           {"role": "user", "content": user}],
                                          temperature=0.3, max_tokens=4000, reasoning_budget=700)
            obj = _extract_json_obj(content)
            lst = (obj or {}).get("assets") if isinstance(obj, dict) else None
            _log(task, "S2 第%d次返回 %d 字符，%s，%ss" % (attempt, len(content),
                                                     ("%d 项" % len(lst)) if isinstance(lst, list) else "无 assets", dt))
            if isinstance(lst, list) and lst:
                assets = lst
                break
        if not assets:
            # 兜底：从大纲的角色名/场景名拼
            chars, scenes = [], []
            for a in work["outline"]:
                for sp in a.get("speakers") or []:
                    if sp not in chars:
                        chars.append(sp)
                if a.get("scene") and a["scene"] not in scenes:
                    scenes.append(a["scene"])
            assets = ([{"name": c, "type": "character", "ref_usage": "h3_single", "desc": ""} for c in chars]
                      + [{"name": s, "type": "scene", "ref_usage": "h3_scene_sheet", "desc": ""} for s in scenes])
            task["fixes"].append("S2 失败，已按大纲说话人/场景名兜底资产 %d 项" % len(assets))
        # 归一资产表（编号/文件名/ref_usage）
        ordered, meta, seen = [], {}, set()
        for it in assets[:MAX_ASSETS]:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip()[:20]
            if not name or name in seen:
                continue
            typ = str(it.get("type") or "character").lower().strip()
            if typ not in ("character", "scene", "prop"):
                typ = "character"
            use = str(it.get("ref_usage") or "").strip()
            if use not in ("h3_single", "h3_scene_sheet", "h3_multi_view", "h3_group_board"):
                use = "h3_scene_sheet" if typ == "scene" else "h3_single"
            seen.add(name)
            ordered.append({"name": name, "type": typ, "ref_usage": use, "desc": str(it.get("desc") or "")[:200]})
        if not ordered:
            raise RuntimeError("S2 资产清单为空")
        prev_info = task.get("_prev")
        if prev_info and prev_info.get("assets_meta"):
            ordered, reused_n, key_map = _align_prev_assets(ordered, prev_info)
            task["_prev_reused"] = reused_n
            task["_prev_key_map"] = key_map
            _log(task, "续集：沿用上一集 %d 个资产的图号与外形描述（其余 %d 项为新增）"
                 % (reused_n, len(ordered) - reused_n))
        work["assets"] = ordered
        work["assets_meta"] = {}
        for i, it in enumerate(ordered, 1):
            key = "图片%d" % i
            work["assets_meta"][key] = {"name": it["name"], "type": it["type"],
                                        "ref_usage": it["ref_usage"], "desc": it["desc"],
                                        "desc_locked": bool(it.get("desc_locked"))}
        json.dump(work, open(work_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        _save_task(out_dir, task)
    assets_meta = work["assets_meta"]
    assets_map = {k: "%s_%s.png" % (k, _safe_name(v["name"])) for k, v in assets_meta.items()}

    # 续集：把上一集对应资产图复制过来，并分清「沿用真图」和「仍是占位需出图」
    prev_info = task.get("_prev")
    inherited_keys, need_keys = [], []
    if prev_info:
        key_map = task.get("_prev_key_map") or {}
        file_by_key = prev_info.get("file_by_key") or {}
        copied = 0
        for k, fn in assets_map.items():
            old_key = key_map.get(k)
            old_fn = file_by_key.get(old_key) or fn
            src = (prev_info.get("asset_files") or {}).get(old_fn)
            if src and os.path.isfile(src):
                dst = os.path.join(out_dir, "assets", fn)
                if not os.path.isfile(dst):
                    try:
                        shutil.copy2(src, dst)
                        copied += 1
                    except Exception:
                        pass
                w, h = _png_size(src)
                (inherited_keys if (w > 256 or h > 256) else need_keys).append(k)
            else:
                need_keys.append(k)
        if copied:
            _log(task, "续集：复制上一集 %d 张资产图；沿用真图 %d 张、仍是占位需出图 %d 张"
                 % (copied, len(inherited_keys), len(need_keys)))

    # ---------------- S3 分组写词 ----------------
    # 注意：work 文件里不能出现顶层 "acts" 数组，否则 check_package._pick_json 会把它当分镜 JSON
    acts_done = work.setdefault("acts_partial", [])
    done_nos = {int(a.get("no") or 0) for a in acts_done if isinstance(a, dict)}
    groups = [work["outline"][i:i + GROUP_SIZE] for i in range(0, len(work["outline"]), GROUP_SIZE)]
    task["progress"] = task.get("progress") or {}
    task["progress"]["groups"] = len(groups)
    task["progress"]["group_done"] = sum(1 for g in groups if all(a["no"] in done_nos for a in g))
    # 续集：把上一集末尾台账作为本集第一组的继承台账（模型没回台账时继续往后传）
    if prev_info and not work.get("ledger"):
        work["ledger"] = list(prev_info.get("ledger") or [])
    asset_table = "\n".join("- %s｜%s｜%s｜%s｜%s" % (k, v["name"], v["type"], v["ref_usage"], v["desc"])
                            for k, v in assets_meta.items())
    for gi, grp in enumerate(groups):
        if all(a["no"] in done_nos for a in grp):
            continue
        if cancelled():
            task["status"] = "cancelled"
            _log(task, "已取消（S3 第 %d 组前）" % (gi + 1))
            return
        task["stage"] = "s3"
        task["stage_label"] = "S3 写词 第%d/%d组" % (gi + 1, len(groups))
        task["progress"]["group"] = gi + 1
        _log(task, "S3 第%d/%d组（ACT-%02d..ACT-%02d）写词…" % (gi + 1, len(groups), grp[0]["no"], grp[-1]["no"]))
        _save_task(out_dir, task)
        prev_tail = ""
        if not acts_done and prev_info:
            prev_tail = "EP%s 末幕摘要（跨集承接）：%s" % (
                prev_info.get("ep") or "上一集", prev_info.get("tail") or "（无）")
        elif acts_done:
            last = acts_done[-1]
            prev_tail = "ACT-%02d《%s》正文结尾摘要：%s" % (
                int(last.get("no") or 0), last.get("title") or "",
                " / ".join([str(x) for x in (last.get("beats") or [])][-2:])[:300]
                + " || " + (last.get("prompt") or "")[-260:])
        ol_txt = "\n".join("%d. [%s] %s／%s：%s（说话：%s）" % (
            a["no"], a["genre"], a["beat"], a["scene"], a["summary"], "、".join(a.get("speakers") or []) or "无")
            for a in grp)
        ledger_label = ("上一集台账（跨集必须延续）" if (not acts_done and prev_info)
                        else "上一组台账（角色状态，必须延续）")
        user = ("【参数】集号 EP%s；画风：%s；本组 %d 幕（全局第 %d–%d 幕，每幕 5 秒）。\n\n"
                "【本组大纲】\n%s\n\n"
                "【剧情素材（原文或大纲梗概，对齐本组幕号；台词可据此自行编写）】\n%s\n\n"
                "【参考资产表（只能用这些 图片K）】\n%s\n\n"
                "【%s】\n%s\n\n"
                "【上一组末幕摘要（用于承接）】\n%s\n\n"
                "请输出本组 %d 幕的 JSON：{\"acts\":[...],\"ledger\":[...]}。"
                % (ep, style, len(grp), grp[0]["no"], grp[-1]["no"], ol_txt,
                   novel[:8000], asset_table,
                   ledger_label, json.dumps(work.get("ledger") or [], ensure_ascii=False),
                   prev_tail or "（本组是第一组，无上一幕）", len(grp)))
        content, usage, dt, fr = chat([{"role": "system", "content": S3_SYSTEM_BASE},
                                       {"role": "user", "content": user}],
                                      temperature=0.45, max_tokens=16000, reasoning_budget=1200)
        obj = _extract_json_obj(content)
        got = None
        if isinstance(obj, dict):
            got = obj.get("acts")
        elif isinstance(obj, list):
            got = obj
        _log(task, "S3 第%d组返回 %d 字符（%s，%ss，finish=%s）" % (
            gi + 1, len(content), ("%d 幕" % len(got)) if isinstance(got, list) else "解析失败", dt, fr))
        with open(os.path.join(out_dir, "_raw_s3_g%d.txt" % (gi + 1)), "w", encoding="utf-8") as f:
            f.write(content)
        if not isinstance(got, list) or not got:
            raise RuntimeError("S3 第%d组未返回可解析的 acts（原始输出已存 _raw_s3_g%d.txt）" % (gi + 1, gi + 1))
        # 逐幕清洗 + 确定性字段覆盖
        got_by_no = {}
        for idx, a in enumerate(got):
            if isinstance(a, dict):
                try:
                    k = int(a.get("no"))
                except Exception:
                    k = grp[idx]["no"] if idx < len(grp) else 0
                got_by_no[k] = a
        new_acts = []
        for idx, ol in enumerate(grp):
            no = ol["no"]
            src = got_by_no.get(no) or (got[idx] if idx < len(got) and isinstance(got[idx], dict) else {})
            act = _clean_act(src, ol, no, assets_meta=assets_meta)
            new_acts.append(act)
        acts_done.extend(new_acts)
        acts_done.sort(key=lambda x: int(x.get("no") or 0))
        work["acts_partial"] = acts_done
        if isinstance(obj, dict) and isinstance(obj.get("ledger"), list):
            work["ledger"] = obj["ledger"][:12]
        done_nos = {int(a.get("no") or 0) for a in acts_done}
        task["progress"]["group_done"] = sum(1 for g in groups if all(a["no"] in done_nos for a in g))
        json.dump(work, open(work_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        _save_task(out_dir, task)

    if cancelled():
        task["status"] = "cancelled"
        _log(task, "已取消（S4 前）")
        return

    # ---------------- S4 组装 + 占位图 + 出图清单 ----------------
    task["stage"] = "s4"
    task["stage_label"] = "S4 组装 / 占位图"
    _log(task, "S4 组装 JSON、写占位图与出图清单…")
    _save_task(out_dir, task)
    meta = {"title": "本机生成 · EP%s · %d 幕 × 5 秒" % (ep, n_acts),
            "episode": ("EP%s" % ep),
            "acts": n_acts, "granularity": "5s", "segment_sec": "5.0", "shots_per_act": 3,
            "format": "06-六段全中文版式", "style": style,
            "generator": "novel_pipeline/%s" % p.get("llm", "qwen4-local"),
            "placeholder_assets": len(assets_map),
            "asset_count": len(assets_map), "duration_sec": n_acts * 5}
    if prev_info:
        meta["series"] = {"prev_dir": prev_info["dir"], "prev_ep": prev_info.get("ep") or "",
                          "matched_assets": int(task.get("_prev_reused") or 0),
                          "inherited_assets": len(inherited_keys), "need_gen_assets": len(need_keys),
                          "inherited_keys": inherited_keys, "need_gen_keys": need_keys,
                          "inherited_ledger": len(prev_info.get("ledger") or []),
                          "prev_has_ledger": bool(prev_info.get("has_ledger"))}
    data = {"meta": meta, "assets": assets_map, "assets_meta": assets_meta, "acts": acts_done}
    # 正向限定补全（复用试试版的确定性修补）
    try:
        LS._fix_view_guards(data, task["fixes"])
    except Exception as e:
        task["fixes"].append("_fix_view_guards 失败：%s" % e)
    # 占位 PNG（覆盖为 256x256 灰底；已存在且非占位的不动）
    for k, fn in assets_map.items():
        fp = os.path.join(out_dir, "assets", fn)
        if not os.path.isfile(fp):
            LS._png_gray(fp)
    jpath = os.path.join(out_dir, _out_json_name(ep))
    json.dump(data, open(jpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    with open(os.path.join(out_dir, "出图清单.md"), "w", encoding="utf-8") as f:
        f.write("# 出图清单 · EP%s（%d 幕 × 5 秒）\n\n" % (ep, n_acts))
        if prev_info:
            f.write("> 续集自 %s（%s）：匹配上 %d 个资产 —— **%d 张真图直接沿用、%d 张需出图**。\n"
                    % (prev_info["dir"], prev_info.get("ep") or "上一集",
                       int(task.get("_prev_reused") or 0), len(inherited_keys), len(need_keys)))
            if prev_info.get("ledger"):
                f.write("> 已继承状态台账 %d 条，第一幕写跨集承接。\n" % len(prev_info["ledger"]))
            else:
                f.write("> ⚠ 上一集没有状态台账（旧成品包常见），第一幕承接句要人工写。\n")
            f.write("\n## ① 沿用旧图 —— 外形描述已跟着图走，别按剧情重写\n\n")
            f.write("> 沿用＝图与外形描述一起继承。下面的「沿用描述」描述的就是这张图的实际形象，\n")
            f.write("> S2 按本集剧情新写的少年/现代装等描述**不能**覆盖它。\n")
            f.write("> 本集若真的换形态/换装：必须单列独立资产（例：蛆傲天蛟形态），重新出图，别改沿用图。\n")
            f.write("> 发现沿用描述与图不符（极早期包可能写错）：直接改本包 assets_meta 的 desc 并设 desc_locked=true，\n")
            f.write("> 下一集继承会自动带上正确描述。\n\n")
            f.write("| 编号 | 文件 | 名称 | 上一集图号 | 沿用描述（以图为准） | 处理 |\n|---|---|---|---|---|---|\n")
            for k in inherited_keys:
                _d = str(assets_meta[k].get("desc") or "").replace("|", "／")
                f.write("| %s | %s | %s | %s | %s | 与图一致则沿用；换形态单列新资产 |\n"
                        % (k, assets_map[k], assets_meta[k]["name"],
                           (task.get("_prev_key_map") or {}).get(k, "-"), _d))
            f.write("\n## ② 需出图 —— 灰底占位或新增角色\n\n")
        else:
            f.write("> assets/ 里灰底 256×256 的是**占位图**，只为让校验器不报缺图，不能用于成片。\n")
        f.write("> 用豆包或本机 Qwen 按下列描述出图，覆盖同名文件；角色参考图按无头三视图＋双脸颈特写标准出。\n\n")
        f.write("| 编号 | 文件 | 名称 | 类型 | ref_usage | 描述 |\n|---|---|---|---|---|---|\n")
        for k in (need_keys if prev_info else list(assets_meta)):
            v = assets_meta[k]
            f.write("| %s | %s | %s | %s | %s | %s |\n" % (k, assets_map[k], v["name"], v["type"],
                                                          v["ref_usage"], (v["desc"] or "").replace("|", "／")))
        f.write("\n## 分幕参考图用量\n\n")
        for a in acts_done:
            f.write("- ACT-%02d %s：%s\n" % (int(a["no"]), a.get("title") or "",
                                            "、".join(x.split("：")[0] for x in (a.get("refs") or [])) or "无"))
    _save_task(out_dir, task)

    # ---------------- S5 校验修复循环 ----------------
    task["stage"] = "s5"
    task["stage_label"] = "S5 校验"
    checks = _run_checks(out_dir, jpath)
    err_n = (checks["check_package"].get("error") or 0) + (checks["check_storyboard"].get("error") or 0)
    _log(task, "S5 首检：check_package ERROR %s/WARN %s；check_storyboard ERROR %s/WARN %s"
         % (checks["check_package"].get("error"), checks["check_package"].get("warn"),
            checks["check_storyboard"].get("error"), checks["check_storyboard"].get("warn")))
    round_i = 0
    while err_n > 0 and round_i < 2 and not cancelled():
        round_i += 1
        task["stage_label"] = "S5 修复 第%d轮" % round_i
        task["progress"]["round"] = round_i
        per, loose = _error_acts_and_text(checks)
        if not per:
            _log(task, "S5 无幕级错误可修（余 %d 条全局错误，需人工）" % len(loose))
            break
        by_no = {int(a["no"]): a for a in data["acts"]}
        parts = []
        for no in sorted(per)[:8]:
            act = by_no.get(no)
            if not act:
                continue
            parts.append("### 第 %d 幕（ACT-%02d %s）\n【错误】\n- %s\n【当前 prompt】\n%s\n"
                         % (no, no, act.get("title") or "", "\n- ".join(per[no][:6]), act.get("prompt") or ""))
        user = ("只修下列各幕的校验错误，返回 JSON 对象 {\"fixes\":[{\"no\":幕号,\"prompt\":\"修好的完整六段正文\"}]}。\n\n"
                + "\n".join(parts))
        _log(task, "S5 第%d轮：送修 %d 幕（共 %d 条幕级错误）…" % (round_i, len(parts), sum(len(v) for v in per.values())))
        _save_task(out_dir, task)
        content, usage, dt, fr = chat([{"role": "system", "content": FIX_SYSTEM},
                                       {"role": "user", "content": user}],
                                      temperature=0.2, max_tokens=12000, reasoning_budget=900)
        obj = _extract_json_obj(content)
        fixes = (obj or {}).get("fixes") if isinstance(obj, dict) else None
        changed = 0
        if isinstance(fixes, list):
            for fx in fixes:
                if not isinstance(fx, dict):
                    continue
                try:
                    no = int(fx.get("no"))
                except Exception:
                    continue
                newp = str(fx.get("prompt") or "").strip()
                if no in by_no and len(newp) > 80:
                    by_no[no]["prompt"] = newp
                    changed += 1
        _log(task, "S5 第%d轮：模型返回修复 %d 幕，%ss" % (round_i, changed, dt))
        if changed == 0:
            break
        try:
            LS._fix_view_guards(data, task["fixes"])
        except Exception:
            pass
        json.dump(data, open(jpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        checks = _run_checks(out_dir, jpath)
        new_err = (checks["check_package"].get("error") or 0) + (checks["check_storyboard"].get("error") or 0)
        _log(task, "S5 第%d轮后：check_package ERROR %s/WARN %s；check_storyboard ERROR %s/WARN %s"
             % (round_i, checks["check_package"].get("error"), checks["check_package"].get("warn"),
                checks["check_storyboard"].get("error"), checks["check_storyboard"].get("warn")))
        if new_err >= err_n:
            _log(task, "S5 修复没有再减少错误（%d → %d），停止继续修，交人工" % (err_n, new_err))
            err_n = new_err
            break
        err_n = new_err

    # 同步校验器本地写入的 _assets 状态无影响；落最终报告
    report = {"ok": err_n == 0, "error": (None if err_n == 0 else "校验仍有 %d 条 ERROR，需人工修" % err_n),
              "ep": "EP%s" % ep, "acts": len(acts_done), "assets": len(assets_map),
              "placeholder_assets": len(assets_map), "rounds": round_i,
              "seconds": round(time.time() - task["started"], 1),
              "llm_calls": task.get("llm_calls", 0),
              "out_dir": out_dir, "json_path": jpath, "fixes": task["fixes"],
              "check_package": checks["check_package"], "check_storyboard": checks["check_storyboard"]}
    if prev_info:
        report["series"] = {"prev_ep": prev_info.get("ep") or "", "prev_dir": prev_info["dir"],
                            "matched_assets": int(task.get("_prev_reused") or 0),
                            "inherited_assets": len(inherited_keys), "need_gen_assets": len(need_keys),
                            "has_prev_ledger": bool(prev_info.get("ledger"))}
    json.dump(report, open(os.path.join(out_dir, "_gen_report.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    task["report"] = {k: v for k, v in report.items() if k not in ("fixes",)}
    task["result"] = {"json_path": jpath, "out_dir": out_dir,
                      "check_package": {"error": checks["check_package"].get("error"),
                                        "warn": checks["check_package"].get("warn")},
                      "check_storyboard": {"error": checks["check_storyboard"].get("error"),
                                           "warn": checks["check_storyboard"].get("warn")},
                      "placeholders": len(assets_map), "acts": len(acts_done),
                      "rounds": round_i, "seconds": report["seconds"],
                      "series": report.get("series")}
    task["status"] = "done"
    task["stage"] = "done"
    task["stage_label"] = "完成"
    _log(task, "✅ 完成：%d 幕，ERROR %s（package %s / storyboard %s），占位图 %d 张，耗时 %.0fs"
         % (len(acts_done), err_n, checks["check_package"].get("error"),
            checks["check_storyboard"].get("error"), len(assets_map), report["seconds"]))


def _clean_act(src, ol, no, gt=None, assets_meta=None):
    """单幕清洗：确定性字段以大纲/代码为准，模型只负责 prompt 与镜头/台词内容。"""
    src = src if isinstance(src, dict) else {}
    assets_meta = assets_meta or {}
    start = (no - 1) * 5.0
    end = no * 5.0
    genre = ol.get("genre") or "文戏"
    beat = ol.get("beat") or "第%d幕" % no
    scene = ol.get("scene") or ""
    act = {
        "no": no,
        "title": "%s %s" % (genre, beat),
        "genre": genre,
        "beat": beat,
        "scene": scene,
        "group": (no - 1) // GROUP_SIZE + 1,
        "start": _tc(start),
        "end": _tc(end),
        "dur": 5.0,
        "size": str(src.get("size") or "全景 转 特写")[:30],
        "angle": str(src.get("angle") or "平拍")[:12],
        "move": str(src.get("move") or "static")[:12],
        "lens": str(src.get("lens") or "标准 35 毫米，光圈 2.8")[:30],
        "comp": str(src.get("comp") or "")[:200],
        "prompt": str(src.get("prompt") or src.get("prompt_zh") or "").strip(),
        "beat_kind": str(src.get("beat_kind") or ("动作反应镜" if genre == "武戏" else "叙事镜"))[:16],
        "style": genre,
        "fx": str(src.get("fx") or ("impact" if genre == "武戏" else ""))[:16],
    }
    # refs 归一
    refs_out, seen = [], set()
    for r in (src.get("refs") or [])[:8]:
        rs = str(r).strip()
        if not rs:
            continue
        key = rs.split("：")[0].split(":")[0].strip()
        mk = re.match(r"^图片\s*(\d+)$", key)
        if not mk:
            continue
        key = "图片%d" % int(mk.group(1))
        if key not in assets_meta or key in seen:
            continue
        seen.add(key)
        note = rs.split("：", 1)[-1].strip() if "：" in rs else rs.split(":", 1)[-1].strip()
        if note == key:
            note = assets_meta[key]["name"]
        refs_out.append("%s：%s" % (key, note[:40]))
        if len(refs_out) >= 6:
            break
    act["refs"] = refs_out
    act["refs_meta"] = [{"slot": i + 1, "key": r.split("：")[0], "role": assets_meta[r.split("：")[0]]["type"],
                         "note": r.split("：", 1)[1]} for i, r in enumerate(refs_out)]
    # shots 固定 3 镜
    shots = []
    ms = src.get("shots") if isinstance(src.get("shots"), list) else []
    default_sizes = ["FS", "MS", "MCU"]
    for i in range(3):
        m = ms[i] if i < len(ms) and isinstance(ms[i], dict) else {}
        shots.append({"no": i + 1,
                      "size": str(m.get("size") or default_sizes[i])[:8],
                      "angle": str(m.get("angle") or act["angle"] or "平拍")[:12],
                      "move": str(m.get("move") or act["move"] or "static")[:12],
                      "start": _tc(start + [0.0, 1.5, 3.2][i]),
                      "end": _tc(start + [1.5, 3.2, 5.0][i])})
    act["shots"] = shots
    # beats 三拍
    beats = src.get("beats") if isinstance(src.get("beats"), list) else []
    out_b = []
    for i in range(3):
        b = beats[i] if i < len(beats) else None
        if isinstance(b, (list, tuple)) and len(b) >= 2:
            out_b.append([str(b[0])[:24], str(b[1])[:120]])
        elif isinstance(b, dict):
            out_b.append([str(b.get("t") or b.get("label") or "拍%d" % (i + 1))[:24], str(b.get("desc") or b.get("text") or "")[:120]])
        else:
            out_b.append(["%s拍" % ("起承转合"[i] if i < 4 else i), str(b or "")[:120]])
    act["beats"] = out_b
    # dialogue
    dlg = []
    for d in (src.get("dialogue") or [])[:3]:
        if not isinstance(d, dict):
            continue
        text = str(d.get("text") or "").strip()
        if not text:
            continue
        who = str(d.get("who") or d.get("speaker") or "")
        dlg.append({"who": who[:12], "speaker": str(d.get("speaker") or who)[:12],
                    "tone": str(d.get("tone") or "平静")[:12],
                    "rate": float(d.get("rate") or 1.0) if str(d.get("rate") or "1").replace(".", "", 1).isdigit() else 1.0,
                    "text": text[:40], "t0": float(d.get("t0") or 1.5), "t1": float(d.get("t1") or 3.0),
                    "dur": float(d.get("dur") or 1.5), "chan": str(d.get("chan") or "画内")[:6],
                    "shot": int(d.get("shot") or 2) if str(d.get("shot") or "2").isdigit() else 2})
    act["dialogue"] = dlg
    return act


# ----------------------------------------------------------------------------
# 任务管理（服务端与 CLI 共用）
# ----------------------------------------------------------------------------
_JOBS = {}
_JOB_LOCK = threading.Lock()
_ACTIVE_ID = ""


def running_job():
    with _JOB_LOCK:
        j = _JOBS.get(_ACTIVE_ID)
        if j and j.get("status") == "running":
            return j.get("job_id")
    return ""


def get_job(job_id=""):
    with _JOB_LOCK:
        jid = job_id or _ACTIVE_ID
        j = _JOBS.get(jid)
        if not j:
            return None
        return {k: v for k, v in j.items() if not k.startswith("_")}


def cancel_job(job_id=""):
    with _JOB_LOCK:
        jid = job_id or _ACTIVE_ID
        j = _JOBS.get(jid)
        if not j or j.get("status") != "running":
            return False, "没有正在运行的任务"
        j["_cancel"] = True
        return True, "已请求取消（当前模型调用结束后停止）"


def start_job(params, out_dir, chat_fn, work=None):
    """启动后台任务。params: {novel, ep, n_acts, style, llm, resume, prev_dir}

    prev_dir=上一集生成目录时，自动继承资产图号/外形描述/状态台账/末幕摘要（续集模式）。"""
    global _ACTIVE_ID
    with _JOB_LOCK:
        cur = _JOBS.get(_ACTIVE_ID)
        if cur and cur.get("status") == "running":
            return None, "已有生成任务在运行（%s，%s）" % (cur.get("job_id"), cur.get("stage_label") or "")
        jid = time.strftime("nv%m%d-%H%M%S")
        if work is None:
            work = {}
            wp = os.path.join(out_dir, "_gen_work.json")
            if params.get("resume") and os.path.isfile(wp):
                try:
                    work = json.load(open(wp, encoding="utf-8")) or {}
                except Exception:
                    work = {}
        task = {"job_id": jid, "status": "running", "running": True, "_params": params,
                "stage": "init", "stage_label": "准备", "started": time.time(), "updated": time.time(),
                "finished": 0, "params": {k: v for k, v in params.items() if k != "novel"} | {"novel_len": len(params.get("novel") or "")},
                "progress": {"groups": 0, "group_done": 0, "round": 0}, "logs": [],
                "fixes": [], "llm_calls": 0, "out_dir": out_dir, "result": None, "report": None,
                "error": "", "_cancel": False, "_chat_fn": chat_fn, "_work": work}
        task["params"] = {"ep": params.get("ep"), "n_acts": params.get("n_acts"), "style": params.get("style"),
                          "llm": params.get("llm"), "novel_len": len(params.get("novel") or ""),
                          "prev_dir": params.get("prev_dir") or ""}
        if params.get("prev_dir"):
            pv = _load_prev_series(params.get("prev_dir"))
            if pv:
                task["_prev"] = pv
                task["_prev_reused"] = 0
        _JOBS[jid] = task
        _ACTIVE_ID = jid
    t = threading.Thread(target=_worker_start, args=(task, out_dir), daemon=True)
    t.start()
    return get_job(jid), ""

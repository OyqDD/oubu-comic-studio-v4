# -*- coding: utf-8 -*-
"""欧布布漫剧工作台 v4 · 服务端
------------------------------------------------------------
FastAPI + uvicorn：静态前端（LF式样五工作区）+ 真实后端（恢复的 core.* 模块）
- 依赖：优先复用原安装包 _internal（gradio/opencv…），原目录不存在时用系统 Python 依赖
- 渲染引擎：modules/ 里从 exe 恢复的 core.* + ui.layout 字节码（与安装目录无关，可独立运行）
- 端口 7879（占用顺延）
启动：python server.py   （或双击 启动.bat）
"""
import asyncio
import os, sys, json, re, time, io, hashlib, shutil, subprocess, glob as _glob, zipfile, tempfile, secrets, copy

HERE = os.path.dirname(os.path.abspath(__file__))


def _first_dir(*cands):
    for c in cands:
        try:
            if c and os.path.isdir(c):
                return c
        except Exception:
            pass
    return ""


# ---- 原安装目录：可能已被卸载/改名。所有指向它的路径都从这里派生，缺失则逐项降级 ----
APP_HOME = _first_dir(os.environ.get("OUBU_APP_HOME", ""))
HAS_APP_HOME = bool(APP_HOME)

sys.path.insert(0, os.path.join(HERE, "modules"))
sys.path.insert(0, os.path.join(HERE, "tools"))
_internal = os.path.join(APP_HOME, "_internal") if APP_HOME else ""
if _internal and os.path.isdir(_internal):
    sys.path.append(_internal)
else:
    print("[info] 未找到原安装包 _internal，改用系统 Python 依赖（需已装 fastapi/uvicorn/opencv）")

from fastapi import FastAPI, Request, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel
import uvicorn

from core import asset_manager as am
from core import video_merge as vm
from core import storyboard_render as sr
from core import comfy_api as ca
from core import render_settings as rs
from core import rh_bridge
from core import rhtv_bridge
from core import custom_api
from core import autodl_bridge
from core import tela_bridge
from core import video_sr
from core import continuity
import threading

try:
    import ui.layout as UIL
    HAS_UI = True
except Exception as _e:
    HAS_UI = False
    print("[warn] ui.layout 不可用：", _e)

# ---- 运行日志：优先原程序 app.log，其次本应用自己的 logs/server.log ----
LOG_DIR = os.path.join(HERE, "logs")
try:
    os.makedirs(LOG_DIR, exist_ok=True)
except Exception:
    pass
APP_LOG = os.path.join(APP_HOME, "logs", "app.log") if APP_HOME else ""
OWN_LOG = os.path.join(LOG_DIR, "server.log")

STATIC = os.path.join(HERE, "static")
MODE_BATCH = "🚀 模式二：HTML 分镜圣经自动化批量渲染"
MAX_MANUAL_IMAGES = 9
MAX_FILES = 10

app = FastAPI(title="欧布布漫剧 · 导演暗房")


# ---------------- 分镜数据根：路径探测 ----------------
DELETED_DIRNAME = "_已删除_剧集"      # 删剧集只是移到这个子目录，不真删


def _sb_parents():
    """分镜工程的父目录候选：原安装目录 → 用户自己的分镜工程 → 程序目录本身

    ⚠️ 剧集目录默认放在程序目录下的「剧集」里（示例剧_第01集/测试_…），
    这里曾只给 `HERE/workspace`（一个空目录）→ /api/episodes 返回空数组，
    下拉框点开什么都没有，看着像「按钮失效」。
    """
    ps = []
    if APP_HOME:
        ps.append(os.path.join(APP_HOME, "storyboard_workspace"))
    # 开源版：剧集放在程序目录下的「剧集」，不探测其他机器上的路径
    for p in (os.path.join(HERE, "剧集"), os.path.join(HERE, "workspace")):
        if p:
            ps.append(p)
    out, seen = [], set()
    for p in ps:
        k = os.path.normcase(os.path.abspath(p))
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


# 程序目录自己也有子目录，有些里面还真躺着带 acts 的分镜 JSON（uploads 导入中转、
# canvas_out 画布导出），不排掉就会冒充成一部剧集出现在下拉框里
_SYS_DIRS = {
    "static", "logs", "config", "modules", "tools", "deploy", "docs", "dist",
    "uploads", "canvas_out", "thumb_cache", "assets_src", "assets_live",
    "adapters", "review_marks", "exports", "workspace", "音乐库", "_verify", "_gen", "generated",
    "__pycache__", "成片输出", DELETED_DIRNAME,
}


def _is_sys_dir(base, n):
    """base 是程序目录本身时，跳过程序的功能目录"""
    return (os.path.normcase(os.path.abspath(base)) == os.path.normcase(HERE)
            and n.lower() in _SYS_DIRS)


def _json_rank(name):
    """分镜 JSON 的完整度梯级：整集圣经(2) > 分包/拆分(1) > 测试/草稿(0)

    同一目录里常同时躺着「整集48幕」「打戏包12幕」「文戏拆108」「3s测试5条」。
    只按 mtime 取最新，会把 5 条测试包当成默认剧集 —— 所以先按梯级筛，同梯级内再比时间。
    """
    n = os.path.basename(name)
    if any(k in n for k in ("测试", "test", "Test", "草稿", "tmp")):
        return 0
    if "分镜圣经" in n:
        if any(k in n for k in ("拆", "打戏", "文戏", "武戏", "片段")):
            return 1
        return 2
    return 1


def _json_has_acts(p):
    try:
        if os.path.getsize(p) > 4 * 1024 * 1024:
            return False
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        return isinstance(d, dict) and isinstance(d.get("acts"), list) and bool(d["acts"])
    except Exception:
        return False


def _dir_info(d):
    """返回 (最优梯级, 该梯级内最新 mtime)；目录里没有有效分镜则 None"""
    rows = []
    try:
        for dp, dirs, names in os.walk(d):
            dirs[:] = [x for x in dirs
                       if x.lower() not in ("backups", "_旧版", "__pycache__", "assets",
                                            "work", "成片输出", "uploads")]
            for n in names:
                if not n.lower().endswith(".json") or ".bak_" in n:
                    continue
                p = os.path.join(dp, n)
                try:
                    rows.append((_json_rank(n), os.path.getmtime(p), p))
                except Exception:
                    pass
    except Exception:
        return None
    rows.sort(key=lambda x: (x[0], x[1]), reverse=True)
    for rank, mt, p in rows[:20]:
        if _json_has_acts(p):
            return (rank, mt)
    return None


def _first_episode():
    """在分镜父目录里挑一个最像「整集」的剧集目录；都不行就返回 workspace"""
    for base in _sb_parents():
        if not os.path.isdir(base):
            continue
        best = None
        try:
            names = sorted(os.listdir(base))
        except Exception:
            continue
        for n in names:
            if n == DELETED_DIRNAME or _is_sys_dir(base, n):
                continue
            d = os.path.join(base, n)
            if not os.path.isdir(d):
                continue
            info = _dir_info(d)
            if not info:
                continue
            if best is None or info > best[0]:
                best = (info, d)
        if best:
            return best[1]
    tail = os.path.join(HERE, "剧集")
    try:
        os.makedirs(tail, exist_ok=True)
    except Exception:
        pass
    return tail


DEFAULT_ROOT = _first_episode()

# ---------------- 状态 ----------------
STATE_PATH = os.path.join(HERE, "config", "current_episode.json")


def _init_root():
    """启动时恢复上次选中的剧集；记录的目录已失效（被删/改名）则回落到探测结果"""
    root = ""
    try:
        if os.path.isfile(STATE_PATH):
            with open(STATE_PATH, encoding="utf-8") as f:
                root = (json.load(f) or {}).get("root") or ""
    except Exception:
        root = ""
    if not root or not os.path.isdir(root):
        root = DEFAULT_ROOT
    return root


def _save_root():
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump({"root": STATE.get("root") or ""}, f, ensure_ascii=False)
    except Exception:
        pass


STATE = {"root": _init_root(), "data": None, "name": "", "path": ""}

# 上次记录的剧集目录若已失效（安装目录被删/改名），把探测到的结果写回去，
# 免得每次启动都重新扫盘、也免得配置里一直留着一个死路径。
try:
    _saved = ""
    if os.path.isfile(STATE_PATH):
        with open(STATE_PATH, encoding="utf-8") as f:
            _saved = (json.load(f) or {}).get("root") or ""
    if _saved != STATE["root"]:
        _save_root()
except Exception:
    pass

QUEUE = {"auto_export": False, "labels": [], "started_at": 0}

RENDER = {
    "running": False, "stop": False,
    "messages": [], "video": None, "error": None, "output": None,
    "started": None, "finished": None, "total": 0, "done": 0,
    # 当前正在渲的那一幕：前端靠它做「流动光带」，让人一眼看到跑到哪了
    "current": None,        # "ACT-03"
    "current_no": None,     # 3
    "current_started": None,  # 该幕开始时间戳
    "plan": [],             # 本次要渲的幕（["ACT-01", ...]，含跳过的），用于标「排队中」
    "plan_done": [],        # 本次已完成的幕
    # 剧集结构页跑马灯：当前走哪条路线（tela 单采 / ComfyUI 双采 / 云端 API）、
    # 参数摘要一行、当前幕的阶段表（准备→一采→二采→超分→归档）与所在步
    "route": "",            # 显示名：tela 单采 / ComfyUI 双采 / 云端 API·xxx
    "params": "",           # 参数摘要：一采 6步 0.4MP 864x480 · 二采 2步 1.0MP 去噪0.55
    "stages": [],           # [{k,t,d}]
    "stage_idx": 0,
    "stage_t0": None,
    # —— 中断可靠性（2026-10-21 修「点了中断还卡在渲染中」）——
    "stop_at": None,        # 中断请求时间戳；_abort_guard 只在这个时间窗内生效
    "worker_alive": False,  # 后台线程是否还没退出（退出前不许开新渲染）
    "gen": 0,               # 渲染代数：僵尸线程不能改新任务的状态
}

def _pick_out_dir():
    """成片输出根目录。C 盘吃紧时整块搬到别的盘：

    优先级：config/paths.json 的 out_dir（绝对路径，或相对程序目录）→ 默认 HERE/成片输出。
    只认配置 + 默认值，不做环境探测，避免同一份配置在两台机器上跑出不同目录。
    """
    p = ""
    try:
        with open(os.path.join(HERE, "config", "paths.json"), encoding="utf-8") as f:
            p = (json.load(f) or {}).get("out_dir") or ""
    except Exception:
        p = ""
    p = str(p or "").strip()
    if not p:
        return os.path.join(HERE, "成片输出")
    return os.path.normpath(p if os.path.isabs(p) else os.path.join(HERE, p))


OUT_DIR = _pick_out_dir()


def _pick_cloud_out_dir():
    """云端（AutoDL）出片的落地目录 —— 单独一个文件夹。

    为什么单独：云端那条链路的片子是「从实例下载回来」的，跟本机渲出来的混在
    同一个目录里，想整块拷走 / 整块清空 / 核对「哪几条是云端产的」时分不清。
    优先级：config/paths.json 的 cloud_out_dir → 与 out_dir 同一个盘根的「云端出片」。
    """
    p = ""
    try:
        with open(os.path.join(HERE, "config", "paths.json"), encoding="utf-8") as f:
            p = (json.load(f) or {}).get("cloud_out_dir") or ""
    except Exception:
        p = ""
    p = str(p or "").strip()
    if p:
        return os.path.normpath(p if os.path.isabs(p) else os.path.join(HERE, p))
    drive = os.path.splitdrive(os.path.abspath(OUT_DIR))[0]
    return os.path.normpath(os.path.join(drive or HERE, "云端出片"))


CLOUD_OUT_DIR = _pick_cloud_out_dir()


def _cloud_out_dir():
    """云端落地根：config/autodl.json 的 out_dir 可覆盖（设置界面里能改）。"""
    try:
        p = str((_autodl_cfg() or {}).get("out_dir") or "").strip()
    except Exception:
        p = ""
    if p:
        return os.path.normpath(p if os.path.isabs(p) else os.path.join(HERE, p))
    return CLOUD_OUT_DIR


def _out_root():
    """当前后端该往哪个根目录落片。云端单独一个文件夹，不跟本机成片混。"""
    try:
        if _render_backend() == "autodl":
            return _cloud_out_dir()
    except Exception:
        pass
    return OUT_DIR


def _out_roots():
    """所有可能的落地根（当前后端优先）。只读列表（成片库/任务日志）用，别拿来写入。"""
    out = []
    for p in (_out_root(), OUT_DIR, CLOUD_OUT_DIR):
        if p and p not in out:
            out.append(p)
    return out


def _out_dir():
    """成片输出目录按剧集隔离：<根>/<剧集目录名>

    根目录由 _out_root() 决定（本机 / 云端各一个根）。旧版所有剧集共用一个目录，
    导致换分镜后旧成片被误判为「已渲染」。
    """
    try:
        stem = os.path.basename(os.path.abspath(STATE.get("root") or ""))
    except Exception:
        stem = ""
    stem = re.sub(r'[\\/:*?"<>|]+', "_", (stem or "").strip())[:60] or "默认"
    return os.path.join(_out_root(), stem)


# 不预热「上次成片」：RENDER["video"] 只代表**本次运行**的产出。
# 以前这里会把 成片输出/ 里最新那个 mp4 塞进来，结果一打开页面、或者一点中断，
# 播放器就冒出一个跟当前剧集完全无关的旧片（用户：「出来了个不认识的视频」）。
# 想看历史成片走「成片审查 / 成片库」，那里按剧集 + 幕次分目录，不会串。


def _read_meta(path):
    """读一个分镜文件，返回含 acts 的 dict；不是分镜就返回 None（HTML 分支保留以兼容旧包）"""
    try:
        with open(path, encoding="utf-8") as f:
            txt = f.read()
    except Exception:
        return None
    if path.lower().endswith(".json"):
        try:
            d = json.loads(txt)
        except Exception:
            return None
        return d if isinstance(d, dict) and isinstance(d.get("acts"), list) and d.get("acts") else None
    i = txt.find("const storyboardMeta")
    if i < 0:
        return None
    s = txt.find("{", i)
    depth, j, ins, esc = 0, s, False, False
    while j < len(txt):
        c = txt[j]
        if ins:
            if esc: esc = False
            elif c == "\\": esc = True
            elif c == '"': ins = False
        else:
            if c == '"': ins = True
            elif c == "{": depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0: break
        j += 1
    try:
        d = json.loads(txt[s:j + 1])
    except Exception:
        return None
    return d if isinstance(d, dict) and d.get("acts") else None


def _scan_episode(base):
    """扫一个剧集目录，返回按「完整度梯级 → 修改时间」升序的候选文件

    目录里常有整集版 / 打戏包 / 拆分版 / 3s 测试包并存，只按 mtime 取最新会绑到测试包上。
    """
    cands = []
    for dp, dirs, names in os.walk(base):
        # 跳过备份/归档目录，否则重启后会绑定到最新的备份副本，写盘写错文件
        dirs[:] = [d for d in dirs
                   if d.lower() not in ("backups", "_旧版", "__pycache__", "成片输出", "uploads")]
        for n in names:
            if ".bak_" in n or n.lower().endswith((".tmp", ".bak")):
                continue
            if os.path.splitext(n)[1].lower() != ".json":
                continue
            p = os.path.join(dp, n)
            try:
                cands.append((_json_rank(n), os.path.getmtime(p), p))
            except Exception:
                pass
    cands.sort(key=lambda x: (x[0], x[1]))
    return cands


def _fill_groups(data):
    """豆包出的包经常不写 acts[].group

    后果不只是界面显示成一段 —— 渲染按段筛选时是 `(a.get("group") or 0) == segment`，
    全空就筛出空集合，点「渲染本段」会直接报「没有匹配的幕」。

    这里在内存里补上：标题里的显式组号优先，否则每 4 幕一段。规则与 summarize 完全一致。
    """
    for i, a in enumerate((data or {}).get("acts") or []):
        if a.get("group"):
            continue
        head = (str(a.get("title") or "") + " " + str(a.get("prompt") or ""))[:80]
        m = (re.search(r"【\s*组\s*(\d+)", head) or re.search(r"第\s*(\d+)\s*组", head))
        a["group"] = int(m.group(1)) if m else (i // 4 + 1)
    return data


def load_storyboard(root):
    """读取最新分镜 JSON（HTML 路线已废弃：JSON + assets 是唯一事实来源）

    逐目录尝试，第一个有结果的目录胜出 —— 不把 root 和兜底目录的候选混在一起排序，
    否则用户切到第六集，会被兜底目录里更新的第八集文件顶掉。
    """
    for base in [root, DEFAULT_ROOT, os.path.join(HERE, "config")]:
        if not base or not os.path.isdir(base):
            continue
        for _, _, path in reversed(_scan_episode(base)):
            d = _read_meta(path)
            if d:
                return _fill_groups(d), os.path.basename(path), path
    return None, None, None


_TC_BAD = set()      # 解析失败/可疑的原始写法，供「包体检」展示（不阻断渲染）


def parse_tc_strict(v):
    """时间码 → 秒。**认所有常见写法**，解析不了返回 None（不静默当 0）。

    2026-10-30 修：旧实现 `findall(r"\\d+" )[:3]` 把第 3 段一律当毫秒，
    于是下面这些**都算错**（实测 7/10 种写法出错）：

        "00:07.5"       → 7.005（应 7.5）     ← 少 495ms
        "00:07"         → 0.0  （应 7.0）     ← 整幕时长归零
        "7.5"           → 0.0  （应 7.5）
        "00:00:07.000"  → 0.007（应 7.0）     ← 差 1000 倍
        "1:05.5"        → 65.005（应 65.5）

    豆包/人工改包时写法一变，时长就静默算错，而 H3 的帧数 = round(秒×24)，
    时长错 → 帧数错 → 出片长度错，且日志里看不出任何异常。这条必须宽容。
    """
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    # 全角 colon / 中文逗号 / 结尾「秒」或 s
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
            pat = r"\d+(?:\.\d+)?$" if last else r"\d+$"
            if not re.fullmatch(pat, p):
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


def _gint(v, default=0):
    """group → 整数。豆包出的包常写 `B-出仓`／`第一段` 这类文字分组，
    直接 int() 会抛 ValueError 把整个导入打成 500（真实踩过）。
    能取到数字就取，取不到退回 default，绝不抛。"""
    if isinstance(v, bool):
        return default
    if isinstance(v, int):
        return v
    s = str(v or "").strip()
    if not s:
        return default
    if s.isdigit():
        return int(s)
    m = re.search(r"\d+", s)
    return int(m.group()) if m else default


def tc(s):
    """时间码 → 秒。渲染链路唯一入口（13 处调用）。

    宽容解析，解析不了退回 0.0 以维持原有调用方行为，但把原始写法记进
    `_TC_BAD`，让「🩺 包体检」能把它指出来——**不静默**。
    """
    v = parse_tc_strict(s)
    if v is None:
        if s not in (None, ""):
            _TC_BAD.add(str(s))
        return 0.0
    return v


def prompt_digest(p, limit=90):
    """卡片摘要：优先取本幕独有的镜头内容，再退回 summary/一句话总述。

    同一组 4 幕共享 subject_definitions 与 summary，只有 [Shot N] / 动作节拍是本幕独有的，
    所以卡片必须展示镜头内容，否则看起来像"四幕提示词一样"。
    """
    p = p or ""
    m = re.search(r"\[Shot\s*\d+\][^\n]*", p)
    if m:
        t = re.sub(r"\bAt\s*\d{2}:\d{2}\.\d{3},?\s*", "", m.group(0))
        t = re.sub(r"^\[Shot\s*\d+\]\s*", "", t).strip()
        if t:
            return t[:limit]
    m = re.search(r"^\s*\d+(?:\.\d+)?\s*[–\-~]\s*\d+(?:\.\d+)?\s*秒[：:]\s*([^\n]+)", p, re.M)
    if m:
        return m.group(1).strip()[:limit]
    m = re.search(r"一句话总述[：:]\s*([^\n]+)", p)
    if m:
        return m.group(1).strip()[:limit]
    m = re.search(r"summary:\s*([^\n]+)", p)
    if m:
        t = re.sub(r"（\d+s 段\s*\d+）", "", m.group(1)).strip()
        if t:
            return t[:limit]
    lines = [l.strip() for l in p.splitlines()
             if l.strip() and not re.match(r"^(subject_definitions|【|- <Subject|- Composition|- Figure)", l.strip())]
    return (" ".join(lines))[:limit]


def _drop_progress_labels(labels):
    """从渲染器进度文件里删掉指定幕的断点记录，返回删掉几条"""
    try:
        p = _progress_path()
        if not os.path.isfile(p):
            return 0
        with open(p, encoding="utf-8") as f:
            pg = json.load(f)
        node = pg.get("done") if isinstance(pg.get("done"), dict) else pg
        if not isinstance(node, dict):
            return 0
        hit = 0
        for lb in labels:
            if node.pop(lb, None) is not None:
                hit += 1
        if hit:
            with open(p, "w", encoding="utf-8") as f:
                json.dump(pg, f, ensure_ascii=False, indent=1)
        return hit
    except Exception:
        return 0


def _on_episode_switch(old_root, new_root, data):
    """换剧集/换包时，清掉新幕号在旧剧集留下的断点记录。

    渲染器按 ACT 标签记断点。换包后幕号往往还是 ACT-01..，不清就会被判
    「已完成」直接跳过，表现为点了生成却不出片、日志还一切正常。
    同一剧集内重载不清，保留真正的断点续传。
    """
    try:
        if os.path.abspath(old_root or "") == os.path.abspath(new_root or ""):
            return 0
    except Exception:
        pass
    # 换集后旧集的成片不能留在渲染面板里（否则又变成「不认识的视频」）
    if not RENDER.get("running"):
        RENDER["video"] = None
        RENDER["output"] = None
        RENDER["done"] = 0
        RENDER["total"] = 0
        RENDER["error"] = None
        RENDER["messages"] = []
        RENDER["started"] = None
        RENDER["stop"] = False
    labels = ["ACT-%02d" % int(a.get("no") or 0) for a in ((data or {}).get("acts") or [])]
    # 本剧集已有成片的幕保留断点（切回来还能接着渲），其余清掉
    try:
        have = set()
        for f in os.listdir(_out_dir()):
            if f.lower().endswith(".mp4"):
                for x in re.findall(r"ACT-(\d+)", f):
                    have.add(int(x))
    except Exception:
        have = set()
    labels = [lb for lb in labels if int(lb.split("-")[1]) not in have]
    return _drop_progress_labels(labels)


def _amap(data=None):
    """资产元数据统一成 dict 视图 {key: {name,type,desc,role}}

    豆包出的包常写成 list：[{key,type,name,desc}]，本工作台内部一律按 dict 用。
    这里只做只读视图，不动磁盘格式 —— 写盘时若用户编辑过资产才会落成 dict。
    """
    d = STATE.get("data") if data is None else data
    am = (d or {}).get("assets_meta")
    if isinstance(am, dict):
        return am
    out = {}
    if isinstance(am, list):
        for it in am:
            if not isinstance(it, dict):
                continue
            k = str(it.get("key") or it.get("k") or it.get("name") or "").strip()
            if not k:
                continue
            out[k] = {"name": it.get("name") or k,
                      "type": it.get("type") or "other",
                      "desc": it.get("desc") or it.get("ds") or "",
                      "role": it.get("role") or ""}
    return out


def _amap_mut(data):
    """要改资产元数据时用：list 形态先原地转成 dict，避免 setdefault 拿到 list 报错"""
    if not isinstance(data, dict):
        return {}
    am = data.get("assets_meta")
    if not isinstance(am, dict):
        am = _amap(data)
        data["assets_meta"] = am
    return am


def _act_dur(a):
    """一幕的时长（秒）：优先 duration，其次 end-start，最后按 5s 兜底"""
    d = a.get("duration")
    if isinstance(d, (int, float)) and d > 0:
        return round(float(d), 1)
    try:
        if isinstance(d, str) and d.strip().replace(".", "").isdigit():
            return round(float(d), 1)
    except Exception:
        pass
    span = round(tc(a.get("end")) - tc(a.get("start")), 1)
    return span if span > 0 else 5.0


def summarize(data):
    """压缩成前端需要的结构"""
    acts_raw = (data or {}).get("acts") or []
    acts, segs = [], {}
    for i, a in enumerate(acts_raw):
        # 段号：豆包常常不写 group，这里按「标题里显式组号 → 每 4 幕兜底」推导。
        # 只在展示层推导，不改磁盘数据（导入时 _normalize_storyboard 才真正写回）。
        g = a.get("group")
        if not g:
            head = (str(a.get("title") or "") + " " + str(a.get("prompt") or ""))[:80]
            m = (re.search(r"【\s*组\s*(\d+)", head) or re.search(r"第\s*(\d+)\s*组", head))
            g = int(m.group(1)) if m else (i // 4 + 1)
        try:
            g = int(g)
        except Exception:
            g = i // 4 + 1
        segs.setdefault(g, {"g": g, "nm": "段%d" % g, "n": 0})
        segs[g]["n"] += 1
        shots = a.get("shots") or []
        if not shots:
            # 豆包不写镜头表时按提示词关键词现推一个，免得编辑面板全是空下拉（不写盘）
            shots = [dict(_infer_shot(a.get("prompt") or ""), no=1)]
        acts.append({
            "n": a.get("no"), "t": a.get("title", ""), "g": g,
            "d": _act_dur(a),
            "s": len(shots),
            "prompt": (a.get("prompt") or "")[:600],
            "digest": prompt_digest(a.get("prompt") or ""),
            "refs": (a.get("refs") or [])[:6],
            "dlg": " / ".join(dialogue_lines(a.get("dialogue")))[:120],
            "shots": [{"no": s.get("no"), "size": s.get("size"), "angle": s.get("angle"),
                       "move": s.get("move")} for s in shots[:4]],
        })
    amap = _amap(data)
    assets = [{"k": k, "nm": (v or {}).get("name") or k, "ty": (v or {}).get("type", "other"),
               "ds": ((v or {}).get("desc") or "")} for k, v in amap.items()]
    meta = (data or {}).get("meta") or {}
    return {
        "name": STATE["name"], "style": str(meta.get("style", "")),
        "acts": acts, "assets": assets,
        "segments": sorted(segs.values(), key=lambda x: x["g"]),
        "total_sec": round(sum(a["d"] for a in acts), 1),
        "shot_total": sum(a["s"] for a in acts),
    }


NOISE = ("Traceback", 'File "', "handle:", "Exception in callback", "ConnectionReset",
         "ProactorBasePipeTransport", "asyncio", "====", "程序目录", "日志文件", "服务地址")


def _log_path():
    """优先原程序 app.log（真渲染日志），其次本应用自己的 logs/server.log"""
    for p in (APP_LOG, OWN_LOG):
        if p and os.path.isfile(p):
            return p
    return ""


def _log(msg):
    """写本应用日志：原程序卸载后，运行日志栏靠这个才有内容"""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(OWN_LOG, "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass


def log_tail(n=60):
    p = _log_path()
    if not p:
        return ["（暂无运行日志：原程序 app.log 已随安装目录删除，本应用操作会记录到 logs/server.log）"]
    try:
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 30000))
            txt = f.read().decode("utf-8", "replace")
        out = [l.strip() for l in txt.splitlines()
               if l.strip() and not any(k in l for k in NOISE)]
        if not out:
            return ["（日志为空：%s）" % os.path.basename(p)]
        return out[-n:]
    except Exception as e:
        return ["（读不到运行日志：%s）" % e]


# ---------------- API ----------------
class SyncReq(BaseModel):
    root: str = ""


class ProbeReq(BaseModel):
    port: str = "8188"


@app.get("/api/bootstrap")
def api_bootstrap():
    data, name, path = load_storyboard(STATE["root"])
    if data:
        STATE["data"], STATE["name"], STATE["path"] = data, name, path
    _root = STATE.get("root") or DEFAULT_ROOT
    s = summarize(data) if data else None
    _ep = os.path.basename(os.path.abspath(_root)) or "未命名分镜"
    if s and isinstance(s, dict):
        # 前端标题用剧集目录名（比 JSON 文件名更接近「第 N 集」的语义）
        s["ep"] = str((data or {}).get("meta", {}).get("title") or _ep)
    return {
        "license": bool(am.check_activation()),
        "root": _root,
        "ep": _ep,
        "file": name,
        "machine": am.get_machine_code(),
        "comfy": {"port": "8188"},
        "storyboard": s,
        "log": log_tail(40),
        "settings": {k: v.get("value") for k, v in (rs.effective() or {}).items()},
        "render_wired": True,
    }


@app.post("/api/sync")
def api_sync(req: SyncReq):
    data, name, path = load_storyboard(req.root)
    if not data:
        return JSONResponse({"ok": False, "msg": "未找到分镜文件（.json/.html）"})
    old_root = STATE.get("root")
    STATE["root"], STATE["data"], STATE["name"] = req.root, data, name
    STATE["path"] = path
    _save_root()
    clr = _on_episode_switch(old_root, req.root, data)
    return {"ok": True, "msg": "已同步 %s" % name, "cleared": clr,
            "storyboard": summarize(data)}


# ---------------- 一键导入：资产图 + 分镜 JSON 的 zip ----------------
WORKSPACE = os.path.join(HERE, "剧集")
try:
    os.makedirs(WORKSPACE, exist_ok=True)
except Exception:
    pass
ZIP_LIMIT = 2 * 1024 * 1024 * 1024  # 2GB


def _zip_name(info):
    """尽量正确解出中文文件名（Windows 打的包多为 GBK，无 UTF-8 标志位）"""
    n = info.filename
    if info.flag_bits & 0x800:
        return n
    try:
        return n.encode("cp437").decode("gbk")
    except Exception:
        try:
            return n.encode("cp437").decode("utf-8")
        except Exception:
            return n


def _safe_join(root, rel):
    rel = (rel or "").replace("\\", "/").lstrip("/")
    if not rel or rel.startswith("../") or "/../" in rel:
        return None
    p = os.path.abspath(os.path.join(root, rel))
    return p if p.startswith(os.path.abspath(root)) else None


def _walk_images(root):
    out = []
    for dp, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ("__MACOSX", "backups", "成片输出")]
        for n in names:
            if os.path.splitext(n)[1].lower() in (".png", ".jpg", ".jpeg", ".webp"):
                out.append(os.path.join(dp, n))
    return out


def _pick_json(root):
    cands = []
    for dp, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ("__MACOSX", "backups", "成片输出")]
        for n in names:
            if not n.lower().endswith(".json") or ".bak_" in n:
                continue
            p = os.path.join(dp, n)
            try:
                d = json.load(open(p, encoding="utf-8"))
            except Exception:
                continue
            acts = d.get("acts") if isinstance(d, dict) else None
            if not acts:
                continue
            cands.append((len(acts) + (500 if "分镜" in n else 0), p, d))
    cands.sort(key=lambda x: -x[0])
    return (cands[0][1], cands[0][2]) if cands else (None, None)


_SHOT_SIZE_RULES = (
    (r"大特写|眼部特写|眼神特写", "ECU"),
    (r"特写|手指|眼中|令牌特写", "CU"),
    (r"近景|半身", "MCU"),
    (r"中全景", "MFS"),
    (r"中景|两个人|两人|对话|过肩", "MS"),
    (r"全景|全貌|环境|城门|庭院|巷道", "FS"),
    (r"远景|大远景|航拍|俯瞰全城", "LS"),
)


def _infer_shot(prompt):
    """按中文提示词里的关键词猜一个镜头参数（景别/机位/运镜）。

    只是默认值，导演在编辑面板里随时改；目的是别让人对着一堆空下拉手填。
    """
    p = str(prompt or "")
    size, best = "MS", None
    for pat, code in _SHOT_SIZE_RULES:
        m = re.search(pat, p)
        if m and (best is None or m.start() < best):
            best, size = m.start(), code
    if re.search(r"仰拍|低角度|仰视|自下而上", p):
        angle = "low-angle"
    elif re.search(r"俯拍|高角度|俯视|自上而下", p):
        angle = "high-angle"
    elif "过肩" in p:
        angle = "over-shoulder"
    elif re.search(r"顶拍|正俯", p):
        angle = "top-down"
    elif re.search(r"斜角|荷兰", p):
        angle = "dutch"
    elif re.search(r"三四侧|侧面", p):
        angle = "eye-level-three-quarter"
    else:
        angle = "eye-level"
    # 运镜：优先读显式的「运镜：」行（2026-11-27）；没有才退回全文关键词。
    # 全文匹配的老写法会把人物的「不动」「往外推」「往下压」当成运镜，判断必错。
    mline = ""
    mm = re.search(r"(?m)^运镜[：:](.+)$", p)
    if mm:
        mline = mm.group(1)
    src = mline or p
    if re.search(r"甩镜|急甩|横甩", src):
        move = "whip"
    elif re.search(r"摇臂|升降|垂直升|垂直降", src):
        move = "crane"
    elif re.search(r"航拍|无人机|高空", src):
        move = "aerial"
    elif re.search(r"环绕|绕拍|绕他|半圈", src):
        move = "arc"
    elif re.search(r"焦点从|焦点移|焦点落|焦点递|跟焦", src):
        move = "focus"
    elif re.search(r"横移|侧移|平移", src):
        move = "truck"
    elif re.search(r"跟拍|跟随|追着|跟着", src):
        move = "tracking"
    elif re.search(r"纵摇|上下摇|往上摇|往下摇", src):
        move = "tilt"
    elif re.search(r"横摇|摇镜|摇过|摇向", src):
        move = "pan"
    elif re.search(r"变焦", src):
        move = "zoom"
    elif re.search(r"拉远|后拉|往后拉|拉开|拉成", src):
        move = "dolly-out"
    elif re.search(r"推近|推进|推向|推镜|缓缓推|往前压|往.{0,6}推", src):
        move = "dolly"
    elif re.search(r"固定镜头|镜头不动|机位不动|静止|定格", src):
        move = "static"
    elif re.search(r"手持|抖动", src):
        move = "handheld"
    else:
        move = "static"
    return {"size": size, "angle": angle, "move": move}


def _normalize_storyboard(data, root):
    """把外部生成的分镜修成工作台能直接跑的形态，返回统计"""
    stats = {"assets_fixed": 0, "assets_added": 0, "meta_fixed": 0, "time_fixed": 0}
    acts = data.get("acts") or []
    adir = os.path.join(root, "assets")
    os.makedirs(adir, exist_ok=True)

    # 1) 散图统一收进 assets/（不动原位置，复制一份）
    imgs = _walk_images(root)
    moved = 0
    for p in imgs:
        if os.path.dirname(os.path.abspath(p)) == os.path.abspath(adir):
            continue
        dst = os.path.join(adir, os.path.basename(p))
        if not os.path.exists(dst):
            try:
                shutil.copy2(p, dst)
                moved += 1
            except Exception:
                pass

    # 2) 建立文件名索引（不区分大小写、带/不带扩展名）
    idx = {}
    for n in os.listdir(adir):
        p = os.path.join(adir, n)
        if os.path.isfile(p):
            idx[n.lower()] = n
            idx[os.path.splitext(n)[0].lower()] = n

    # 3) 修 assets 映射
    assets = data.get("assets") if isinstance(data.get("assets"), dict) else {}
    for k, fn in list(assets.items()):
        cand = idx.get(str(fn).lower()) or idx.get(os.path.splitext(str(fn))[0].lower())
        if cand and cand != fn:
            assets[k] = cand
            stats["assets_fixed"] += 1

    # 4) 缺表时用 refs 的键补
    keys = set()
    for a in acts:
        for r in (a.get("refs") or []):
            k = str(r).split("：")[0].split(":")[0].strip()
            if k and "需补" not in k:
                keys.add(k)
    for k in keys:
        if k in assets:
            continue
        for ext in (".png", ".jpg", ".jpeg", ".webp"):
            cand = idx.get((k + ext).lower())
            if cand:
                assets[k] = cand
                stats["assets_added"] += 1
                break
    data["assets"] = assets

    # 5) 幕字段：编号 / 分组 / 时间码 / 参考图元数据
    for i, a in enumerate(acts):
        if not a.get("no"):
            a["no"] = i + 1
        if not a.get("shots"):
            # 豆包常常不写镜头表。这里按提示词里的关键词给一个合理默认，
            # 免得导演打开编辑面板对着一堆空下拉手填。
            a["shots"] = [dict(_infer_shot(a.get("prompt") or ""),
                               no=1, start=a.get("start"), end=a.get("end"))]
            stats["shots_added"] = stats.get("shots_added", 0) + 1
        if not a.get("group"):
            head = (str(a.get("title") or "") + " " + str(a.get("prompt") or ""))[:80]
            m = (re.search(r"【\s*组\s*(\d+)", head) or re.search(r"第\s*(\d+)\s*组", head)
                 or re.search(r"组\s*(\d+)", head))
            a["group"] = int(m.group(1)) if m else (i // 4 + 1)
        st = tc(a.get("start"))
        en = tc(a.get("end"))
        if en <= st:
            en = st + 5.0
            stats["time_fixed"] += 1
        if not isinstance(a.get("start"), str) or ":" not in str(a.get("start")):
            a["start"] = _fmt_tc(st)
            stats["time_fixed"] += 1
        if not isinstance(a.get("end"), str) or ":" not in str(a.get("end")):
            a["end"] = _fmt_tc(en)
            stats["time_fixed"] += 1

        refs = a.get("refs") or []
        meta = a.get("refs_meta") or []
        if len(meta) != len(refs):
            nm = []
            old = {m.get("key"): m for m in meta if isinstance(m, dict)}
            for j, r in enumerate(refs):
                k = str(r).split("：")[0].split(":")[0].strip()
                note = str(r).split("：", 1)[1] if "：" in str(r) else str(r)
                base = old.get(k) or {}
                nm.append({"slot": j + 1, "key": k, "role": base.get("role", "other"),
                           "note": base.get("note") or note})
            a["refs_meta"] = nm
            stats["meta_fixed"] += 1

    # 5b) group 归一化：允许 `B-出仓`／`第一段` 这类文字分组。
    # 下游（体检、段种子、分段渲染）都按整数取，文字分组会在 int() 处炸，
    # 所以这里按首次出现顺序编成 1、2、3…，原标签存 group_label 不丢信息。
    _label2no = {}
    for a in acts:
        g = a.get("group")
        if isinstance(g, int) and not isinstance(g, bool):
            continue
        s = str(g).strip() if g not in (None, "") else ""
        if not s:
            continue
        if s.isdigit():
            a["group"] = int(s)
            continue
        if s not in _label2no:
            _label2no[s] = len(_label2no) + 1
            a["group_label"] = s
        a["group"] = _label2no[s]
    stats["group_fixed"] = len(_label2no)

    # 6) 资产元数据（没有就按文件生成）
    am = _amap_mut(data)
    for k, fn in assets.items():
        if k not in am:
            am[k] = {"name": os.path.splitext(str(fn))[0], "type": "other", "desc": ""}
    data["assets_meta"] = am

    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    meta["acts"] = len(acts)
    meta.setdefault("title", os.path.basename(root))
    data["meta"] = meta

    stats["images_in_assets"] = len(idx) // 2
    stats["copied_images"] = moved
    return data, stats


def _quick_report(data, root):
    """导入后的轻量体检（正式校验用技能里的 check_storyboard.py）"""
    acts = data.get("acts") or []
    from collections import Counter
    bodies = Counter()
    empty = 0
    ref_missing = 0
    for a in acts:
        p = a.get("prompt") or ""
        b = re.sub(r"^【[^】]*】", "", p)
        b = re.sub(r"（\d+s 段\d+）", "", b)
        b = re.sub(r"\s+", "", b)
        if b:
            bodies[b] += 1
        else:
            empty += 1
        for r in (a.get("refs") or []):
            k = str(r).split("：")[0]
            if "需补" in k:
                continue
            if k not in (data.get("assets") or {}):
                ref_missing += 1
    dup = [v for v in bodies.values() if v > 1]

    # 幕表结构体检：换包后最常见的坑是编号重复/跳号、段内幕数不一致
    nums = [int(a.get("no") or 0) for a in acts]
    no_dup = len(nums) - len(set(nums))
    srt = sorted(set(nums))
    no_gap = sum(1 for i in range(1, len(srt)) if srt[i] != srt[i - 1] + 1)
    from collections import Counter as _C
    gcnt = _C(str(a.get("group") or 0) for a in acts)
    segs = len(gcnt)
    mixed = sorted(set(gcnt.values()))
    return {"acts": len(acts), "assets": len(data.get("assets") or {}),
            "empty_prompts": empty, "duplicate_groups": len(dup),
            "duplicate_acts": sum(dup), "refs_missing": ref_missing,
            "segs": segs, "acts_per_seg": (mixed[0] if len(mixed) == 1 else 0),
            "seg_mixed": (len(mixed) > 1), "no_dup": no_dup, "no_gap": no_gap,
            "total_sec": round(sum(round(tc(a.get("end")) - tc(a.get("start")), 2)
                                   for a in acts), 1)}


@app.post("/api/import/zip")
async def api_import_zip(request: Request, name: str = "", sec: float = 8.0,
                         bind: bool = False):
    raw = await request.body()
    if not raw:
        return JSONResponse({"ok": False, "msg": "空文件"}, status_code=400)
    if len(raw) > ZIP_LIMIT:
        return JSONResponse({"ok": False, "msg": "zip 超过 2GB"}, status_code=400)

    tmp = tempfile.mkdtemp(prefix="oubu_zip_")
    zpath = os.path.join(tmp, "in.zip")
    with open(zpath, "wb") as f:
        f.write(raw)
    ext = os.path.join(tmp, "x")
    os.makedirs(ext, exist_ok=True)
    try:
        with zipfile.ZipFile(zpath) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = _zip_name(info)
                if rel.startswith("__MACOSX") or "/__MACOSX/" in rel:
                    continue
                dst = _safe_join(ext, rel)
                if not dst:
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with zf.open(info) as src, open(dst, "wb") as out:
                    shutil.copyfileobj(src, out)
    except zipfile.BadZipFile:
        shutil.rmtree(tmp, ignore_errors=True)
        return {"ok": False, "msg": "不是有效的 zip（或文件名编码损坏）"}
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return {"ok": False, "msg": "解包失败：%s" % e}

    # 单层目录折叠
    entries = [e for e in os.listdir(ext) if not e.startswith(".")]
    base = ext
    if len(entries) == 1 and os.path.isdir(os.path.join(ext, entries[0])):
        base = os.path.join(ext, entries[0])

    jpath, data = _pick_json(base)
    si_report = None
    if not data:
        # 没有分镜 JSON —— 说明这是「一堆图片 + 一段段提示词」，
        # 走极简导入：自动分幕、自动编号、自动排时间码，提示词原样落盘。
        pass

    stem_src = name or (os.path.basename(jpath) if jpath else os.path.basename(base))
    stem = os.path.splitext(stem_src)[0] or "导入分镜"
    stem = re.sub(r'[\\/:*?"<>|]+', "_", stem).strip()[:40] or "导入分镜"
    os.makedirs(WORKSPACE, exist_ok=True)
    dest = os.path.join(WORKSPACE, stem)
    n = 2
    while os.path.exists(dest):
        dest = os.path.join(WORKSPACE, "%s_%d" % (stem, n))
        n += 1

    if data:
        os.makedirs(dest, exist_ok=True)
        for e in os.listdir(base):
            s = os.path.join(base, e)
            d = os.path.join(dest, e)
            if os.path.isdir(s):
                shutil.copytree(s, d, dirs_exist_ok=True)
            else:
                shutil.copy2(s, d)
    else:
        try:
            si_report = _simple_import_mod().build(base, dest, sec=sec, title=stem,
                                                   force=True, bind=bind)
        except Exception as e:
            shutil.rmtree(tmp, ignore_errors=True)
            return {"ok": False, "msg": "极简导入失败：%s" % e}
        if not si_report.get("ok"):
            shutil.rmtree(tmp, ignore_errors=True)
            return {"ok": False, "msg": si_report.get("msg") or "没认出任何一幕，"
                    "目录里要有图片 + 提示词文本（子目录分幕或 01.png + 01.txt）"}

    jpath2, data = _pick_json(dest)
    if not data:
        return {"ok": False, "msg": "导入后找不到 JSON（目录：%s）" % dest}

    data, stats = _normalize_storyboard(data, dest)
    try:
        _write_json(jpath2, data)
    except Exception as e:
        return {"ok": False, "msg": "写入归一化 JSON 失败：%s" % e}

    old_root = STATE.get("root")
    STATE["root"] = dest
    _save_root()
    STATE["data"] = data
    STATE["name"] = os.path.basename(jpath2)
    STATE["path"] = jpath2
    _on_episode_switch(old_root, dest, data)

    rep = _quick_report(data, dest)
    shutil.rmtree(tmp, ignore_errors=True)
    msg = "已导入 %d 幕 / %d 张资产" % (rep["acts"], rep["assets"])
    if si_report:
        msg = "极简导入：%d 幕 / %d 张图（%s 模式，提示词原样）" % (
            si_report["acts"], si_report["assets"], si_report["mode"])
    return {"ok": True, "msg": msg,
            "root": dest, "file": os.path.basename(jpath2), "stats": stats, "report": rep,
            "simple": si_report, "storyboard": summarize(data)}


class ImportDirReq(BaseModel):
    src: str = ""
    out: str = ""
    sec: float = 8.0
    title: str = ""
    bind: bool = False
    dry: bool = False
    force: bool = False


@app.post("/api/import/dir")
def api_import_dir(req: ImportDirReq):
    """📥 直接吃本地文件夹：图片 + 提示词 → 标准分镜包（不动提示词原文）。

    src 既是原剧集目录（已含分镜 JSON）也无所谓——那种情况直接切过去。
    dry=true 只扫描报告，不写任何文件。
    """
    src = (req.src or "").strip().strip('"').strip("'")
    if not src or not os.path.exists(src):
        return {"ok": False, "msg": "路径不存在：%s" % (src or "（空）")}

    # 已经是标准包 → 直接切剧集，不重新导入
    if os.path.isdir(src) and not req.dry and not req.force:
        jp, jd = _pick_json(src)
        if jd:
            old_root = STATE.get("root")
            STATE["root"], STATE["data"] = src, jd
            STATE["name"], STATE["path"] = os.path.basename(jp), jp
            _save_root()
            _on_episode_switch(old_root, src, jd)
            return {"ok": True, "msg": "已是标准包，直接载入 %d 幕" % len(jd.get("acts") or []),
                    "root": src, "file": os.path.basename(jp), "already": True,
                    "storyboard": summarize(jd)}

    title = (req.title or "").strip() or os.path.basename(os.path.normpath(src))
    dest = (req.out or "").strip().strip('"')
    if not dest:
        base = re.sub(r'[\\/:*?"<>|]+', "_", title).strip()[:40] or "导入分镜"
        os.makedirs(WORKSPACE, exist_ok=True)
        dest = os.path.join(WORKSPACE, base)
        n = 2
        while os.path.exists(dest) and not req.force:
            dest = os.path.join(WORKSPACE, "%s_%d" % (base, n))
            n += 1

    try:
        r = _simple_import_mod().build(src, dest, sec=req.sec, title=title,
                                       dry=req.dry, force=req.force, bind=req.bind)
    except Exception as e:
        return {"ok": False, "msg": "导入失败：%s" % e}
    if not r.get("ok"):
        return {"ok": False, "msg": r.get("msg") or "没认出任何一幕"}

    if req.dry:
        return {"ok": True, "dry": True, "simple": r,
                "msg": "识别到 %d 幕 / %d 张图，共 %.1fs" % (r["acts"], r["assets"], r["total_sec"])}

    jp, jd = _pick_json(dest)
    if not jd:
        return {"ok": False, "msg": "导入后找不到 JSON：%s" % dest}
    old_root = STATE.get("root")
    STATE["root"], STATE["data"] = dest, jd
    STATE["name"], STATE["path"] = os.path.basename(jp), jp
    _save_root()
    _on_episode_switch(old_root, dest, jd)
    return {"ok": True, "msg": "已导入 %d 幕 / %d 张图" % (r["acts"], r["assets"]),
            "root": dest, "file": os.path.basename(jp), "simple": r,
            "storyboard": summarize(jd)}


@app.post("/api/comfy/probe")
def api_probe(req: ProbeReq):
    try:
        p = int(str(req.port).strip() or "8188")
    except Exception:
        return {"ok": False, "msg": "端口不合法"}
    info, err = None, None
    try:
        info = ca.probe_comfy_backend(p)
    except Exception as e:
        err = str(e)
    if err:
        return {"ok": False, "msg": "ComfyUI 127.0.0.1:%s 不通（%s）" % (p, err)}
    return {"ok": True, "msg": "ComfyUI 127.0.0.1:%s：%s" % (p, str(info)[:160])}


@app.get("/api/log")
def api_log():
    return {"lines": log_tail(60)}


# ---------------- 分镜编辑（写回 JSON） ----------------
class ActEditReq(BaseModel):
    title: str | None = None
    prompt: str | None = None
    dialogue: list | None = None
    duration: float | None = None
    shots: list | None = None
    refs: list | None = None


class TrashRestoreReq(BaseModel):
    no: int


def _fmt_tc(sec):
    sec = max(0.0, float(sec))
    m = int(sec // 60)
    return "%02d:%06.3f" % (m, sec - m * 60)


def _ensure_loaded():
    if not STATE["data"]:
        data, name, path = load_storyboard(STATE["root"])
        if data:
            STATE["data"], STATE["name"], STATE["path"] = data, name, path
    return STATE["data"]


def _find_act(no):
    _ensure_loaded()
    for a in (STATE["data"] or {}).get("acts") or []:
        if int(a.get("no") or -1) == int(no):
            return a
    return None


def _act_refmap(act):
    """一幕的「槽位 → 图片 → 提示词引用」对照表（复用 tools/check_package 的实现）。

    返回 [{slot, key, asset_no, file, usage, role, direct, subjects, desc, shots, single}]
    任一步出错都退化成空表，绝不影响渲染主流程。
    """
    try:
        from check_package import _ref_map
        data = STATE.get("data") or {}
        assets = data.get("assets") if isinstance(data.get("assets"), dict) else {}
        return _ref_map(act, act.get("prompt") or "", assets)
    except Exception:
        return []


def _refmap_lines(act):
    """把对照表渲染成几行日志文本，写进渲染日志供人工核对。"""
    rows = _act_refmap(act)
    if not rows:
        return []
    out = ["  ── 图↔词对照（槽位=refs 顺序，上限 9）──"]
    for r in rows:
        flag = "✅" if (r.get("direct") or r.get("subjects")) else "❌未引用"
        subj = "".join("<S%d>" % s for s in (r.get("subjects") or [])) or "—"
        where = ("Shot " + ",".join(str(x) for x in r["shots"])) if r.get("shots") \
            else ("单镜头" if r.get("single") else "—")
        out.append("   %s 槽%d %s → %s [%s] %s %s"
                   % (flag, r["slot"], r["key"], r.get("file") or "?",
                      r.get("role") or "—", subj, where))
        if r.get("usage"):
            out.append("        refs用途  ：%s" % r["usage"][:52])
        if r.get("desc"):
            out.append("        提示词描述：%s" % r["desc"][:52])
    return out


def _backup_json(path):
    try:
        bk = os.path.join(os.path.dirname(path), "backups")
        os.makedirs(bk, exist_ok=True)
        stem = os.path.splitext(os.path.basename(path))[0]
        stamp = time.strftime("%Y%m%d_%H%M%S") + "_%03d" % (int(time.time() * 1000) % 1000)
        dst = os.path.join(bk, "%s.bak_%s.json" % (stem, stamp))
        with open(path, "rb") as f, open(dst, "wb") as g:
            g.write(f.read())
        olds = sorted([os.path.join(bk, f) for f in os.listdir(bk) if f.endswith(".json")],
                      key=os.path.getmtime)
        for extra in olds[:-8]:
            try:
                os.remove(extra)
            except Exception:
                pass
        return dst
    except Exception as e:
        print("[warn] 备份失败:", e)
        return None


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


@app.get("/api/act/{no}")
def api_act_get(no: int):
    a = _find_act(no)
    if not a:
        return JSONResponse({"ok": False, "msg": "找不到这一幕"}, status_code=404)
    return {"ok": True, "act": a, "file": STATE.get("name"),
            "refmap": _act_refmap(a),
            "writable": str(STATE.get("path", "")).lower().endswith(".json")}


@app.post("/api/act/{no}")
def api_act_save(no: int, req: ActEditReq):
    a = _find_act(no)
    if not a:
        return {"ok": False, "msg": "找不到这一幕"}
    if RENDER["running"]:
        return {"ok": False, "msg": "渲染进行中，暂不能改分镜"}
    path = STATE.get("path") or ""
    if not path.lower().endswith(".json"):
        return {"ok": False, "msg": "当前分镜来自 HTML，写回需要先有同名 JSON"}
    if (os.sep + "backups" + os.sep) in path.lower():
        return {"ok": False, "msg": "当前绑定的是备份副本，请切回正式分镜再改"}

    if req.title is not None:
        a["title"] = req.title.strip()
    if req.prompt is not None:
        a["prompt"] = req.prompt.strip()
    if req.dialogue is not None:
        old = a.get("dialogue") or []
        new = []
        for i, x in enumerate(req.dialogue):
            if isinstance(x, dict):
                sp = str(x.get("speaker") or "").strip()
                tx = str(x.get("text") or "").strip()
                st = str(x.get("start") or "").strip()
            else:
                raw = str(x).strip()
                sp, tx = "", raw
                for sep in ("：", ":"):
                    if sep in raw:
                        head, tail = raw.split(sep, 1)
                        if len(head) <= 12 and tail.strip():
                            sp, tx = head.strip(), tail.strip()
                        break
                st = ""
            if not (sp or tx):
                continue
            if not st:
                prev = old[i] if i < len(old) else {}
                st = str(prev.get("start") or "") if isinstance(prev, dict) else ""
            item = {"text": tx}
            if sp:
                item["speaker"] = sp
            if st:
                item["start"] = st
            new.append(item)
        a["dialogue"] = new
        # 同步回 prompt 里的 <d>：配音台读的是 <d>，不同步就会「改了台词配音还是旧的」
        _dub_sync_tags(a)
    if req.shots is not None:
        shots = []
        for i, sh in enumerate(req.shots):
            if not isinstance(sh, dict):
                continue
            oldsh = (a.get("shots") or [{}])[i] if i < len(a.get("shots") or []) else {}
            shots.append({
                "no": oldsh.get("no", i + 1),
                "start": sh.get("start", oldsh.get("start", "00:00.000")),
                "end": sh.get("end", oldsh.get("end", "00:05.000")),
                "size": sh.get("size", oldsh.get("size", "MS")),
                "angle": sh.get("angle", oldsh.get("angle", "eye-level")),
                "move": sh.get("move", oldsh.get("move", "handheld")),
            })
        if shots:
            a["shots"] = shots
    if req.refs is not None:
        a["refs"] = [str(x).strip() for x in req.refs if str(x).strip()]
        om = {m.get("key"): m for m in (a.get("refs_meta") or []) if isinstance(m, dict)}
        ameta = _amap(STATE.get("data") or {})
        nm = []
        for i, r in enumerate(a["refs"]):
            key = str(r).split("：")[0].split(":")[0].strip()
            note = str(r).split("：", 1)[1] if "：" in str(r) else str(r)
            base = om.get(key) or {}
            # 新加的槽（如本机上传的图）原本没有 role，直接落 "other" 会让
            # _scene_keys / _lead_name 认不出场景和角色 —— 退回 assets_meta 的 type
            role = base.get("role") or str((ameta.get(key) or {}).get("type") or "other")
            nm.append({"slot": i + 1, "key": key, "role": role, "note": note})
        a["refs_meta"] = nm
    if req.duration is not None and req.duration > 0:
        start = tc(a.get("start"))
        a["start"] = _fmt_tc(start)
        a["end"] = _fmt_tc(start + float(req.duration))

    try:
        bk = _backup_json(path)
        _write_json(path, STATE["data"])
    except Exception as e:
        return {"ok": False, "msg": "写盘失败：%s" % e}
    return {"ok": True, "msg": "已保存%s" % ("（备份 " + os.path.basename(bk) + "）" if bk else ""),
            "act": a, "digest": prompt_digest(a.get("prompt") or "")}


class StyleChangeReq(BaseModel):
    style: str = ""
    scope: str = "all"   # all=meta+每幕画面基调 / meta=只改元信息 / acts=只改每幕画面基调


@app.post("/api/style/change")
def api_style_change(req: StyleChangeReq):
    """批量换画风：改 meta.style 并把每幕 prompt 首行「画面基调：X，…」的 X 换成新画风。
    场景/光色/镜头等其余描述不动。自动备份原 JSON。"""
    new = str(req.style or "").strip()
    if not new:
        return {"ok": False, "msg": "画风不能为空"}
    if RENDER["running"]:
        return {"ok": False, "msg": "渲染进行中，先停渲染再换画风"}
    path = STATE.get("path") or ""
    data = STATE.get("data")
    if not path.lower().endswith(".json") or not isinstance(data, dict):
        return {"ok": False, "msg": "当前分镜不是可写的 JSON"}
    if (os.sep + "backups" + os.sep) in path.lower():
        return {"ok": False, "msg": "当前绑定的是备份副本，请切回正式分镜再改"}
    scope = req.scope if req.scope in ("all", "meta", "acts") else "all"
    changed_acts = 0
    old_style = str((data.get("meta") or {}).get("style") or "")
    if scope in ("all", "meta"):
        meta = data.setdefault("meta", {})
        if not isinstance(meta, dict):
            meta = data["meta"] = {}
        meta["style"] = new
    if scope in ("all", "acts"):
        HEAD = "画面基调："
        for a in (data.get("acts") or []):
            p = a.get("prompt") or ""
            if not p.startswith(HEAD):
                continue
            rest = p[len(HEAD):]
            # 换掉画面基调里第一个逗号/换行前的底色词，保留后面的光色/质感描述
            cut = len(rest)
            for sep in ("，", ",", "\n"):
                idx = rest.find(sep)
                if idx >= 0:
                    cut = min(cut, idx)
            a["prompt"] = HEAD + new + rest[cut:]
            changed_acts += 1
    try:
        bk = _backup_json(path)
        _write_json(path, data)
    except Exception as e:
        return {"ok": False, "msg": "写盘失败：%s" % e}
    return {"ok": True, "style": new, "old_style": old_style, "acts_changed": changed_acts,
            "msg": "已换画风为「%s」：元信息%s，%d 幕画面基调已更新%s"
                   % (new, "已改" if scope in ("all", "meta") else "未动", changed_acts,
                      "（备份 " + os.path.basename(bk) + "）" if bk else "")}


def _trash_path():
    return os.path.join(STATE.get("root") or DEFAULT_ROOT, "trash.json")


def _load_trash():
    try:
        return json.load(open(_trash_path(), encoding="utf-8"))
    except Exception:
        return []


def _save_trash(items):
    p = _trash_path()
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


@app.get("/api/trash")
def api_trash():
    items = _load_trash()
    out = [{"no": x.get("act", {}).get("no"), "title": x.get("act", {}).get("title"),
            "at": x.get("at"), "index": x.get("index")} for x in items]
    return {"ok": True, "items": out[::-1], "count": len(out)}


@app.post("/api/trash/restore")
def api_trash_restore(req: TrashRestoreReq):
    if RENDER["running"]:
        return {"ok": False, "msg": "渲染进行中，暂不能改分镜"}
    _ensure_loaded()
    path = STATE.get("path") or ""
    if not path.lower().endswith(".json"):
        return {"ok": False, "msg": "当前分镜来自 HTML，无法写回"}
    items = _load_trash()
    hit = None
    for i in range(len(items) - 1, -1, -1):
        if int(items[i].get("act", {}).get("no") or -1) == int(req.no):
            hit = items.pop(i)
            break
    if not hit:
        return {"ok": False, "msg": "回收站里没有 ACT-%02d" % req.no}
    acts = STATE["data"].setdefault("acts", [])
    idx = max(0, min(int(hit.get("index") or len(acts)), len(acts)))
    acts.insert(idx, hit["act"])
    try:
        _backup_json(path)
        _write_json(path, STATE["data"])
        _save_trash(items)
    except Exception as e:
        return {"ok": False, "msg": "恢复失败：%s" % e}
    return {"ok": True, "msg": "已恢复 ACT-%02d 到第 %d 位" % (req.no, idx + 1),
            "storyboard": summarize(STATE["data"])}


@app.delete("/api/act/{no}")
def api_act_delete(no: int):
    """从分镜 JSON 移除该幕（自动备份；其余幕编号不变）"""
    if RENDER["running"]:
        return {"ok": False, "msg": "渲染进行中，暂不能删幕"}
    _ensure_loaded()
    path = STATE.get("path") or ""
    if not path.lower().endswith(".json"):
        return {"ok": False, "msg": "当前分镜来自 HTML，删除需要先有同名 JSON"}
    acts = (STATE["data"] or {}).get("acts") or []
    idx = next((i for i, a in enumerate(acts) if int(a.get("no") or -1) == int(no)), None)
    if idx is None:
        return {"ok": False, "msg": "找不到这一幕"}
    try:
        removed = acts.pop(idx)
        try:
            t = _load_trash()
            t.append({"act": removed, "index": idx, "at": time.strftime("%Y-%m-%d %H:%M:%S")})
            _save_trash(t[-50:])
        except Exception:
            pass
        bk = _backup_json(path)
        _write_json(path, STATE["data"])
    except Exception as e:
        return {"ok": False, "msg": "删除失败：%s" % e}
    return {"ok": True, "msg": "已移除 ACT-%02d（备份 %s）" % (no, os.path.basename(bk) if bk else "无"),
            "removed": removed.get("title"), "left": len(acts)}


# ---------------- 出图引擎：本地 ComfyUI / 在线 API ----------------
GEN_SETTINGS_PATH = os.path.join(HERE, "config", "gen_settings.json")


def _gen_settings():
    d = {"engine": "local", "provider": "dashscope", "keys": {}}
    try:
        if os.path.isfile(GEN_SETTINGS_PATH):
            with open(GEN_SETTINGS_PATH, encoding="utf-8") as f:
                d.update(json.load(f) or {})
    except Exception:
        pass
    return d


def _save_gen_settings(patch):
    cur = _gen_settings()
    for k, v in (patch or {}).items():
        if v not in (None, ""):
            cur[k] = v
    try:
        os.makedirs(os.path.dirname(GEN_SETTINGS_PATH), exist_ok=True)
        with open(GEN_SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=1)
    except Exception as e:
        return None, str(e)
    return cur, None


def _provider_keys_local():
    """从原版 provider_keys.json 预取各厂商 key（本地已存，免重复填）"""
    out = {}
    p = os.path.join(os.environ.get("LOCALAPPDATA", ""), "欧布布漫剧", "provider_keys.json")
    try:
        d = json.load(open(p, encoding="utf-8"))
        for k, v in d.items():
            if isinstance(v, str) and len(v) > 12 and k in ("dashscope", "zhipu"):
                out[k] = v
    except Exception:
        pass
    return out


@app.get("/api/gen/settings")
def api_gen_settings_get():
    s = _gen_settings()
    keys = dict(s.get("keys") or {})
    for k, v in _provider_keys_local().items():
        keys.setdefault(k, v)
    s["keys"] = keys
    return {"ok": True, "settings": s}


class GenSettingsReq(BaseModel):
    engine: str = "local"
    provider: str = "dashscope"
    keys: dict = {}


@app.post("/api/gen/settings")
def api_gen_settings_post(req: GenSettingsReq):
    cur, err = _save_gen_settings({
        "engine": req.engine if req.engine in ("local", "online") else "local",
        "provider": req.provider if req.provider in ("dashscope", "zhipu", "custom") else "dashscope",
        "keys": {k: str(v) for k, v in (req.keys or {}).items() if v},
    })
    if err:
        return {"ok": False, "msg": "保存失败：%s" % err}
    return {"ok": True, "settings": cur, "msg": "已保存出图引擎设置"}


# ---------------- RunningHub 云端渲染（本地回环代理 → RH 任务 API） ----------------
RH_DEFAULT_BASE = "https://www.runninghub.cn"


def _rh_cfg():
    """RunningHub 配置。存在 config/gen_settings.json 里，跟出图引擎同处。"""
    d = {"api_key": "", "workflow_id": "", "base": RH_DEFAULT_BASE,
         "instance": "", "poll": 3}
    try:
        s = _gen_settings()
        d.update(s.get("runninghub") or {})
    except Exception:
        pass
    if not d.get("base"):
        d["base"] = RH_DEFAULT_BASE
    return d


def _save_rh_cfg(patch):
    s = _gen_settings()
    cur = dict(s.get("runninghub") or {})
    for k, v in (patch or {}).items():
        if v is None:
            continue
        if isinstance(v, str):
            v = v.strip()
        cur[k] = v
    s["runninghub"] = cur
    try:
        os.makedirs(os.path.dirname(GEN_SETTINGS_PATH), exist_ok=True)
        with open(GEN_SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=1)
    except Exception as e:
        return None, str(e)
    return _rh_cfg(), None


def _rhtv_cfg():
    """rhTV 画布通道配置（登录 JWT + 画布 ID）。存在 config/gen_settings.json 的 rhtv 段。"""
    d = {"jwt": "", "canvas_id": "", "base": RH_DEFAULT_BASE, "resolution": "768p", "seconds": 5}
    try:
        s = _gen_settings()
        d.update(s.get("rhtv") or {})
    except Exception:
        pass
    if not d.get("base"):
        d["base"] = RH_DEFAULT_BASE
    if d.get("resolution") not in ("480p", "768p", "1080p"):
        d["resolution"] = "768p"
    return d


def _save_rhtv_cfg(patch):
    s = _gen_settings()
    cur = dict(s.get("rhtv") or {})
    for k, v in (patch or {}).items():
        if v is None:
            continue
        if isinstance(v, str):
            v = v.strip()
        # JWT 空值视为「不修改」，避免前端打码值回写
        if k == "jwt" and not v:
            continue
        cur[k] = v
    s["rhtv"] = cur
    try:
        os.makedirs(os.path.dirname(GEN_SETTINGS_PATH), exist_ok=True)
        with open(GEN_SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=1)
    except Exception as e:
        return None, str(e)
    return _rhtv_cfg(), None


_BACKENDS = ("local", "runninghub", "custom", "rhtv", "autodl", "tela")


def _render_backend():
    try:
        b = (_gen_settings() or {}).get("render_backend") or "local"
    except Exception:
        b = "local"
    return b if b in _BACKENDS else "local"


def _set_render_backend(name):
    s = _gen_settings()
    s["render_backend"] = name if name in _BACKENDS else "local"
    try:
        os.makedirs(os.path.dirname(GEN_SETTINGS_PATH), exist_ok=True)
        with open(GEN_SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=1)
        return True, ""
    except Exception as e:
        return False, str(e)


def _rh_log(msg):
    RENDER["messages"].append(msg)


@app.get("/api/engine/rh")
def api_rh_get():
    cfg = _rh_cfg()
    key = cfg.get("api_key") or ""
    out = dict(cfg)
    out["api_key_masked"] = ("%s****%s" % (key[:4], key[-4:])) if len(key) > 12 else ("" if not key else "已填")
    p = rh_bridge.current()
    return {"ok": True, "backend": _render_backend(), "settings": out,
            "proxy": {"alive": bool(p and p.alive()), "port": getattr(p, "port", 0),
                      "last_error": getattr(p, "last_error", "")}}


class RHCfgReq(BaseModel):
    api_key: str = ""
    workflow_id: str = ""
    base: str = ""
    instance: str = ""
    poll: int = 3
    backend: str = ""


@app.post("/api/engine/rh")
def api_rh_post(req: RHCfgReq):
    cfg, err = _save_rh_cfg({"api_key": req.api_key, "workflow_id": req.workflow_id,
                             "base": req.base or RH_DEFAULT_BASE,
                             "instance": req.instance, "poll": max(1, int(req.poll or 3))})
    if err:
        return {"ok": False, "msg": "保存失败：%s" % err}
    if req.backend in ("local", "runninghub", "custom", "rhtv"):
        ok, e2 = _set_render_backend(req.backend)
        if not ok:
            return {"ok": False, "msg": "保存渲染后端失败：%s" % e2}
    return {"ok": True, "settings": cfg, "backend": _render_backend(),
            "msg": "已保存云端渲染设置"}


@app.post("/api/engine/rh/test")
def api_rh_test(req: dict):
    """真传一张 1x1 PNG：一次验证 Key、网络、上传权限。"""
    cfg = _rh_cfg()
    if req.get("api_key"):
        cfg["api_key"] = str(req["api_key"]).strip()
    if req.get("base"):
        cfg["base"] = str(req["base"]).strip()
    if req.get("workflow_id"):
        cfg["workflow_id"] = str(req["workflow_id"]).strip()
    r = rh_bridge.test_connection(cfg)
    return r


# ---------------- AutoDL 云显卡（SSH 隧道直连 ComfyUI） ----------------
# 与 RunningHub / rhTV 的区别：那两个是任务 API，必须把 ComfyUI 协议翻译成平台接口；
# AutoDL 实例上跑的是真 ComfyUI，所以这里只要一条 ssh -L 隧道，把远端端口搬到本地，
# 渲染管线照旧打 127.0.0.1:<隧道端口> —— 首帧锚定、LoRA 注入、种子钩子全部原样生效。
AUTODL_PATH = os.path.join(HERE, "config", "autodl.json")
_AUTODL_CACHE = [0.0, None]
AUTODL_DEFAULT = {
    "host": "",            # 实例登录地址，如 connect.westc.seetacloud.com
    "ssh_port": 22,        # AutoDL 控制台登录指令里 -p 后面那个端口
    "user": "root",
    "key_path": "",        # 私钥路径；空 = ssh 自己找默认密钥
    "remote_port": 6006,   # 实例里 ComfyUI 监听的端口（AutoDL 容器对外只开 6006）
    "local_port": 8189,    # 本地隧道端口，故意避开本机 ComfyUI 的 8188
    "extra": "",           # 附加 ssh 参数，一般留空
    "auto_start": True,    # 切到 AutoDL 后端时自动拉起隧道
    # 云端出片落地到本机哪个目录（空 = paths.json 的 cloud_out_dir / 盘根「云端出片」）
    "out_dir": "",
    # 出片后自动清掉实例上的 output（云端数据盘小，一条 5 秒片子 10~30MB，攒几十幕就满）
    "clean_output": False,
    # 实例里 ComfyUI 的安装目录，清理 output 就在它下面动手
    "remote_dir": "/root/autodl-tmp/ComfyUI",
}


def _autodl_cfg():
    """按 mtime 缓存读 config/autodl.json，改完刷新页面即生效。"""
    try:
        mt = os.path.getmtime(AUTODL_PATH)
    except OSError:
        return dict(AUTODL_DEFAULT)
    if _AUTODL_CACHE[1] is not None and _AUTODL_CACHE[0] == mt:
        return _AUTODL_CACHE[1]
    cfg = dict(AUTODL_DEFAULT)
    try:
        with open(AUTODL_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f) or {})
    except Exception:
        pass
    _AUTODL_CACHE[0], _AUTODL_CACHE[1] = mt, cfg
    return cfg


def _save_autodl_cfg(d):
    cfg = dict(AUTODL_DEFAULT)
    cfg.update(_autodl_cfg())
    for k in ("host", "user", "key_path", "extra", "out_dir", "remote_dir"):
        if k in (d or {}):
            # remote_dir 留空 = 沿用旧值（老页面不会带这个字段，别把默认路径冲掉）
            if k == "remote_dir" and not str(d[k] or "").strip():
                continue
            cfg[k] = str(d[k] or "").strip()
    for k in ("ssh_port", "remote_port", "local_port"):
        if k in (d or {}):
            try:
                cfg[k] = int(d[k])
            except Exception:
                pass
    for k in ("auto_start", "clean_output"):
        if k in (d or {}):
            cfg[k] = bool(d[k])
    if not (1 <= int(cfg.get("ssh_port") or 22) <= 65535):
        return None, "SSH 端口不合法"
    if not (1 <= int(cfg.get("remote_port") or 6006) <= 65535):
        return None, "远端 ComfyUI 端口不合法"
    if not (1 <= int(cfg.get("local_port") or 8189) <= 65535):
        return None, "本地隧道端口不合法"
    if int(cfg["local_port"]) in (7879, 8188):
        return None, "本地隧道端口不能用 7879（工作台）或 8188（本机 ComfyUI）"
    try:
        with open(AUTODL_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
    except Exception as e:
        return None, str(e)
    _AUTODL_CACHE[0], _AUTODL_CACHE[1] = 0.0, None
    return _autodl_cfg(), None


def _autodl_want():
    """自检时要比对的模型名：取渲染默认值 + 三链 LoRA。

    2026-11-23：以前读的是旧单条写的顶层 `file`，换成 chains 之后那里永远是空，
    云端自检根本不核对 LoRA —— 少一条也是「模型齐备」。改成读 loras 数组。
    """
    try:
        rd = _render_defaults() if callable(globals().get("_render_defaults")) else {}
    except Exception:
        rd = {}
    try:
        with open(os.path.join(HERE, "config", "render_defaults.json"), encoding="utf-8") as f:
            rd = json.load(f) or {}
    except Exception:
        rd = {}
    loras = []
    try:
        cfg = _lora_cfg()
        if cfg.get("enabled", True):
            loras = [str(it.get("file") or "") for it in _norm_loras(cfg) if it.get("enabled")]
    except Exception:
        loras = []
    return {"unet": [rd.get("unet1") or ""], "clip": [rd.get("clip") or ""],
            "lora": [x for x in loras if x], "vae": []}


class AutoDLCfgReq(BaseModel):
    host: str = ""
    ssh_port: int = 22
    user: str = "root"
    key_path: str = ""
    remote_port: int = 6006
    local_port: int = 8189
    extra: str = ""
    auto_start: bool = True
    out_dir: str = ""            # 空 = 用 paths.json 的 cloud_out_dir
    clean_output: bool = False   # 出片后自动清云端 output
    remote_dir: str = ""         # 实例里 ComfyUI 目录；空 = 沿用配置里的值
    backend: str = ""


@app.get("/api/engine/autodl")
def api_autodl_get():
    cfg = _autodl_cfg()
    t = autodl_bridge.current()
    return {"ok": True, "backend": _render_backend(), "settings": cfg,
            "tunnel": {"alive": bool(t and t.alive()), "port": getattr(t, "port", 0),
                       "last_error": getattr(t, "last_error", ""),
                       "host": getattr(t, "host", ""),
                       "since": getattr(t, "started", 0)},
            "out_dir": _out_root(),          # 这次出片会落到哪个本地目录
            "ssh": autodl_bridge._ssh_exe(),
            "pubkey": autodl_bridge.pubkey_text()}


@app.post("/api/engine/autodl")
def api_autodl_post(req: AutoDLCfgReq):
    cfg, err = _save_autodl_cfg(req.dict())
    if err:
        return {"ok": False, "msg": "保存失败：%s" % err}
    if req.backend in _BACKENDS:
        ok, e2 = _set_render_backend(req.backend)
        if not ok:
            return {"ok": False, "msg": "保存渲染后端失败：%s" % e2}
    return {"ok": True, "settings": cfg, "backend": _render_backend(),
            "msg": "已保存 AutoDL 设置"}


@app.post("/api/engine/autodl/start")
def api_autodl_start():
    cfg = _autodl_cfg()
    if not (cfg.get("host") or "").strip():
        return {"ok": False, "msg": "先填实例登录地址（AutoDL 控制台 → 登录指令里的 host）"}
    try:
        t = autodl_bridge.shared(cfg, log=lambda m: None)
    except Exception as e:
        return {"ok": False, "msg": str(e)}
    return {"ok": True, "port": t.port, "msg": "隧道已建立：127.0.0.1:%d" % t.port}


@app.post("/api/engine/autodl/stop")
def api_autodl_stop():
    autodl_bridge.stop()
    return {"ok": True, "msg": "隧道已关闭"}


@app.post("/api/engine/autodl/probe")
def api_autodl_probe(req: dict = None):
    """环境自检：ComfyUI 版本/显卡/缺哪些节点/缺哪些模型。"""
    try:
        r = autodl_bridge.probe(want=_autodl_want())
    except Exception as e:
        return {"ok": False, "problems": ["自检异常：%s" % e]}
    return r


@app.post("/api/engine/autodl/keygen")
def api_autodl_keygen():
    """没密钥时一键生成 ed25519，公钥直接贴到 AutoDL 控制台。

    生成后顺手把私钥路径写进配置 —— 否则用户还得自己抄一遍路径，
    而这恰恰是最容易填错（反斜杠/引号）的一格。
    """
    try:
        r = autodl_bridge.keygen(os.path.join(HERE, "config", "autodl_key"))
    except Exception as e:
        return {"ok": False, "msg": "生成失败：%s" % e}
    try:
        if r.get("key_path"):
            _save_autodl_cfg({"key_path": r["key_path"]})
    except Exception:
        pass
    return r


def _autodl_clean_output():
    """出片后清理实例上的 output（开关 = config/autodl.json 的 clean_output）。

    为什么需要：云端数据盘默认只有 30~50G，模型占掉 40G 后就剩个零头；一条 5 秒片子
    10~30MB，整季几十幕再加上 ComfyUI 自己的临时图，几天就把盘写满，之后的表现是
    「渲染到一半忽然连不上」或「保存失败」，比一开始就报错更难查。
    只删媒文件（mp4/webp/png/gif），不动目录结构、不碰 input/models。
    """
    try:
        if _render_backend() != "autodl":
            return
        cfg = _autodl_cfg()
        if not cfg.get("clean_output"):
            return
    except Exception:
        return

    def _go():
        try:
            r = autodl_bridge.clean_output(cfg)
        except Exception as e:
            r = {"ok": False, "msg": "%s: %s" % (type(e).__name__, e)}
        if r.get("ok"):
            RENDER["messages"].append("🧹 云端 output 已清理%s"
                                      % (("（%s）" % r["detail"]) if r.get("detail") else ""))
        else:
            RENDER["messages"].append("⚠️ 云端 output 清理失败：%s" % (r.get("msg") or "未知原因"))

    threading.Thread(target=_go, daemon=True).start()


@app.post("/api/engine/autodl/clean")
def api_autodl_clean():
    """手动清一次实例上的 output（不想每次自动清，就攒几条自己点一下）。"""
    cfg = _autodl_cfg()
    if not (cfg.get("host") or "").strip():
        return {"ok": False, "msg": "还没填实例地址"}
    try:
        r = autodl_bridge.clean_output(cfg)
    except Exception as e:
        return {"ok": False, "msg": "%s: %s" % (type(e).__name__, e)}
    return r


@app.post("/api/engine/autodl/boot")
def api_autodl_boot():
    """在实例上拉起 ComfyUI（等价于在 JupyterLab 终端跑 restart_comfy.sh）。"""
    cfg = _autodl_cfg()
    if not (cfg.get("host") or "").strip():
        return {"ok": False, "msg": "还没填实例地址"}
    try:
        return autodl_bridge.boot_comfy(cfg)
    except Exception as e:
        return {"ok": False, "msg": "%s: %s" % (type(e).__name__, e)}


# ---------------- 自定义接口调用（🔌 接口配置） ----------------
@app.get("/api/custom/list")
def api_custom_list():
    items = custom_api.load_items()
    counts = {}
    for k in custom_api.KINDS:
        counts[k] = sum(1 for x in items if x.get("kind") == k and x.get("enabled", True))
    return {"ok": True, "items": custom_api.mask(items), "counts": counts,
            "templates": [{"key": t["key"], "name": t["name"],
                           "kind": t["item"].get("kind", "image"),
                           "desc": ((t.get("note") or "").split("\n")[0] or "").strip()[:70]}
                          for t in custom_api.TEMPLATES],
            "bound": {"image": (_gen_settings().get("custom_image_id") or ""),
                      "edit": (_gen_settings().get("custom_edit_id") or ""),
                      "video": (_gen_settings().get("custom_video_id") or "")}}


@app.get("/api/custom/template")
def api_custom_template(key: str = ""):
    for t in custom_api.TEMPLATES:
        if t["key"] == key:
            it = custom_api.normalize(t["item"])
            it["id"] = ""
            return {"ok": True, "item": it, "note": t.get("note") or ""}
    return {"ok": False, "msg": "没有这个模板"}


@app.post("/api/custom/save")
def api_custom_save(req: dict):
    it = dict(req.get("item") or req)
    # 前端不回传明文 Key（列表里是打码的），空值视为"不改"
    if not ((it.get("auth") or {}).get("key") or "").strip() and it.get("id"):
        old = custom_api.get_item(it["id"])
        if old:
            it["auth"] = dict(it.get("auth") or {})
            it["auth"]["key"] = (old.get("auth") or {}).get("key") or ""
    try:
        saved = custom_api.upsert(it)
    except Exception as e:
        return {"ok": False, "msg": "保存失败：%s" % e}
    return {"ok": True, "item": custom_api.mask([saved])[0], "msg": "已保存"}


@app.post("/api/custom/delete")
def api_custom_delete(req: dict):
    iid = (req or {}).get("id") or ""
    if not iid:
        return {"ok": False, "msg": "缺少 id"}
    custom_api.remove(iid)
    return {"ok": True, "msg": "已删除"}


def _custom_paths(req):
    """试调用用哪几张图：优先指定，其次当前剧集第一张资产"""
    out = []
    for x in (req.get("images") or []):
        x = str(x)
        if os.path.isfile(x):
            out.append(x)
            continue
        p = _asset_map().get(x) or _asset_map().get(os.path.splitext(os.path.basename(x))[0])
        if p and os.path.isfile(p):
            out.append(p)
    if not out and req.get("use_asset", True):
        am = _asset_map()
        for p in am.values():
            if p and os.path.isfile(p):
                out.append(p)
                break
    return out


@app.post("/api/custom/test")
def api_custom_test(req: dict):
    """真调一次接口，把每一步都摊开给人看（不写业务数据，只回结果）"""
    raw_item = dict(req.get("item") or {})
    if not ((raw_item.get("auth") or {}).get("key") or "").strip() and raw_item.get("id"):
        old = custom_api.get_item(raw_item["id"])
        if old:
            raw_item["auth"] = dict(raw_item.get("auth") or {})
            raw_item["auth"]["key"] = (old.get("auth") or {}).get("key") or ""
    item = custom_api.normalize(raw_item)
    prompt = (req.get("prompt") or "").strip() or "一个女孩站在雨中的霓虹街头，侧脸，中景，冷调"
    aspect = req.get("aspect") or "16:9 (Widescreen)"
    w, h = _aspect_px(aspect)
    paths = _custom_paths(req)
    ctx = {"prompt": prompt, "negative": req.get("negative") or "", "aspect": aspect,
           "width": w, "height": h,
           "seed": int(req.get("seed") or (time.time() % 1000000)),
           "duration": int(req.get("duration") or 5), "fps": int(req.get("fps") or 24),
           "images": paths if item.get("kind") in ("edit", "video") or req.get("with_images") else [],
           "model": item.get("model") or ""}
    t0 = time.time()
    try:
        ok, data, msg, meta = custom_api.call_once(item, ctx)
    except Exception as e:
        ok, data, msg, meta = False, None, "%s: %s" % (type(e).__name__, e), {}
    ms = int((time.time() - t0) * 1000)
    preview = ""
    size_txt = ""
    if ok and data:
        size_txt = "%.0f KB" % (len(data) / 1024.0)
        if item.get("kind") in ("image", "edit"):
            try:
                preview = _thumb_b64(data, 340)
            except Exception:
                preview = ""
    if item.get("id"):
        saved = custom_api.get_item(item["id"]) or item
        saved["tested_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        saved["test_ms"] = ms
        saved["last_error"] = "" if ok else (msg or "")
        try:
            custom_api.upsert(saved)
        except Exception:
            pass
    return {"ok": ok, "msg": msg or "调用成功", "ms": ms, "size": size_txt,
            "steps": meta.get("steps") or [],
            "actual_keys": meta.get("actual_keys") or [],
            "request": (meta.get("request") or "")[:3000],
            "response": (meta.get("response") or "")[:6000],
            "preview": preview, "images_used": [os.path.basename(x) for x in paths]}


@app.get("/api/engine/rhtv")
def api_rhtv_get():
    cfg = _rhtv_cfg()
    jwt = cfg.get("jwt") or ""
    out = dict(cfg)
    out["jwt"] = ""
    out["jwt_masked"] = ("%s…%s" % (jwt[:8], jwt[-6:])) if len(jwt) > 20 else ("" if not jwt else "已填")
    p = rhtv_bridge.current()
    return {"ok": True, "backend": _render_backend(), "settings": out,
            "proxy": {"alive": bool(p and p.alive()), "port": getattr(p, "port", 0),
                      "last_error": getattr(p, "last_error", ""),
                      "canvas_id": getattr(getattr(p, "client", None), "canvas_id", "")}}


class RhTvCfgReq(BaseModel):
    jwt: str = ""
    canvas_id: str = ""
    base: str = ""
    resolution: str = "768p"
    seconds: int = 5
    backend: str = ""


@app.post("/api/engine/rhtv")
def api_rhtv_post(req: RhTvCfgReq):
    patch = {"canvas_id": req.canvas_id, "base": req.base or RH_DEFAULT_BASE,
             "resolution": req.resolution or "768p",
             "seconds": max(4, min(15, int(req.seconds or 5)))}
    if (req.jwt or "").strip():
        patch["jwt"] = req.jwt.strip()
    cfg, err = _save_rhtv_cfg(patch)
    if err:
        return {"ok": False, "msg": "保存失败：%s" % err}
    if req.backend in ("local", "runninghub", "custom", "rhtv"):
        ok, e2 = _set_render_backend(req.backend)
        if not ok:
            return {"ok": False, "msg": "保存渲染后端失败：%s" % e2}
    jwt = (cfg.get("jwt") or "")
    return {"ok": True, "backend": _render_backend(),
            "msg": "已保存 rhTV 设置（JWT %s）" % ("已填 %d 字符" % len(jwt) if jwt else "为空")}


@app.post("/api/engine/rhtv/test")
def api_rhtv_test(req: dict):
    """只取一次存储凭证：验证 JWT 有效，不提交任务、不花钱。"""
    cfg = _rhtv_cfg()
    if (req.get("jwt") or "").strip():
        cfg["jwt"] = req["jwt"].strip()
    if (req.get("canvas_id") or "").strip():
        cfg["canvas_id"] = req["canvas_id"].strip()
    if (req.get("base") or "").strip():
        cfg["base"] = req["base"].strip()
    r = rhtv_bridge.test_connection(cfg)
    return r


@app.get("/api/engine/backends")
def api_engine_backends():
    items = custom_api.load_items()
    s = _gen_settings()
    return {"ok": True, "backend": _render_backend(),
            "custom": [{"id": x.get("id"), "name": x.get("name"), "kind": x.get("kind"),
                        "enabled": x.get("enabled", True), "tested_at": x.get("tested_at") or ""}
                       for x in items],
            "bound": {"image": s.get("custom_image_id") or "", "edit": s.get("custom_edit_id") or "",
                      "video": s.get("custom_video_id") or ""}}


@app.post("/api/engine/bind")
def api_engine_bind(req: dict):
    """把某类自定义接口绑到某个环节（生图 / 改图 / 视频）"""
    kind = (req or {}).get("kind") or ""
    iid = (req or {}).get("id") or ""
    if kind not in custom_api.KINDS:
        return {"ok": False, "msg": "未知类别"}
    cur, err = _save_gen_settings({"custom_%s_id" % kind: iid})
    if err:
        return {"ok": False, "msg": err}
    if kind == "video" and iid:
        ok2, e2 = _set_render_backend("custom")
        if not ok2:
            return {"ok": False, "msg": e2}
    return {"ok": True, "msg": "已绑定", "bound": {"image": cur.get("custom_image_id") or "",
                                                  "edit": cur.get("custom_edit_id") or "",
                                                  "video": cur.get("custom_video_id") or ""},
            "backend": _render_backend()}


def _aspect_px(aspect):
    a = str(aspect or "")
    if "9:16" in a:
        return 720, 1280
    if "16:9" in a:
        return 1280, 720
    if "4:3" in a:
        return 1024, 768
    if "3:4" in a:
        return 768, 1024
    if "21:9" in a:
        return 1344, 576
    return 1024, 1024


def _dashscope_async(url, body, key, timeout=300):
    """DashScope 异步任务：提交 → 轮询 → 下载图片 bytes"""
    import requests
    H = {"Authorization": "Bearer " + key, "Content-Type": "application/json",
         "X-DashScope-Async": "enable"}
    r = requests.post(url, headers=H, json=body, timeout=60)
    if r.status_code != 200:
        return False, None, "DashScope 提交失败 %s：%s" % (r.status_code, (r.text or "")[:200])
    tid = (r.json().get("output") or {}).get("task_id")
    if not tid:
        return False, None, "DashScope 没有返回 task_id：%s" % (r.text or "")[:200]
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(3)
        try:
            g = requests.get("https://dashscope.aliyuncs.com/api/v1/tasks/" + tid,
                             headers={"Authorization": "Bearer " + key}, timeout=30).json()
        except Exception:
            continue
        out = g.get("output") or {}
        st = out.get("task_status")
        if st == "SUCCEEDED":
            u = ((out.get("results") or [{}])[0].get("url") or "")
            if not u:
                return False, None, "任务成功但没有图片地址"
            d = requests.get(u, timeout=120)
            if d.status_code != 200 or len(d.content) < 5000:
                return False, None, "下载图片失败：%s" % d.status_code
            return True, d.content, ""
        if st in ("FAILED", "CANCELED"):
            return False, None, "任务失败：%s %s" % (out.get("code", ""), (out.get("message") or "")[:150])
    return False, None, "任务超时（%d 秒）" % timeout


def _online_gen(prompt, aspect, provider, key, negative=""):
    """在线文生图：DashScope=wanx2.1-t2i-turbo（异步），智谱=cogview-4（同步），custom=自定义接口"""
    if provider == "custom":
        pref = (_gen_settings().get("custom_image_id") or "")
        return custom_api.gen_image(prompt, aspect, negative, None, prefer=pref)
    import requests
    if provider == "zhipu":
        r = requests.post("https://open.bigmodel.cn/api/paas/v4/images/generations",
                          headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                          json={"model": "cogview-4", "prompt": prompt,
                                "size": "720x1440" if "9:16" in str(aspect)
                                else ("1440x720" if "16:9" in str(aspect) else "1024x1024")},
                          timeout=180)
        if r.status_code != 200:
            return False, None, "智谱返回 %s：%s" % (r.status_code, (r.text or "")[:150])
        try:
            url = (r.json().get("data") or [{}])[0].get("url") or ""
        except Exception:
            url = ""
        if not url:
            return False, None, "智谱没有返回图片地址"
        g = requests.get(url, timeout=120)
        if g.status_code != 200 or len(g.content) < 5000:
            return False, None, "下载智谱图片失败：%s" % g.status_code
        return True, g.content, ""
    w, h = _aspect_px(aspect)
    url = "https://dashscope.aliyuncs.com/api/v1/services/aigc/text2image/image-synthesis"
    ok, raw, msg = _dashscope_async(url, {
        "model": "wanx2.1-t2i-turbo",
        "input": {"prompt": prompt, "negative_prompt": negative or "低质量,模糊,畸形,多余肢体"},
        "parameters": {"size": "%d*%d" % (w, h), "n": 1}}, key)
    if ok or "size" not in (msg or ""):
        return ok, raw, msg
    # 尺寸不被接受时退回 1024*1024 再试一次
    return _dashscope_async(url, {
        "model": "wanx2.1-t2i-turbo",
        "input": {"prompt": prompt, "negative_prompt": negative or "低质量,模糊,畸形,多余肢体"},
        "parameters": {"size": "1024*1024", "n": 1}}, key)


def _online_edit(src_path, instruction, provider, key):
    """在线图生图/改图（DashScope wanx2.1-imageedit 的 description_edit 指令编辑，custom=自定义接口）"""
    if provider == "custom":
        pref = (_gen_settings().get("custom_edit_id") or "")
        return custom_api.edit_image(src_path, instruction, prefer=pref)
    import base64
    import cv2, numpy as np
    if provider != "dashscope":
        return False, None, "%s 不支持改图/图生图，请切到 DashScope 或本地引擎" % provider
    img = cv2.imdecode(np.fromfile(src_path, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return False, None, "读不到底图：%s" % src_path
    h, w = img.shape[:2]
    if min(h, w) > 1024:
        s = 1024.0 / min(h, w)
        img = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
    if not ok:
        return False, None, "底图编码失败"
    b64 = base64.b64encode(buf.tobytes()).decode()
    return _dashscope_async(
        "https://dashscope.aliyuncs.com/api/v1/services/aigc/image2image/image-synthesis",
        {"model": "wanx2.1-imageedit",
         "input": {"function": "description_edit",
                   "base_image_url": "data:image/jpeg;base64," + b64,
                   "prompt": instruction},
         "parameters": {"n": 1}}, key, timeout=360)


def _resolve_engine(req_engine=""):
    """返回 (engine, provider, key, err_msg)"""
    s = _gen_settings()
    engine = req_engine if req_engine in ("local", "online") else (s.get("engine") or "local")
    if engine == "local":
        return "local", "", "", ""
    provider = s.get("provider") or "dashscope"
    if provider == "custom":
        if not custom_api.has_kind("image"):
            return engine, provider, "", "还没有配置「生图」类接口（🔌 接口配置）"
        return engine, provider, "custom", ""
    key = (s.get("keys") or {}).get(provider) or ""
    if not key:
        key = _provider_keys_local().get(provider) or ""
    if not key:
        return engine, provider, "", "未配置 %s 的 API Key，请点右上角「⚙ 引擎」填写" % provider
    return engine, provider, key, ""


@app.post("/api/gen/test")
def api_gen_test(req: dict):
    """测试当前引擎能否出图（会真实调用一次，费用很小）"""
    engine = req.get("engine") or ""
    provider = req.get("provider") or ""
    key = (req.get("key") or "").strip()
    eng, prov, k, err = _resolve_engine(engine)
    if engine == "online" and provider:
        prov = provider
    if engine == "online" and key:
        k = key
    if eng == "online" and not k:
        pk = _provider_keys_local()
        k = pk.get(prov) or ""
    if eng == "online" and not k:
        return {"ok": False, "msg": "没有可用 Key"}
    t0 = time.time()
    try:
        if eng == "local":
            import requests
            wf = json.load(open(IMG_WF, encoding="utf-8"))
            wf = wf.get("prompt") if isinstance(wf.get("prompt"), dict) else wf
            for node in wf.values():
                ct = node.get("class_type")
                if ct in ("CLIPTextEncode", "PrimitiveStringMultiline"):
                    node["inputs"]["text" if ct == "CLIPTextEncode" else "value"] = \
                        "test, a red apple on white background"
                elif ct == "ResolutionSelector":
                    node["inputs"]["aspect_ratio"] = "1:1 (Square)"
                    node["inputs"]["megapixels"] = 0.3
                elif ct == "KSampler":
                    node["inputs"]["seed"] = 1
            pid, base = _comfy_post_prompt(wf, "8188")
            imgs = _comfy_wait_images(pid, base, timeout=180)
            import io
            g = requests.get(base + "/view", params={"filename": imgs[0]["filename"],
                                                     "subfolder": imgs[0].get("subfolder", ""),
                                                     "type": imgs[0].get("type", "output")}, timeout=60)
            raw = g.content
        else:
            ok, raw, msg = _online_gen("test, a red apple on white background", "1:1 (Square)", prov, k)
            if not ok:
                return {"ok": False, "msg": msg}
    except Exception as e:
        return {"ok": False, "msg": "调用失败：%s" % e}
    import base64
    thumb = _thumb_b64(raw, 320)
    return {"ok": True, "msg": "%s 出图正常（%.1fs）" % ("本地 ComfyUI" if eng == "local" else prov,
                                                      time.time() - t0),
            "thumb": thumb}


def _thumb_b64(raw, w=320):
    try:
        import cv2, numpy as np, base64
        img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return ""
        h, ww = img.shape[:2]
        if ww > w:
            img = cv2.resize(img, (w, int(h * w / ww)), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 84])
        return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode() if ok else ""
    except Exception:
        return ""


@app.get("/api/episodes")
def api_episodes():
    """分镜工程目录下可切换的剧集/版本（只列真正含分镜 JSON 的目录）

    旧版只看目录顶层有没有 json，第八集这种把分镜放 build/ 的结构会整集漏掉。
    """
    cur = os.path.abspath(STATE.get("root") or "")
    out = []
    seen = set()
    for base in _sb_parents():
        if not os.path.isdir(base):
            continue
        try:
            names = sorted(os.listdir(base))
        except Exception:
            continue
        def _add_ep(n, d, parent, prefix=""):
            if n == DELETED_DIRNAME:
                return
            if not os.path.isdir(d):
                return
            key = os.path.abspath(d).lower()
            if key in seen:
                return
            cands = _scan_episode(d)
            if not cands:
                return
            # 用和 load_storyboard 相同的规则预告会打开哪个文件
            pick = ""
            for _, _, p in reversed(cands):
                if _json_has_acts(p):
                    pick = os.path.basename(p)
                    break
            if not pick:
                return
            seen.add(key)
            out.append({"name": prefix + n, "root": d, "file": pick, "parent": parent,
                        "current": os.path.abspath(d) == cur})

        for n in names:
            if n == DELETED_DIRNAME or _is_sys_dir(base, n):
                continue
            _add_ep(n, os.path.join(base, n), base)
        # 小说生成管线（novel_pipeline）产物落在 <base>/_gen/EPxx_…/：二级目录也纳入下拉，
        # 否则「载入为当前剧集」后下拉里找不到当前工程（_gen 在 _SYS_DIRS 里被当作程序目录跳过）。
        gd = os.path.join(base, "_gen")
        if os.path.isdir(gd):
            try:
                gnames = sorted(os.listdir(gd))
            except Exception:
                gnames = []
            for n in gnames:
                _add_ep(n, os.path.join(gd, n), gd, prefix="🧪 ")
            # 拖拽/上传得到的批次（<base>/uploads/up_*/）也不在根目录一级：
            # 列出批次里真正含分镜 JSON 的子目录（如 up_xxx/EP99_4幕20秒），名字前缀「📤 」。
            ud = os.path.join(base, "uploads")
            if os.path.isdir(ud):
                try:
                    unames = sorted(os.listdir(ud), reverse=True)
                except Exception:
                    unames = []
                for u in unames:
                    if not u.startswith("up_"):
                        continue
                    bd = os.path.join(ud, u)
                    if not os.path.isdir(bd):
                        continue
                    try:
                        subs = sorted(os.listdir(bd))
                    except Exception:
                        subs = []
                    hit = False
                    for sub in subs:
                        sd = os.path.join(bd, sub)
                        if not os.path.isdir(sd) or sub in ("assets", "asset_candidates", "backups", "__pycache__"):
                            continue
                        before = len(out)
                        _add_ep(sub, sd, bd, prefix="📤 ")
                        if len(out) > before:
                            hit = True
                    if not hit:
                        _add_ep(u, bd, ud, prefix="📤 ")
        if out:
            break
    return {"ok": True, "items": out, "current": STATE.get("root"),
            "workspace": WORKSPACE}


class EpTrashReq(BaseModel):
    root: str = ""


@app.post("/api/episode/trash")
def api_episode_trash(req: EpTrashReq):
    """把整个剧集目录移到「_已删除_剧集」，不做真删除

    安全约束（三道）：
      1. 必须是某个分镜根目录的**一级子目录**，不接受任意路径；
      2. 目录里必须真有分镜 JSON，空目录/系统目录一律拒绝；
      3. 移动而不是 rm -rf —— 同级 `_已删除_剧集/<原名>_<时间戳>/` 下随时能拖回来。
    """
    root = os.path.abspath(req.root or "")
    if not root or not os.path.isdir(root):
        return {"ok": False, "msg": "目录不存在：%s" % (req.root or "(空)")}
    parent = os.path.dirname(root)
    allowed = [os.path.abspath(p).lower() for p in _sb_parents()]
    if os.path.abspath(parent).lower() not in allowed:
        return {"ok": False, "msg": "只允许删除分镜根目录下的一级剧集目录（当前父级：%s）" % parent}
    name = os.path.basename(root)
    if not name or name in (".", "..") or name == DELETED_DIRNAME:
        return {"ok": False, "msg": "目录名异常：%s" % name}
    if not any(_json_has_acts(p) for _, _, p in _scan_episode(root)):
        return {"ok": False, "msg": "这个目录里没有带 acts 的分镜 JSON，不像剧集目录，已拒绝"}

    trash = os.path.join(parent, DELETED_DIRNAME)
    try:
        os.makedirs(trash, exist_ok=True)
    except Exception as e:
        return {"ok": False, "msg": "建回收目录失败：%s" % e}
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dst = os.path.join(trash, "%s_%s" % (name, stamp))
    n = 2
    while os.path.exists(dst):
        dst = os.path.join(trash, "%s_%s_%d" % (name, stamp, n))
        n += 1
    try:
        shutil.move(root, dst)
    except Exception as e:
        return {"ok": False, "msg": "移动失败（文件占用？）：%s" % e}

    _log("剧集移入回收：%s -> %s" % (root, dst))

    # 删的正是当前打开的那集 → 自动切到剩下的一集
    switched = ""
    if os.path.abspath(STATE.get("root") or "") == root:
        rest = [it["root"] for it in api_episodes().get("items", [])
                if os.path.abspath(it["root"]) != root]
        if rest:
            d, nm, p = load_storyboard(rest[0])
            STATE["root"], STATE["data"], STATE["name"], STATE["path"] = rest[0], d, nm, p
            switched = rest[0]
        else:
            STATE["root"], STATE["data"], STATE["name"], STATE["path"] = "", None, "", ""
        _save_root()
    return {"ok": True, "msg": "已移到 %s" % dst, "trashed": dst,
            "switched": switched, "parent": parent}


# ---------------- 项目总览 ----------------
_PROJ_CACHE = {"t": 0.0, "data": None}


def _ep_dirs():
    """分镜根下一级剧集目录（跳过回收站）"""
    out, seen = [], set()
    for base in _sb_parents():
        if not os.path.isdir(base):
            continue
        try:
            names = sorted(os.listdir(base))
        except Exception:
            continue
        for n in names:
            if n == DELETED_DIRNAME or _is_sys_dir(base, n):
                continue
            d = os.path.abspath(os.path.join(base, n))
            if not os.path.isdir(d):
                continue
            k = d.lower()
            if k in seen:
                continue
            # 父目录可能就是程序目录本身（static/logs/config/音乐库 都在那儿），
            # 只有真含 acts 的分镜 JSON 才算剧集目录，否则总览里会冒出一堆程序目录
            if not any(_json_has_acts(p) for _, _, p in _scan_episode(d)):
                continue
            seen.add(k)
            out.append(d)
        if out:
            break
    return out


def _pick_meta_file(root):
    """挑这个剧集目录里最像「整集」的分镜文件"""
    for _, _, p in reversed(_scan_episode(root)):
        if _json_has_acts(p):
            return p
    return ""


def _local_asset_files(root):
    """目录里实际存在的图片名（去扩展名），用于统计资产落地率"""
    names = set()
    for d in (os.path.join(root, "assets"), os.path.join(root, "build", "assets"),
              os.path.join(root, "assets_staging"), os.path.join(root, "build", "assets_staging")):
        if not os.path.isdir(d):
            continue
        try:
            for f in os.listdir(d):
                if os.path.splitext(f)[1].lower() in (".png", ".jpg", ".jpeg", ".webp"):
                    names.add(os.path.splitext(f)[0])
        except Exception:
            pass
    return names


def _proj_stat(root):
    """一个剧集的统计；不是剧集目录返回 None"""
    pick = _pick_meta_file(root)
    if not pick:
        return None
    d = _read_meta(pick)
    if not d:
        return None
    _fill_groups(d)
    acts = d.get("acts") or []
    amap = _amap(d)
    with _EpCtx(root, pick, d):
        ok_keys = set(_asset_map())   # 走完整匹配（含中文名），不是只看「图片N.png」
    ok_cnt = len(ok_keys)
    # 「缺图」要分两种：声明了但没人用的（不影响出片）；被幕引用却缺文件的（会真渲坏）
    ref_keys = set()
    for a in acts:
        for r in (a.get("refs") or []):
            m = re.search(r"图片\s*(\d+)", str(r))
            k = ("图片" + m.group(1)) if m else str(r).split("：")[0].strip()
            if k and not k.startswith(("需补", "首帧", "尾帧")):   # 「需补」是占位标记，不算缺图
                ref_keys.add(k)
    ref_missing = sorted(k for k in ref_keys if k not in ok_keys)
    # 本机根 + 云端根都要数：同一条剧集可能一半在本机渲、一半在云端渲
    clips = 0
    for _root in _out_roots():
        outdir = os.path.join(_root, os.path.basename(root))
        if not os.path.isdir(outdir):
            continue
        try:
            clips += len([f for f in os.listdir(outdir) if f.lower().endswith(".mp4")])
        except Exception:
            pass
    return {
        "name": os.path.basename(root), "root": root,
        "file": os.path.basename(pick),
        "acts": len(acts),
        "segs": len({str(a.get("group") or 0) for a in acts}),
        "assets": len(amap), "assets_ok": ok_cnt,
        "assets_used": len(ref_keys),
        "refs_missing": ref_missing,
        "clips": clips,
        "total_sec": round(sum(_act_dur(a) for a in acts), 1),
        "mtime": os.path.getmtime(root),
        "current": os.path.abspath(root) == os.path.abspath(STATE.get("root") or ""),
    }


@app.get("/api/projects")
def api_projects(refresh: int = 0):
    """所有剧集 + 统计（导航「项目总览」）"""
    now = time.time()
    if not refresh and _PROJ_CACHE["data"] is not None and now - _PROJ_CACHE["t"] < 15:
        return {"ok": True, "items": _PROJ_CACHE["data"], "workspace": WORKSPACE, "cached": True}
    items = []
    for root in _ep_dirs():
        st = _proj_stat(root)
        if st:
            items.append(st)
    items.sort(key=lambda x: -x["mtime"])
    _PROJ_CACHE["t"], _PROJ_CACHE["data"] = now, items
    return {"ok": True, "items": items, "workspace": WORKSPACE}


# ---------------- 全局资产库（跨剧集） ----------------
class _EpCtx:
    """临时把 STATE 切到某个剧集，好让 _asset_map / _key_cn_name 对那一集生效"""

    def __init__(self, root, path, data):
        self.v = (root, path, data)

    def __enter__(self):
        self.keep = (STATE.get("root"), STATE.get("path"), STATE.get("data"))
        STATE["root"], STATE["path"], STATE["data"] = self.v
        return self

    def __exit__(self, *a):
        STATE["root"], STATE["path"], STATE["data"] = self.keep


_TYPE_ORDER = {"character": 0, "scene": 1, "block": 2, "prop": 3}


def _short_ep(n):
    return str(n or "").replace("_分镜", "")


@app.get("/api/assets/global")
def api_assets_global():
    """全局资产库：**按剧集（分镜包）分组**，每组内按 角色→场景→道具 排

    以前是一股脑 100 张图平铺，看不清哪张属于哪一集。现在给出 eps[] 结构，
    前端按集分块显示；同名资产（如「楚夜」在第六/七集都有）会在 also 里标出可复用。
    """
    buckets, order, name_eps = {}, [], {}
    for root in _ep_dirs():
        pick = _pick_meta_file(root)
        if not pick:
            continue
        d = _read_meta(pick)
        if not d:
            continue
        _fill_groups(d)
        ep = os.path.basename(root)
        items = []
        with _EpCtx(root, pick, d):
            amap = _asset_map()
            cn = _key_cn_name()
            meta = _amap(d)
            for k, p in amap.items():
                if not os.path.isfile(p):
                    continue
                nm = (cn.get(k) or (meta.get(k) or {}).get("name") or k).strip()
                nm = re.sub(r"[：:，,（(].*$", "", nm).strip() or k
                typ = (meta.get(k) or {}).get("type") or "other"
                items.append({"key": k, "name": nm, "type": typ,
                              "file": os.path.relpath(p, root).replace("\\", "/")})
                name_eps.setdefault(nm, set()).add(ep)
        if not items:
            continue
        items.sort(key=lambda x: (_TYPE_ORDER.get(x["type"], 9),
                                  int(re.sub(r"\D", "", x["key"]) or 0), x["key"]))
        buckets[ep] = items
        order.append(ep)

    eps_out = []
    for ep in order:
        its = buckets[ep]
        for it in its:
            others = sorted(name_eps.get(it["name"], set()) - {ep})
            it["also"] = [_short_ep(n) for n in others]
        eps_out.append({"ep": ep, "short": _short_ep(ep), "n": len(its), "items": its})

    return {"ok": True, "eps": eps_out,
            "n_asset": sum(e["n"] for e in eps_out),
            "n_name": len(name_eps)}


@app.get("/gthumb")
def api_gthumb(ep: str = "", f: str = ""):
    """全局资产库用的缩略图：ep=剧集目录名，f=相对该剧集的图片路径"""
    root = ""
    for d in _ep_dirs():
        if os.path.basename(d) == ep:
            root = d
            break
    if not root or not f:
        return JSONResponse({"ok": False}, status_code=404)
    src = _safe_join(root, f)
    if not src or not os.path.isfile(src):
        return JSONResponse({"ok": False}, status_code=404)
    dst = os.path.join(THUMB_DIR, "_global",
                       re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]+", "_", ep + "_" + f)[:90] + ".jpg")
    try:
        if not os.path.isfile(dst) or os.path.getmtime(dst) < os.path.getmtime(src):
            _thumb_file(src, dst)
    except Exception:
        pass
    if os.path.isfile(dst):
        return FileResponse(dst, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
    return FileResponse(src, headers={"Cache-Control": "no-store"})


# ---------------- 任务日志 ----------------
@app.get("/api/tasks")
def api_tasks(limit: int = 200):
    """成片归档 + 断点记录 + 运行日志 + 本次渲染过程，合成一条时间线"""
    items = []
    for _root in _out_roots():
        if not os.path.isdir(_root):
            continue
        for ep in sorted(os.listdir(_root)):
            d = os.path.join(_root, ep)
            if not os.path.isdir(d) or ep.startswith("."):
                continue
            try:
                files = os.listdir(d)
            except Exception:
                continue
            for f in files:
                if not f.lower().endswith(".mp4"):
                    continue
                p = os.path.join(d, f)
                acts = re.findall(r"ACT-(\d+)", f)
                mb = os.path.getsize(p) / 1048576.0
                items.append({"t": os.path.getmtime(p), "kind": "clip", "ep": ep,
                              "label": ("ACT-" + acts[0]) if acts else "合集",
                              "msg": "成片归档 · %.1f MB" % mb, "file": p})
    pg = _read_progress()
    if isinstance(pg, dict):
        for lb, v in pg.items():
            if isinstance(v, dict) and v.get("ts"):
                items.append({"t": float(v["ts"]), "kind": "checkpoint", "ep": "",
                              "label": str(lb), "msg": "断点已记录（断点续传时跳过）"})
    for m in RENDER["messages"][-60:]:
        s = str(m)
        kind = "ok" if s.startswith(("✅", "📦", "🎬", "🚀")) else \
               ("err" if s.startswith(("❌", "⚠️")) else ("stop" if s.startswith("⏹") else "info"))
        items.append({"t": RENDER.get("started") or time.time(), "kind": "runtime",
                      "ep": _ep_key(), "label": kind, "msg": s[:300]})
    items.sort(key=lambda x: -x["t"])
    return {"ok": True, "items": items[:max(1, min(limit, 500))],
            "running": RENDER["running"], "ep": _ep_key(),
            "log": log_tail(30)}


# ---------------- 导出项目包 ----------------
class ExportPkgReq(BaseModel):
    root: str = ""          # 留空 = 当前剧集
    include_assets: bool = True


@app.post("/api/export/package")
def api_export_package(req: ExportPkgReq = None):
    """把剧集打成可分发的包：分镜 JSON + assets（按 key 重命名）"""
    req = req or ExportPkgReq()
    root = os.path.abspath(req.root) if req.root else \
        os.path.abspath(STATE.get("root") or DEFAULT_ROOT)
    allowed = [os.path.abspath(d).lower() for d in _ep_dirs()]
    if root.lower() not in allowed:
        return {"ok": False, "msg": "只能打包分镜根目录下的一级剧集目录"}
    pick = _pick_meta_file(root)
    if not pick:
        return {"ok": False, "msg": "这个剧集没有可导出的分镜 JSON"}
    d = _read_meta(pick)
    if not d:
        return {"ok": False, "msg": "分镜读不出来"}
    _fill_groups(d)
    with _EpCtx(root, pick, d):
        amap = _asset_map()
    inc_assets = bool(req.include_assets)

    base = re.sub(r'[\\/:*?"<>|]+', "_", os.path.basename(root))[:40]
    stamp = time.strftime("%Y%m%d_%H%M%S")
    outdir = os.path.join(HERE, "exports")
    os.makedirs(outdir, exist_ok=True)
    zpath = os.path.join(outdir, "%s_%s.zip" % (base, stamp))

    n_img, n_miss = 0, 0
    try:
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(pick, os.path.basename(pick))
            if inc_assets:
                for k, p in amap.items():
                    if not os.path.isfile(p):
                        n_miss += 1
                        continue
                    ext = os.path.splitext(p)[1].lower() or ".png"
                    # 统一按 key 命名，导入端不用再猜「唐小满_c4e8.png」是图片几
                    z.write(p, "assets/%s%s" % (k, ext))
                    n_img += 1
            info = {
                "episode": os.path.basename(root),
                "storyboard": os.path.basename(pick),
                # 用 act_count 而不是 acts：外部工具看到 "acts": 40 会当成数组去遍历
                "act_count": len(d.get("acts") or []),
                "assets": len(amap),
                "images": n_img,
                "exported": stamp,
                "tool": "欧布布漫剧工作台 v4",
            }
            z.writestr("package.json", json.dumps(info, ensure_ascii=False, indent=1))
    except Exception as e:
        return {"ok": False, "msg": "打包失败：%s" % e}
    _log("导出项目包：%s（%d 图）" % (zpath, n_img))
    return {"ok": True, "msg": "已打包 %d 张图（缺 %d）" % (n_img, n_miss),
            "file": zpath, "name": os.path.basename(zpath),
            "size": os.path.getsize(zpath), "images": n_img, "missing": n_miss}


@app.get("/api/export/package/file")
def api_export_package_file(name: str = ""):
    p = os.path.join(HERE, "exports", os.path.basename(name or ""))
    if not os.path.isfile(p):
        return JSONResponse({"ok": False, "msg": "找不到文件"}, status_code=404)
    return FileResponse(p, media_type="application/zip", filename=os.path.basename(p))


# ---------------- 本地渲染全局默认值 ----------------
RENDER_DEFAULTS_PATH = os.path.join(HERE, "config", "render_defaults.json")
RENDER_DEFAULT_KEYS = ("unet1", "unet2", "clip", "steps1", "steps2",
                       "res1_mp", "res2_mp", "short_edge", "short_edge_auto", "seed")


def _mp_short_edge(mp, aspect="16:9"):
    """megapixels + 画幅 → ResolutionSelector 输出的短边（按 32 对齐，取上整）

    和 ComfyUI 节点 multiple=32 的行为一致，实测与官方分辨率表 14 行全部吻合：
    0.4→480  0.6→608  0.7→640  0.8→672  1.0→768  2.0→1088
    **短边只跟 megapixels 有关，横屏竖屏同一个值**（9:16 的 0.6 也是 608）。
    """
    try:
        mp = float(mp)
    except Exception:
        mp = 0.6
    if mp <= 0:
        mp = 0.6
    a = str(aspect or "16:9")
    if "9:16" in a:
        ratio = 9 / 16.0
    elif "3:4" in a:
        ratio = 3 / 4.0
    elif "4:3" in a:
        ratio = 4 / 3.0
    elif "21:9" in a:
        ratio = 21 / 9.0
    else:
        ratio = 16 / 9.0
    short = min((mp * 1e6 * ratio) ** 0.5, (mp * 1e6 / ratio) ** 0.5)
    return int(-(-short // 32)) * 32        # 向上取整到 32 的倍数


def _mp_output_size(mp, aspect="16:9"):
    """估算输出尺寸（短边准确，长边仅参考）

    短边按 multiple=32 向上取整，与官方分辨率表完全一致；
    长边的取整顺序不同版本有出入（0.7MP 官方给 1152×640，按比例算得 1120×640），
    所以前端只用短边，不显示 W×H 免得误导。
    """
    try:
        mp = float(mp)
    except Exception:
        mp = 0.6
    a = str(aspect or "16:9")
    ratio = (9 / 16.0) if "9:16" in a else ((3 / 4.0) if "3:4" in a else
             ((4 / 3.0) if "4:3" in a else ((21 / 9.0) if "21:9" in a else 16 / 9.0)))
    short = _mp_short_edge(mp, a)
    return short, int(-(-(short * ratio) // 32)) * 32


def _render_defaults():
    d = {
        "unet1": "minimax_h3_ref2va_pruned_int8_convrot.safetensors",
        "unet2": "minimax_h3_ref2va_pruned_int8_convrot.safetensors",
        "clip": "qwen3vl_32b_minimax_h3_int8_convrot.safetensors",
        "steps1": 8, "steps2": 6,
        "res1_mp": 0.4, "res2_mp": 0.6,
        # 参考图短边：默认「跟随二采分辨率」自动算（0.6→608 / 0.7→640）。
        # 关掉自动才用 short_edge 里手填的值。
        "short_edge": 640,
        "short_edge_auto": True,
        # 全局默认种子：0 = 每幕随机；>0 = 固定（默认值沿用旧工作流 JSON 里的固定种子，
        # 保证升级后已渲片段的重渲结果不变）。每段可在分镜 meta.segment_seeds 里单独覆盖。
        "seed": 696809288949298,
    }
    try:
        if os.path.isfile(RENDER_DEFAULTS_PATH):
            with open(RENDER_DEFAULTS_PATH, encoding="utf-8") as f:
                d.update(json.load(f) or {})
    except Exception:
        pass
    return d


# ---------------- 整片视频规格（横竖屏比例）：剧集结构页选中，tela / ComfyUI 两条路线共用 ----------------
ASPECT_PATH = os.path.join(HERE, "config", "aspect.json")
ASPECT_LABELS = ("16:9", "9:16", "1:1", "4:3", "3:4")
ASPECT_RATIO_MAP = {"16:9": 16 / 9.0, "9:16": 9 / 16.0, "1:1": 1.0,
                    "4:3": 4 / 3.0, "3:4": 3 / 4.0}
ASPECT_COMFY_MAP = {"16:9": "16:9 (Widescreen)", "9:16": "9:16 (Portrait Widescreen)",
                    "1:1": "1:1 (Square)", "4:3": "4:3 (Standard)",
                    "3:4": "3:4 (Portrait Standard)"}


def _aspect_label(v):
    """把 '9:16' / '9:16 (Portrait Widescreen)' / '9/16' 之类归一成五个标准档之一。"""
    s = str(v or "").strip().replace("/", ":")
    for k in ASPECT_LABELS:
        if s.startswith(k):
            return k
    return "16:9"


def _aspect_get():
    """当前全局整片视频规格（默认 16:9）。"""
    try:
        if os.path.isfile(ASPECT_PATH):
            with open(ASPECT_PATH, encoding="utf-8") as f:
                return _aspect_label((json.load(f) or {}).get("aspect"))
    except Exception:
        pass
    return "16:9"


def _aspect_save(v):
    lbl = _aspect_label(v)
    try:
        os.makedirs(os.path.dirname(ASPECT_PATH), exist_ok=True)
        with open(ASPECT_PATH, "w", encoding="utf-8") as f:
            json.dump({"aspect": lbl}, f, ensure_ascii=False, indent=1)
        return lbl, ""
    except Exception as e:
        return lbl, str(e)


def _aspect_of_params(params=None):
    """整片渲染实际用哪个规格：请求 params 的 aspect/ratio/res1_aspect 优先，否则全局设置。"""
    p = params if isinstance(params, dict) else {}
    raw = ""
    for k in ("aspect", "ratio", "res1_aspect"):
        v = p.get(k)
        if v not in (None, ""):
            raw = str(v)
            break
    lbl = _aspect_label(raw or _aspect_get())
    return lbl, ASPECT_RATIO_MAP[lbl]


def _aspect_wh(mp, label):
    """像素量 + 比例 → (w,h)，与 tela_bridge._mp_size 同口径（32 对齐）。"""
    r = ASPECT_RATIO_MAP.get(_aspect_label(label), 16 / 9.0)
    try:
        mp = float(mp)
    except Exception:
        mp = 0.4
    if mp <= 0:
        mp = 0.4
    h = int(round(((mp * 1024 * 1024) / r) ** 0.5 / 32.0)) * 32
    w = int(round(h * r / 32.0)) * 32
    return max(32, w), max(32, h)


def _comfy_params_aspect(params):
    """给 ComfyUI 整片 worker 的参数补上 res1_aspect / res2_aspect（全局规格或显式覆盖）。"""
    p = dict(params or {})
    if not p.get("res1_aspect") or not p.get("res2_aspect"):
        lbl, _ = _aspect_of_params(p)
        txt = ASPECT_COMFY_MAP.get(lbl) or "16:9 (Widescreen)"
        if not p.get("res1_aspect"):
            p["res1_aspect"] = txt
        if not p.get("res2_aspect"):
            p["res2_aspect"] = txt
    return p


def _aspect_sizes_ui():
    """各视频规格在当前通道下的一采输出尺寸（给剧集结构按钮提示用）。"""
    out = {}
    try:
        if _render_backend() == "tela":
            mp = float(tela_bridge._load_cfg().get("mp") or 0.5)
        else:
            mp = float(_render_defaults().get("res1_mp") or 0.4)
    except Exception:
        mp = 0.4
    for k in ASPECT_LABELS:
        w, h = _aspect_wh(mp, k)
        out[k] = "%dx%d" % (w, h)
    return out


def _eff_short_edge(d=None):
    """实际生效的参考素材短边"""
    d = d or _render_defaults()
    if d.get("short_edge_auto", True):
        return _mp_short_edge(d.get("res2_mp", 0.6), "16:9")
    try:
        return int(d.get("short_edge") or 608)
    except Exception:
        return 608


@app.get("/api/render/defaults")
def api_render_defaults_get():
    d = _render_defaults()
    out = dict(d)
    # 界面直接显示「实际会用的值」，免得自动模式下短边框里的旧数字误导人
    out["short_edge_eff"] = _eff_short_edge(d)
    sw, sh = _mp_output_size(d.get("res2_mp", 0.6), "16:9")
    out["res2_size"] = "%dx%d" % (sh, sw)      # 16:9 时宽>高
    # 整片视频规格（剧集结构页按钮组读这里；当前选中的 + 各档一采尺寸）
    out["aspect"] = _aspect_get()
    out["aspect_sizes"] = _aspect_sizes_ui()
    out["aspect_backend"] = "tela" if _render_backend() == "tela" else "comfy"
    return {"ok": True, "defaults": out}


@app.get("/api/render/aspect")
def api_render_aspect_get():
    return {"ok": True, "aspect": _aspect_get(), "ratios": list(ASPECT_LABELS)}


@app.post("/api/render/aspect")
def api_render_aspect_post(req: dict):
    lbl, err = _aspect_save((req or {}).get("aspect"))
    if err:
        return {"ok": False, "msg": "保存失败：%s" % err, "aspect": lbl}
    return {"ok": True, "aspect": lbl, "msg": "视频规格已设为 %s" % lbl}


@app.post("/api/render/defaults")
def api_render_defaults_post(req: dict):
    cur = _render_defaults()
    for k in RENDER_DEFAULT_KEYS:
        if k in req and req[k] not in (None, ""):
            cur[k] = req[k]
    try:
        cur["short_edge_auto"] = bool(cur.get("short_edge_auto", True))
        cur["steps1"] = max(1, min(50, int(cur["steps1"])))
        cur["steps2"] = max(1, min(50, int(cur["steps2"])))
        cur["res1_mp"] = max(0.1, min(4.0, float(cur["res1_mp"])))
        cur["res2_mp"] = max(0.1, min(4.0, float(cur["res2_mp"])))
        cur["short_edge"] = _mp_short_edge(cur["res2_mp"], "16:9") if cur["short_edge_auto"] \
            else max(256, min(2048, int(cur["short_edge"])))
        cur["seed"] = max(0, int(cur["seed"]))
    except Exception:
        return {"ok": False, "msg": "数值格式不对"}
    try:
        os.makedirs(os.path.dirname(RENDER_DEFAULTS_PATH), exist_ok=True)
        with open(RENDER_DEFAULTS_PATH, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=1)
    except Exception as e:
        return {"ok": False, "msg": "保存失败：%s" % e}
    return {"ok": True, "defaults": cur, "msg": "已保存本地渲染默认值"}


# ---------------- 本机 ComfyUI 模型清单（设置页 CLIP/UNET 下拉） ----------------
# 设置页「本地渲染默认值」的 CLIP / 一采 UNET / 二采 UNET 三个下拉，选项不能再写死
# （用户装了新模型就要能选）。ComfyUI 自带 /object_info/<节点> 定向接口，能列出
# models/diffusion_models、models/text_encoders 里的全部文件——这里拉回来给前端填充。
# ComfyUI 未在线时返回 online=False，前端保留写死的默认选项，不报错。
_COMFY_MODELS_CACHE = {"ts": 0.0, "port": "", "data": None}
_COMFY_MODELS_TTL = 60.0        # 秒；避免反复打开设置都打一遍 object_info


def _combo_options(spec):
    """从 ComfyUI combo 输入的 spec 里抠出选项列表。

    兼容三种口径（不同 ComfyUI 版本不同）：
      [默认值, {"options": [...]}]           经典版（_upscale_comfy 的 UpscaleModelLoader 同款）
      [["a.safetensors", "b.safetensors"]]   列表套字符串列表（本机 2026 版实测）
      ["a", "b", ...]                        纯字符串列表
    """
    if not isinstance(spec, (list, tuple)) or not spec:
        return []
    for item in spec:
        if isinstance(item, dict) and isinstance(item.get("options"), (list, tuple)):
            return [str(x) for x in item["options"]]
    for item in spec:
        if isinstance(item, (list, tuple)) and item and all(isinstance(x, str) for x in item):
            return [str(x) for x in item]
    if all(isinstance(x, str) for x in spec):
        return [str(x) for x in spec]
    return []


def _comfy_model_list(port="8188"):
    """拉本机 ComfyUI 的 UNET / CLIP / VAE 文件清单；不在线时 online=False。"""
    port = str(port or "8188")
    c = _COMFY_MODELS_CACHE
    if c["data"] and c["port"] == port and time.time() - c["ts"] < _COMFY_MODELS_TTL:
        return dict(c["data"])
    import requests as _rq
    base = "http://127.0.0.1:%s" % port
    # 回环地址绝不走系统代理（Clash 等会把 127.0.0.1 请求吃成 502）
    _nop = {"http": None, "https": None}
    out = {"online": False, "port": port, "unets": [], "clips": [], "vaes": []}
    for key, node, field in (("unets", "UNETLoader", "unet_name"),
                             ("clips", "CLIPLoader", "clip_name"),
                             ("vaes", "VAELoader", "vae_name")):
        try:
            r = _rq.get("%s/object_info/%s" % (base, node), timeout=2.5, proxies=_nop)
            if r.status_code == 200:
                opts = _combo_options(r.json()[node]["input"]["required"][field])
                out[key] = opts
                if key == "unets" and opts:
                    out["online"] = True
        except Exception:
            pass
    c.update(ts=time.time(), port=port, data=out)
    return dict(out)


@app.get("/api/comfy/models")
def api_comfy_models(port: str = "8188", refresh: int = 0):
    if refresh:
        _COMFY_MODELS_CACHE["ts"] = 0.0
    d = _comfy_model_list(port)
    return {"ok": True, **d}


# ---------------- 每段固定种子 ----------------
def _segment_seeds():
    """分镜 meta.segment_seeds：{"段号": seed}，段内所有幕共用

    画布出片期间 STATE 指向虚拟剧集，这里要回落到真实剧集，否则界面只剩「第 1 段」。
    """
    _ensure_loaded()
    meta = (STATE.get("data") or {}).get("meta") or {}
    ss = meta.get("segment_seeds")
    return ss if isinstance(ss, dict) else {}


def _act_seed(act):
    """一幕的生效种子：段种子 > 全局默认；<=0 表示随机（由调用方生成随机值）"""
    g = _gint(act.get("group"))
    v = _segment_seeds().get(str(g))
    if v in (None, ""):
        v = _render_defaults().get("seed", 0)
    try:
        return int(v or 0)
    except Exception:
        return 0


def _save_render_seeds(seeds, only_path=None):
    """把本轮实际用过的种子记到 logs/render_seeds.jsonl（追加，一行一轮）。

    刻意**不写剧集目录**：分镜 JSON 是用户的数据，渲染过程不该往里塞字段 ——
    既会多占一个 backups 版本（只留最近 8 个），也会让"渲染没动我的文件"变成假话。
    种子日志独立放在 logs/ 下，要复现时按剧集名 + 时间找那一行即可。
    """
    path = STATE.get("path") or ""
    if only_path and path and os.path.abspath(path) != os.path.abspath(only_path):
        return 0                     # 期间用户切了剧集，这轮不属于现在这本
    clean = {}
    for k, v in (seeds or {}).items():
        try:
            iv = int(v)
        except Exception:
            continue
        if iv > 0:
            clean[str(k)] = iv
    if not clean:
        return 0
    rec = {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "episode": _ep_key(),
        "storyboard": os.path.basename(path) if path else "",
        "acts": clean,
    }
    try:
        d = os.path.join(HERE, "logs")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "render_seeds.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        return 0
    return len(clean)


@app.get("/api/segment/seeds")
def api_segment_seeds_get():
    _ensure_loaded()
    groups = sorted({_gint(a.get("group"))
                     for a in (STATE.get("data") or {}).get("acts") or []})
    return {"ok": True, "seeds": _segment_seeds(), "groups": groups,
            "default": int(_render_defaults().get("seed", 0) or 0)}


@app.post("/api/segment/seeds")
def api_segment_seeds_set(req: dict):
    if RENDER["running"]:
        return {"ok": False, "msg": "渲染进行中，暂不能改种子"}
    try:
        g = int(req.get("g"))
        seed = int(req.get("seed") or 0)
    except Exception:
        return {"ok": False, "msg": "参数不对（需要 g / seed）"}
    _ensure_loaded()
    data = STATE["data"] or {}
    path = STATE.get("path") or ""
    if not path.lower().endswith(".json"):
        return {"ok": False, "msg": "当前分镜来自 HTML，写回需要先有同名 JSON"}
    if (os.sep + "backups" + os.sep) in path.lower():
        return {"ok": False, "msg": "当前绑定的是备份副本，请切回正式分镜再改"}
    meta = data.setdefault("meta", {})
    ss = meta.setdefault("segment_seeds", {})
    key = str(g)
    if seed > 0:
        ss[key] = seed
        msg = "第 %d 段种子已固定为 %d" % (g, seed)
    else:
        ss.pop(key, None)
        dflt = int(_render_defaults().get("seed", 0) or 0)
        msg = "第 %d 段已清除段种子，继承全局默认（%s）" % (
            g, ("固定 %d" % dflt) if dflt > 0 else "每幕随机")
    try:
        bk = _backup_json(path)
        _write_json(path, data)
    except Exception as e:
        return {"ok": False, "msg": "写盘失败：%s" % e}
    return {"ok": True, "msg": msg + ("（备份 " + os.path.basename(bk) + "）" if bk else ""),
            "seeds": ss}


# ---------------- 资产图生成（krea2 文生图） ----------------
IMG_WF = os.path.join(HERE, "config", "workflows", "img", "krea2", "image_api.json")


class AssetGenReq(BaseModel):
    name: str = ""
    typ: str = "other"        # character / scene / prop / block
    desc: str = ""
    aspect: str = "9:16 (Portrait Widescreen)"
    megapixels: float = 1.0
    seed: int = 0
    port: str = "8188"
    engine: str = ""          # 空 = 用全局设置；local / online
    src: str = ""             # 资产 key：以这张图为底图做图生图


def _register_asset(data, key, fname, name, typ, desc, save=True):
    """登记一张资产。save=False 只改内存（批量入库时最后统一备份/落盘一次，
    否则 N 张图会连续备份 N 次，把 backups 里最近 8 个历史备份全挤掉）。

    """
    data.setdefault("assets", {})[key] = fname
    _amap_mut(data)[key] = {"name": (name or key).strip(),
                            "type": typ or "other",
                            "desc": (desc or "").strip()}
    if not save:
        return
    path = STATE.get("path") or ""
    if path.lower().endswith(".json"):
        _backup_json(path)
        _write_json(path, data)


def _comfy_post_prompt(wf, port):
    import requests
    base = "http://127.0.0.1:%s" % port
    r = requests.post(base + "/prompt", json={"prompt": wf}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError("ComfyUI 拒绝任务：%s" % (r.text or "")[:200])
    return r.json().get("prompt_id") or "", base


def _comfy_wait_images(pid, base, timeout=300):
    import requests
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            h = requests.get(base + "/history/" + pid, timeout=15).json()
        except Exception:
            h = {}
        node = h.get(pid) or {}
        outs = node.get("outputs") or {}
        imgs = []
        for o in outs.values():
            for im in (o.get("images") or []):
                imgs.append(im)
        if imgs:
            return imgs
        st = (node.get("status") or {}).get("status_str")
        if st == "error":
            raise RuntimeError("ComfyUI 执行失败")
        time.sleep(1.5)
    raise RuntimeError("出图超时（%d 秒）" % timeout)


def _download_comfy_image(im, base, dst):
    import requests
    r = requests.get(base + "/view", params={"filename": im.get("filename", ""),
                                             "subfolder": im.get("subfolder", ""),
                                             "type": im.get("type", "output")}, timeout=120)
    if r.status_code != 200 or not r.content:
        raise RuntimeError("下载图片失败：%s" % r.status_code)
    with open(dst, "wb") as f:
        f.write(r.content)


def _thumb_file(src, dst):
    """把 src 压成 480px 宽的 jpg 存到 dst（按剧集分目录，杜绝跨剧集串图）"""
    try:
        import cv2
        import numpy as np
        raw = np.fromfile(src, dtype=np.uint8)
        img = cv2.imdecode(raw, cv2.IMREAD_COLOR)
        if img is None:
            return None
        h, w = img.shape[:2]
        if w > 480:
            img = cv2.resize(img, (480, int(h * 480.0 / w)), interpolation=cv2.INTER_AREA)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 86])
        if not ok:
            return None
        with open(dst, "wb") as f:
            f.write(buf.tobytes())
        return dst
    except Exception:
        return None


def _make_thumb(src, key):
    """给前端卡片生成 480px 缩略图（前端按 assets/<key>.jpg 取图）"""
    try:
        import cv2
        import numpy as np
        # cv2.imread 不支持中文路径，改用 fromfile + imdecode
        raw = np.fromfile(src, dtype=np.uint8)
        img = cv2.imdecode(raw, cv2.IMREAD_COLOR)
        if img is None:
            return None
        h, w = img.shape[:2]
        if w > 480:
            img = cv2.resize(img, (480, int(h * 480.0 / w)), interpolation=cv2.INTER_AREA)
        dst = os.path.join(STATIC, "assets", key + ".jpg")
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 86])
        if not ok:
            return None
        with open(dst, "wb") as f:
            f.write(buf.tobytes())
        return dst
    except Exception:
        return None


def _next_asset_key(data):
    mx = 0
    for k in (data.get("assets") or {}):
        m = re.match(r"^图片(\d+)$", str(k))
        if m:
            mx = max(mx, int(m.group(1)))
    return "图片%d" % (mx + 1)


def _free_asset_key(data, adir=""):
    """下一个能安全用的「图片N」。

    只靠 _next_asset_key 会在「磁盘上有图、JSON 没登记」时撞车 —— 直接把别人
    的文件覆盖掉。这里同时查登记表和磁盘，撞到就往后顺延。
    """
    n = int(re.match(r"图片(\d+)$", _next_asset_key(data)).group(1))
    while True:
        k = "图片%d" % n
        taken = k in (data.get("assets") or {})
        if not taken and adir:
            for ext in (".png", ".jpg", ".jpeg", ".webp"):
                if os.path.isfile(os.path.join(adir, k + ext)):
                    taken = True
                    break
        if not taken:
            return k
        n += 1


def _sniff_img_ext(raw, name=""):
    """按文件头判真实格式，不信任扩展名（聊天工具存的图常是 .jpg 实际是 png）"""
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if raw[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    e = os.path.splitext(os.path.basename(str(name or "")))[1].lower()
    return ".jpg" if e == ".jpeg" else (e if e in (".png", ".jpg", ".webp") else "")


@app.post("/api/asset/upload")
async def api_asset_upload(request: Request, name: str = "", typ: str = "", desc: str = ""):
    """把任意一张本地图登记成本剧集资产（图片N），供参考图槽位直接引用。

    写进 <剧集>/assets/图片N.<ext>，再登记进分镜 JSON 的 assets / assets_meta。
    **必须登记**：_asset_map() 只遍历 data["assets"] 的 key，裸丢文件进目录
    永远不会被解析到，前端缩略图、槽位对照、渲染上传三处会一起找不到图。
    """
    if RENDER["running"]:
        return {"ok": False, "msg": "渲染进行中，暂不能改资产"}
    raw = await request.body()
    if not raw:
        return {"ok": False, "msg": "空文件"}
    if len(raw) > 40 * 1024 * 1024:
        return {"ok": False, "msg": "单张图超过 40MB"}
    _ensure_loaded()
    data = STATE["data"] or {}
    path = STATE.get("path") or ""
    if not path.lower().endswith(".json"):
        return {"ok": False, "msg": "当前分镜不是 JSON，无法登记资产"}
    if (os.sep + "backups" + os.sep) in path.lower():
        return {"ok": False, "msg": "当前绑定的是备份副本，请切回正式分镜再传图"}

    ext = _sniff_img_ext(raw, name)
    if not ext:
        return {"ok": False, "msg": "认不出图片格式，只收 PNG / JPG / WEBP"}

    root = STATE.get("root") or DEFAULT_ROOT
    adir = os.path.join(root, "assets")
    try:
        os.makedirs(adir, exist_ok=True)
    except Exception as e:
        return {"ok": False, "msg": "建 assets 目录失败：%s" % e}

    key = _free_asset_key(data, adir)
    fname = key + ext
    dst = os.path.join(adir, fname)
    try:
        with open(dst, "wb") as f:
            f.write(raw)
    except Exception as e:
        return {"ok": False, "msg": "写图失败：%s" % e}

    label = (os.path.splitext(os.path.basename(str(name or "")))[0] or key).strip()[:24]
    try:
        _register_asset(data, key, fname, label, (typ or "prop"), (desc or label))
    except Exception as e:
        return {"ok": False, "msg": "图片已存盘，但登记进分镜 JSON 失败：%s" % e}

    _make_thumb(dst, key)
    return {"ok": True, "msg": "已登记 %s（%s）" % (key, fname), "key": key,
            "file": fname, "name": label, "size": len(raw)}


@app.post("/api/assets/gen")
def api_assets_gen(req: AssetGenReq):
    if RENDER["running"]:
        return {"ok": False, "msg": "渲染进行中，暂不生成资产图"}
    desc = (req.desc or "").strip()
    if not desc:
        return {"ok": False, "msg": "请先写画面描述"}
    _ensure_loaded()
    data = STATE["data"] or {}
    root = STATE.get("root") or DEFAULT_ROOT
    adir = os.path.join(root, "assets")
    os.makedirs(adir, exist_ok=True)

    engine, provider, key, err = _resolve_engine(req.engine)
    if engine == "online" and err:
        return {"ok": False, "msg": err}

    src_path = ""
    if req.src:
        src_path = _asset_map().get(req.src) or ""
        if not src_path or not os.path.isfile(src_path):
            return {"ok": False, "msg": "找不到底图资产：%s" % req.src}

    key2 = _next_asset_key(data)
    fname = key2 + ".png"
    dst = os.path.join(adir, fname)

    if engine == "online":
        try:
            if src_path:
                ok, raw, msg = _online_edit(src_path, desc, provider, key)
            else:
                ok, raw, msg = _online_gen(desc, req.aspect, provider, key)
            if not ok:
                return {"ok": False, "msg": msg}
            with open(dst, "wb") as f:
                f.write(raw)
        except Exception as e:
            return {"ok": False, "msg": "在线出图失败：%s" % e}
    else:
        # 本地：有底图走 i2i，否则文生图
        try:
            if src_path:
                import requests
                base = "http://127.0.0.1:%s" % (req.port or "8188")
                up = requests.post(base + "/upload/image",
                                   files={"image": (os.path.basename(src_path),
                                                    open(src_path, "rb"), "image/png")},
                                   params={"overwrite": "true"}, timeout=120)
                up.raise_for_status()
                wf = json.load(open(IMG_I2I, encoding="utf-8"))
                wf = wf.get("prompt") if isinstance(wf.get("prompt"), dict) else wf
                wf["7"]["inputs"]["image"] = up.json().get("name")
                wf["17"]["inputs"]["prompt"] = desc
                wf["13"]["inputs"]["prompt"] = ""
                wf["20"]["inputs"]["seed"] = int(req.seed) if req.seed else int(time.time() * 1000) % 2 ** 31
                wf["4"]["inputs"]["filename_prefix"] = "oubu_grab_%s" % time.strftime("%H%M%S")
                pid, base = _comfy_post_prompt(wf, req.port or "8188")
                imgs = _comfy_wait_images(pid, base, timeout=300)
                _download_comfy_image(imgs[0], base, dst)
            else:
                wf = json.load(open(IMG_WF, encoding="utf-8"))
                wf = wf.get("prompt") if isinstance(wf.get("prompt"), dict) else wf
                for nid, node in wf.items():
                    ct = node.get("class_type")
                    if ct == "CLIPTextEncode":
                        node["inputs"]["text"] = desc
                    elif ct == "PrimitiveStringMultiline":
                        node["inputs"]["value"] = desc
                    elif ct == "ResolutionSelector":
                        node["inputs"]["aspect_ratio"] = req.aspect
                        node["inputs"]["megapixels"] = max(0.2, min(4.0, float(req.megapixels or 1.0)))
                    elif ct == "KSampler":
                        node["inputs"]["seed"] = int(req.seed) if req.seed else int(time.time() * 1000) % 2 ** 31
                    elif ct == "SaveImage":
                        node["inputs"]["filename_prefix"] = "oubu_asset_%s" % time.strftime("%H%M%S")
                pid, base = _comfy_post_prompt(wf, req.port or "8188")
                if not pid:
                    return {"ok": False, "msg": "ComfyUI 没有返回 prompt_id"}
                imgs = _comfy_wait_images(pid, base)
                _download_comfy_image(imgs[0], base, dst)
        except Exception as e:
            return {"ok": False, "msg": "出图失败：%s" % e}

    try:
        _register_asset(data, key2, fname, req.name or desc[:8], req.typ or "other", desc)
    except Exception as e:
        return {"ok": False, "msg": "图片已生成，但写入分镜 JSON 失败：%s" % e}

    _make_thumb(dst, key2)
    return {"ok": True, "msg": "已生成 %s" % key2, "key": key2, "file": fname,
            "type": req.typ, "name": req.name, "storyboard": summarize(data)}


class AssetEditReq(BaseModel):
    key: str
    instruction: str
    seed: int = -1
    name: str = ""
    typ: str = ""
    port: str = "8188"
    engine: str = ""          # 空 = 用全局设置


IMG_I2I = os.path.join(HERE, "config", "workflows", "img", "krea2", "image_i2i_api.json")


class FourViewReq(BaseModel):
    key: str
    instruction: str = ""
    seed: int = -1
    name: str = ""
    port: str = "8188"


IMG_FOUR = os.path.join(HERE, "config", "workflows", "img", "krea2",
                        "image_character_four_views_krea2_ref_api.json")
FOUR_DEFAULT_PROMPT = ("Character design sheet of the exact same character from the reference image: "
                       "four full-body views standing in the same A-pose — front view, 3/4 view, side view, "
                       "back view. Same face, same hairstyle, same outfit, same colors, same props. "
                       "Neutral light-grey studio background, soft even lighting, no text, no watermark.")


@app.post("/api/assets/fourview")
def api_assets_fourview(req: FourViewReq):
    if RENDER["running"]:
        return {"ok": False, "msg": "渲染进行中，暂不生成"}
    _ensure_loaded()
    data = STATE["data"] or {}
    src = _asset_map().get(req.key)
    if not src or not os.path.isfile(src):
        return {"ok": False, "msg": "找不到资产文件：%s" % req.key}
    adir = os.path.join(STATE.get("root") or DEFAULT_ROOT, "assets")
    try:
        import requests
        base = "http://127.0.0.1:%s" % (req.port or "8188")
        up = requests.post(base + "/upload/image",
                           files={"image": (os.path.basename(src), open(src, "rb"), "image/png")},
                           params={"overwrite": "true"}, timeout=120)
        up.raise_for_status()
        upname = up.json().get("name")
        wf = json.load(open(IMG_FOUR, encoding="utf-8"))
        wf = wf.get("prompt") if isinstance(wf.get("prompt"), dict) else wf
        wf["1"]["inputs"]["image"] = upname
        wf["6"]["inputs"]["value"] = (req.instruction or "").strip() or FOUR_DEFAULT_PROMPT
        wf["11"]["inputs"]["seed"] = int(req.seed) if req.seed >= 0 else int(time.time() * 1000) % (2 ** 31)
        wf["13"]["inputs"]["filename_prefix"] = "oubu_four_%s" % time.strftime("%H%M%S")
        pid, base = _comfy_post_prompt(wf, req.port or "8188")
        imgs = _comfy_wait_images(pid, base, timeout=300)
    except Exception as e:
        return {"ok": False, "msg": "四视图生成失败：%s" % e}

    newkey = _next_asset_key(data)
    fname = newkey + ".png"
    try:
        _download_comfy_image(imgs[0], base, os.path.join(adir, fname))
    except Exception as e:
        return {"ok": False, "msg": "下载四视图失败：%s" % e}

    old_meta = _amap_mut(data).get(req.key) or {}
    data.setdefault("assets", {})[newkey] = fname
    _amap_mut(data)[newkey] = {
        "name": (req.name or (_clean_note(old_meta.get("name") or req.key) + "_四视图")),
        "type": old_meta.get("type") or "character",
        "desc": "四视图设定表"}
    try:
        path = STATE.get("path") or ""
        if path.lower().endswith(".json"):
            _backup_json(path)
            _write_json(path, data)
    except Exception as e:
        return {"ok": False, "msg": "生成完成，但写 JSON 失败：%s" % e}
    _make_thumb(os.path.join(adir, fname), newkey)
    return {"ok": True, "msg": "已生成 %s（四视图）" % newkey, "key": newkey, "storyboard": summarize(data)}


@app.post("/api/assets/edit")
def api_assets_edit(req: AssetEditReq):
    """AI 改图：以现有资产为底图，按指令重绘（krea2 identity-edit i2i）"""
    if RENDER["running"]:
        return {"ok": False, "msg": "渲染进行中，暂不生成"}
    ins = (req.instruction or "").strip()
    if not ins:
        return {"ok": False, "msg": "请先写改图指令，例如：换成雨夜、地面反光"}
    _ensure_loaded()
    data = STATE["data"] or {}
    src = _asset_map().get(req.key)
    if not src or not os.path.isfile(src):
        return {"ok": False, "msg": "找不到资产文件：%s" % req.key}
    adir = os.path.join(STATE.get("root") or DEFAULT_ROOT, "assets")

    engine, provider, okey, err = _resolve_engine(req.engine)
    if engine == "online" and err:
        return {"ok": False, "msg": err}
    raw = None
    if engine == "online":
        ok, raw, msg = _online_edit(src, ins, provider, okey)
        if not ok:
            return {"ok": False, "msg": msg}
    else:
        try:
            import requests
            base = "http://127.0.0.1:%s" % (req.port or "8188")
            up = requests.post(base + "/upload/image",
                               files={"image": (os.path.basename(src), open(src, "rb"), "image/png")},
                               params={"overwrite": "true"}, timeout=120)
            up.raise_for_status()
            upname = up.json().get("name")
            wf = json.load(open(IMG_I2I, encoding="utf-8"))
            wf = wf.get("prompt") if isinstance(wf.get("prompt"), dict) else wf
            wf["7"]["inputs"]["image"] = upname
            wf["17"]["inputs"]["prompt"] = ins
            wf["13"]["inputs"]["prompt"] = ""
            wf["20"]["inputs"]["seed"] = int(req.seed) if req.seed >= 0 else -1
            wf["4"]["inputs"]["filename_prefix"] = "oubu_edit_%s" % time.strftime("%H%M%S")
            pid, base = _comfy_post_prompt(wf, req.port or "8188")
            imgs = _comfy_wait_images(pid, base, timeout=300)
        except Exception as e:
            return {"ok": False, "msg": "改图失败：%s" % e}

    newkey = _next_asset_key(data)
    fname = newkey + ".png"
    try:
        if raw is not None:
            with open(os.path.join(adir, fname), "wb") as f:
                f.write(raw)
        else:
            _download_comfy_image(imgs[0], base, os.path.join(adir, fname))
    except Exception as e:
        return {"ok": False, "msg": "下载改图失败：%s" % e}

    old_meta = _amap_mut(data).get(req.key) or {}
    try:
        _register_asset(data, newkey, fname,
                        req.name or (_clean_note(old_meta.get("name") or req.key) + "_改"),
                        req.typ or old_meta.get("type") or "other", ins)
    except Exception as e:
        return {"ok": False, "msg": "改图完成，但写 JSON 失败：%s" % e}
    _make_thumb(os.path.join(adir, fname), newkey)
    return {"ok": True, "msg": "已生成 %s" % newkey, "key": newkey, "storyboard": summarize(data)}


@app.delete("/api/assets/{key}")
def api_assets_delete(key: str):
    if RENDER["running"]:
        return {"ok": False, "msg": "渲染进行中，暂不能删资产"}
    _ensure_loaded()
    data = STATE["data"] or {}
    if key not in (data.get("assets") or {}):
        return {"ok": False, "msg": "找不到资产 %s" % key}
    used_by = [a.get("no") for a in (data.get("acts") or [])
               if any(str(r).split("：")[0].split(":")[0].strip() == key
                      for r in (a.get("refs") or []))]
    if used_by:
        return {"ok": False, "msg": "%s 正被 %d 幕引用（%s…），先移除引用再删"
                % (key, len(used_by), ",".join("ACT-%02d" % x for x in used_by[:5]))}
    fn = data["assets"].get(key)
    data["assets"].pop(key, None)
    _amap_mut(data).pop(key, None)
    adir = os.path.join(STATE.get("root") or DEFAULT_ROOT, "assets")
    removed = []
    if fn:
        p = os.path.join(adir, str(fn))
        if os.path.isfile(p):
            os.remove(p)
            removed.append(str(fn))
    th = os.path.join(STATIC, "assets", key + ".jpg")
    if os.path.isfile(th):
        os.remove(th)
    try:
        path = STATE.get("path") or ""
        if path.lower().endswith(".json"):
            _backup_json(path)
            _write_json(path, data)
    except Exception as e:
        return {"ok": False, "msg": "已删除文件，但写 JSON 失败：%s" % e}
    return {"ok": True, "msg": "已删除 %s（%s）" % (key, ",".join(removed) or "无文件"),
            "storyboard": summarize(data)}


@app.get("/api/assets/download")
def api_assets_download():
    _ensure_loaded()
    root = STATE.get("root") or DEFAULT_ROOT
    adir = os.path.join(root, "assets")
    if not os.path.isdir(adir):
        return JSONResponse({"ok": False, "msg": "没有资产目录"}, status_code=404)
    tmp = tempfile.mkdtemp(prefix="oubu_dl_")
    zp = os.path.join(tmp, "assets.zip")
    with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for f in sorted(os.listdir(adir)):
            p = os.path.join(adir, f)
            if os.path.isfile(p):
                z.write(p, f)
    return FileResponse(zp, media_type="application/zip",
                        filename="assets_%s.zip" % time.strftime("%Y%m%d_%H%M%S"))


# ---------------- 「需补」占位：尾帧自动补齐 ----------------
class PlaceholderFillReq(BaseModel):
    acts: list = []           # 空 = 全部可补的


def _archive_videos():
    """成片输出目录里，每个幕号 → 最新成片（文件名里带 ACT 标签，合集也算）"""
    res = {}
    for f in _glob.glob(os.path.join(_out_dir(), "*.mp4")):
        b = os.path.basename(f)
        m = re.search(r"_((?:ACT-\d+)(?:-ACT-\d+)*)_\d{8}_\d{6}\.mp4$", b)
        if not m:
            continue
        labels = [int(x) for x in re.findall(r"ACT-(\d+)", m.group(1))]
        for n in labels:
            if n not in res or os.path.getmtime(f) > os.path.getmtime(res[n][0]):
                res[n] = (f, labels)
    return res


def _frame_sharpness(p):
    """拉普拉斯方差作为清晰度评分（越大越锐利）"""
    try:
        import cv2, numpy as np
        img = cv2.imdecode(np.fromfile(p, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if img is None:
            return -1.0
        return cv2.Laplacian(img, cv2.CV_64F).var()
    except Exception:
        return -1.0


def _gray_diff(a, b):
    """两图（可不同分辨率）的灰度均值绝对差，越小越像。"""
    import cv2, numpy as np
    ga = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY)
    gb = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY)
    if ga.shape != gb.shape:
        gb = cv2.resize(gb, (ga.shape[1], ga.shape[0]), interpolation=cv2.INTER_AREA)
    return float(np.abs(ga.astype(np.int16) - gb.astype(np.int16)).mean())


def _tail_new_content_t(video, t_end, anchor):
    """找成片末尾「仍属新内容」的最后一刻，避开被首帧锚定图拽回去的回落段。

    为什么需要（2026-10-26 实测）：MiniMaxH3AddGuide(frame_idx=0) 把首帧钉成上一幕
    末帧之后，模型会在末镜（尤其末镜与首镜同构图时）把画面**拽回锚定图**——
    ACT-03 沿时间轴与锚定图的灰度差：t=0 5.7 → t=0.8 58.3（新内容）→ t=3.6 陡降 15.1
    → t=5.05 6.1（几乎就是锚定图本身）。照旧截末帧，就会「同一张脸」逐幕固化：
    ACT-03~06 四张首帧图两两差仅 5.5~14.9，而 ACT-02（无锚定）与它们差 58~62。

    做法：从 lo 到 t_end 每 1/8 秒抽一帧，与 anchor 比灰度差；M=最大差，
    thr=max(22, M*0.55)；从后往前找第一帧差 >= thr，那一刻就是新内容末刻。
    返回 (t 或 None, info)；t=None 时调用方**不要**再用锚定图抽帧（宁可不出首帧图）。
    """
    import cv2, numpy as np
    try:
        ag = cv2.imdecode(np.fromfile(anchor, dtype=np.uint8), cv2.IMREAD_COLOR)
    except Exception:
        ag = None
    if ag is None:
        return None, {"why": "anchor_unreadable"}
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", video],
                           capture_output=True, timeout=30)
        dur = float((r.stdout or b"0").decode().strip() or 0)
    except Exception:
        dur = 0.0
    if not dur or dur < 1.0:
        return None, {"why": "no_duration"}
    lo = 0.45
    t_hi = min(float(t_end or dur), dur - 0.02)
    if t_hi - lo < 0.8:
        return None, {"why": "too_short"}
    fps = 8.0
    tmpd = tempfile.mkdtemp(prefix="tailback_")
    try:
        try:
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", "%.3f" % lo, "-t",
                            "%.3f" % (t_hi - lo), "-i", video, "-vf", "fps=%g" % fps,
                            os.path.join(tmpd, "f%04d.png")], timeout=180, check=True)
        except Exception:
            return None, {"why": "grab_fail"}
        files = sorted(_glob.glob(os.path.join(tmpd, "f*.png")))
        if len(files) < 4:
            return None, {"why": "grab_fail"}
        seq = []
        for i, p in enumerate(files):
            im = cv2.imdecode(np.fromfile(p, dtype=np.uint8), cv2.IMREAD_COLOR)
            if im is None:
                continue
            seq.append((lo + i / fps, _gray_diff(im, ag)))
        if len(seq) < 4:
            return None, {"why": "grab_fail"}
        m = max(d for _t, d in seq)
        if m < 20.0:
            # 整段都和锚定图一个样 —— 这幕本身是废片，别把它传给下一幕
            return None, {"why": "all_similar", "M": round(m, 1), "thr": 0.0}
        thr = max(22.0, m * 0.55)
        t_new = None
        for t, d in reversed(seq):
            if d >= thr:
                t_new = t
                break
        if t_new is None:
            return None, {"why": "all_back", "M": round(m, 1), "thr": round(thr, 1)}
        # 新内容只存在于前 40% → 判据可疑（这幕几乎整段都在回落），宁可不出首帧图
        if t_new < t_hi * 0.40:
            return None, {"why": "all_back", "M": round(m, 1), "thr": round(thr, 1),
                          "t_new": round(t_new, 2)}
        return t_new, {"why": "ok", "M": round(m, 1), "thr": round(thr, 1),
                       "back": round(t_hi - t_new, 2), "n": len(seq)}
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)


def _trim_backfall_on():
    """片尾回落剪裁开关：`config/gen_settings.json` 的 `trim_backfall`，**默认 false = 保留原时长**。

    2026-10-27 用户要求「软件里看到的必须是 ComfyUI 出片的原始时长」（ACT-05 被剪成 3 秒
    就是这里剪的，不是传输截断），所以默认关掉。想恢复「剪掉糊回段」的老行为，把
    gen_settings.json 里 `"trim_backfall": true` 打开即可（每幕读取，不用重启）。
    无论开关如何，下一幕的首帧锚定图**仍然**按「新内容末刻」抽帧（_make_first），
    不做「整幕糊回同一张脸」的固化。
    """
    try:
        with open(GEN_SETTINGS_PATH, encoding="utf-8") as f:
            v = (json.load(f) or {}).get("trim_backfall", False)
    except Exception:
        return False
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "on", "yes")
    return bool(v)


def _trim_backfall(video, anchor=None, min_back=0.55, keep_pad=0.08):
    """剪掉片尾「被锚定图拽回去」的回落段，返回 (ok, info)。

    为什么（2026-10-26 用户拍板）：`AddGuide(frame_idx=0)` 把首帧钉成上一幕末帧后，
    末镜若与首镜同构图，模型会在片尾把画面**糊回开场画面**（ACT-03 实测片尾 1.84 秒
    灰度差回落到 5.6）。这段是废镜头；而下一幕是从「新内容末刻」起手的，接着播它
    等于视觉上倒回去。裁掉之后成片末帧≈下一幕首帧，接缝天然对齐。

    参照图：不传 anchor 时用**成片自己的第 0 帧**——锚定图就是本幕第 0 帧（实测差
    5.8），等价且不依赖外部文件，所以 tools/trim_backfall.py 离线也能用同一套判据。
    识别不到回落（整段回落 / 无回落 / 太短 / 回落不足 min_back）一律不动原文件。
    视频重编码一次（crf 18，视觉无损），校验时长与轨道数后才 os.replace。
    """
    if not video or not os.path.isfile(video):
        return False, {"why": "no_file"}
    if not _trim_backfall_on():
        return False, {"why": "disabled"}
    tmpd = tempfile.mkdtemp(prefix="trimback_")
    tmp_out = os.path.join(tmpd, "trim.mp4")
    try:
        # 1) 参照图
        anc = anchor
        if not anc or not os.path.isfile(anc):
            anc = os.path.join(tmpd, "f0.png")
            try:
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", "0", "-i", video,
                                "-frames:v", "1", anc], timeout=120, check=True)
            except Exception:
                return False, {"why": "anchor_fail"}
            if not os.path.isfile(anc):
                return False, {"why": "anchor_fail"}
        # 2) 找新内容末刻
        t_new, info = _tail_new_content_t(video, None, anc)
        if t_new is None:
            return False, info
        # 3) 时长与回落幅度
        try:
            r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                "-of", "default=nw=1:nk=1", video],
                               capture_output=True, timeout=30)
            dur = float((r.stdout or b"0").decode().strip() or 0)
        except Exception:
            return False, {"why": "no_duration"}
        if not dur or dur < 1.2:
            return False, {"why": "too_short"}
        keep = min(t_new + keep_pad, dur - 0.06)
        back = dur - keep
        if back < min_back:
            return False, {"why": "no_backfall", "back": round(back, 2)}
        if keep < 1.0:
            return False, {"why": "too_short_after", "keep": round(keep, 2)}
        # 4) 有没有音轨
        has_audio = False
        try:
            r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a",
                                "-show_entries", "stream=index", "-of", "csv=p=0", video],
                               capture_output=True, timeout=30)
            has_audio = bool((r.stdout or b"").strip())
        except Exception:
            pass
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", video, "-t", "%.3f" % keep,
               "-c:v", "libx264", "-crf", "18", "-preset", "veryfast",
               "-pix_fmt", "yuv420p"]
        cmd += (["-c:a", "aac", "-b:a", "160k"] if has_audio else ["-an"])
        cmd += ["-movflags", "+faststart", tmp_out]
        try:
            subprocess.run(cmd, timeout=600, check=True)
        except Exception as fe:
            return False, {"why": "encode_fail", "err": str(fe)[:120]}
        # 5) 校验：时长、帧数
        # ⚠️ 必须分两次 ffprobe：把 `stream=nb_read_frames` 和 `format=duration` 塞进同一条
        # 命令时，输出顺序是「**帧数在前**、时长在后」（实测 124 / 5.166667），
        # 老代码按「时长在前」解析 → 每次都判成时长不匹配 → verify_fail → 静默不裁剪。
        # 2026-10-26 ACT-19 就是这么漏掉的（片尾 1.39s 回落段没剪）。
        def _meta(p):
            d, nf = 0.0, 0
            try:
                r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                    "format=duration", "-of", "default=nw=1:nk=1", p],
                                   capture_output=True, timeout=60)
                d = float((r.stdout or b"0").decode().strip().split()[0] or 0)
            except Exception:
                d = 0.0
            try:
                r = subprocess.run(["ffprobe", "-v", "error", "-count_frames",
                                    "-select_streams", "v:0", "-show_entries",
                                    "stream=nb_read_frames", "-of", "default=nw=1:nk=1", p],
                                   capture_output=True, timeout=180)
                nf = int((r.stdout or b"0").decode().strip().split()[0] or 0)
            except Exception:
                nf = 0
            return d, nf
        nd, nf = _meta(tmp_out)
        if nf <= 0 or abs(nd - keep) > 0.20:
            return False, {"why": "verify_fail", "got": round(nd, 2), "want": round(keep, 2)}
        os.replace(tmp_out, video)
        return True, {"why": "ok", "keep": round(keep, 2), "back": round(back, 2),
                      "old": round(dur, 2), "new": round(nd, 2), "frames": nf,
                      "t_new": round(t_new, 2)}
    except Exception as e:
        return False, {"why": "exception", "err": str(e)[:140]}
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)


def _grab_sharp_frame(video, t_end, dst, max_back=0.32, tol=0.75):
    """结尾附近取 3 个候选帧（末帧 / -½·max_back / -max_back），**优先要最新那一帧**。

    老做法是「谁的拉普拉斯方差最大就用谁」，为了躲开片尾运动模糊会往回退 0.3 秒。
    但跨幕衔接用的正是抽出来的这张图：退太多，图与上一幕末帧就不是同一画面了
    （2026-10-26 实测 ACT-07 → ACT-08：图取自片尾 -0.24s，与末帧灰度差 36.34，
    下一幕从这张图起画，拼接处画面会「倒退」一下）。
    现在改成从最新往最早扫，锐度达到窗口内最锐帧 `tol` 倍就直接用最新帧，
    只有最新帧明显糊了才退到前一拍。`_make_first` 传 max_back=0.10 让接缝更紧。
    候选时间按视频实际时长钳制，探不到时长时兜底取第一帧。
    """
    import tempfile
    dur = None
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", video],
                           capture_output=True, timeout=30)
        dur = float((r.stdout or b"0").decode().strip() or 0)
    except Exception:
        dur = None
    if dur and dur > 0.2:
        # t_end 可能来自分镜时长（如 5.0s）而成片实际 5.17s：只要它已经落在片尾附近
        # （差 ≤0.5s），就以真实片尾为准。否则候选帧永远够不到最后一帧，
        # 锚定图就比上一幕末帧早 0.15s，拼接处又会「倒退」一下。
        if 0 <= (dur - t_end) <= 0.5:
            t_end = dur - 0.02
        else:
            t_end = min(t_end, dur - 0.02)
        cands = [max(0.02, t_end - d) for d in (max_back, max_back * 0.5, 0.0)]
    else:
        cands = [t_end, 0.0]
    tmpd = tempfile.mkdtemp(prefix="tailpick_")
    scored = []          # [(t, path, sharpness)]，按 cands 顺序＝最早 → 最新
    try:
        for i, t in enumerate(cands):
            p = os.path.join(tmpd, "c%d.png" % i)
            try:
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", "%.3f" % t,
                                "-i", video, "-frames:v", "1", p], timeout=120, check=True)
            except Exception:
                continue
            if not os.path.isfile(p):
                continue
            v = _frame_sharpness(p)   # <0 = 解码失败，视为无效帧
            if v < 0:
                continue
            scored.append((t, p, v))
        if not scored:
            return False, -1.0
        top = max(x[2] for x in scored)
        pick = scored[-1]                     # 默认最新帧
        for item in reversed(scored):         # 最新 → 最早
            if item[2] >= top * tol:
                pick = item
                break
        shutil.copy2(pick[1], dst)
        return True, pick[2]
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)


def _enhance_png(dst, target_short=1152):
    """尾帧增强（原位覆盖）：原分辨率细锐 + 局部对比度 → Lanczos 放大 → 轻锐。

    源是 0.6MP 视频帧（1056×608），CRF10 编码伪影很少，模糊主要来自
    低分辨率与生成式运动模糊。返回 (ok, 同口径清晰度)：把结果缩回原尺寸
    再算拉普拉斯方差，与增强前的分数可直接对比。
    """
    try:
        import cv2, numpy as np
        img = cv2.imdecode(np.fromfile(dst, dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return False, 0.0
        h, w = img.shape[:2]
        # 1) 原分辨率细锐（保边缘）+ 大半径局部对比度
        b1 = cv2.GaussianBlur(img, (0, 0), 1.2)
        img = cv2.addWeighted(img, 1.55, b1, -0.55, 0)
        b2 = cv2.GaussianBlur(img, (0, 0), 8)
        img = cv2.addWeighted(img, 1.22, b2, -0.22, 0)
        # 2) Lanczos 放大到目标短边，再补一轮轻锐抵消插值软化
        if min(h, w) < target_short:
            s = target_short / float(min(h, w))
            img = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_LANCZOS4)
            b3 = cv2.GaussianBlur(img, (0, 0), 1.8)
            img = cv2.addWeighted(img, 1.35, b3, -0.35, 0)
        ok, buf = cv2.imencode(".png", img, [int(cv2.IMWRITE_PNG_COMPRESSION), 4])
        if not ok:
            return False, 0.0
        with open(dst, "wb") as fo:
            fo.write(buf.tobytes())
        # 同口径评分：缩回原尺寸算方差
        chk = cv2.resize(img, (w, h), interpolation=cv2.INTER_AREA)
        v = cv2.Laplacian(cv2.cvtColor(chk, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var()
        return True, round(v, 1)
    except Exception:
        return False, 0.0


def _upscale_comfy(src, dst, port="8188", target_short=1152):
    """用 ComfyUI 的 Real-ESRGAN x4 做真超分；任何一步失败返回 False（调用方退回 cv2 增强）。"""
    try:
        import requests as rq, cv2, numpy as np
        base = "http://127.0.0.1:%s" % port
        img = cv2.imdecode(np.fromfile(src, dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return False
        h, w = img.shape[:2]
        tw = int(w * target_short / min(h, w))
        th = int(h * target_short / min(h, w))
        with open(src, "rb") as f:
            up = rq.post(base + "/upload/image",
                         files={"image": (os.path.basename(src), f, "image/png")},
                         params={"overwrite": "true"}, timeout=60)
        if up.status_code != 200:
            return False
        name = up.json().get("name")
        # 自动选可用放大模型：优先 Real-ESRGAN x4，回退 4x-UltraSharp
        model = None
        try:
            oi = rq.get(base + "/object_info/UpscaleModelLoader", timeout=10).json()
            opts = oi["UpscaleModelLoader"]["input"]["required"]["model_name"][1]["options"]
            for cand in ("RealESRGAN_x4plus.pth", "4x-UltraSharp.pth"):
                if cand in opts:
                    model = cand
                    break
        except Exception:
            model = "RealESRGAN_x4plus.pth"
        if not model:
            return False
        wf = {
            "1": {"class_type": "LoadImage", "inputs": {"image": name}},
            "2": {"class_type": "UpscaleModelLoader", "inputs": {"model_name": model}},
            "3": {"class_type": "ImageUpscaleWithModel",
                  "inputs": {"upscale_model": ["2", 0], "image": ["1", 0]}},
            "4": {"class_type": "ImageScale",
                  "inputs": {"image": ["3", 0], "upscale_method": "lanczos",
                             "width": tw, "height": th, "crop": "disabled"}},
            "5": {"class_type": "SaveImage", "inputs": {"images": ["4", 0],
                                                        "filename_prefix": "tailframe_enhance"}},
        }
        r = rq.post(base + "/prompt", json={"prompt": wf}, timeout=30)
        if r.status_code != 200:
            return False
        pid = r.json().get("prompt_id")
        for _ in range(90):
            time.sleep(2)
            hst = rq.get(base + "/history/" + pid, timeout=15).json()
            if pid not in hst:
                continue
            if (hst[pid].get("status") or {}).get("status_str") == "error":
                return False
            ims = ((hst[pid].get("outputs") or {}).get("5") or {}).get("images") or []
            if not ims:
                continue
            im = ims[0]
            v = rq.get(base + "/view", params={"filename": im["filename"],
                                               "subfolder": im.get("subfolder", ""),
                                               "type": im.get("type", "output")}, timeout=60)
            if v.status_code != 200 or len(v.content) < 5000:
                return False
            ok, buf = cv2.imencode(".png", cv2.imdecode(np.frombuffer(v.content, np.uint8),
                                                        cv2.IMREAD_COLOR),
                                   [int(cv2.IMWRITE_PNG_COMPRESSION), 4])
            if not ok:
                return False
            with open(dst, "wb") as fo:
                fo.write(buf.tobytes())
            return True
        return False
    except Exception:
        return False


def _placeholder_scan():
    _ensure_loaded()
    data = STATE["data"] or {}
    acts = data.get("acts") or []
    vids = _archive_videos()
    dur = {int(a.get("no") or 0): (round(tc(a.get("end")) - tc(a.get("start")), 2) or 5.0) for a in acts}
    out = []
    for a in acts:
        no = int(a.get("no") or 0)
        for i, r in enumerate(a.get("refs") or []):
            if not str(r).startswith("需补"):
                continue
            prev = no - 1
            cand = vids.get(prev)
            item = {"no": no, "slot": i + 1, "note": str(r), "prev": prev,
                    "title": a.get("title"), "video": None, "t": None, "fillable": False}
            if cand:
                f, labels = cand
                pos = labels.index(prev)
                t = max(0.05, sum(dur.get(x, 5.0) for x in labels[:pos + 1]) - 0.05)
                item.update({"video": f, "t": round(t, 2), "fillable": True})
            out.append(item)
    return out


ENHANCE_INSTRUCTION = ("保持画面构图、人物、服装、光线完全不变，仅提升清晰度与细节，"
                       "去除模糊和噪点，不要改变任何内容，不要新增元素")


# 尾帧清晰化策略：
#   local  只做确定性放大 + 轻锐（像素不重绘，衔接最稳）—— 默认
#   online 走线上生成式重绘（更锐，但会重新合成像素，接进下一幕后画面必漂）
# 可用环境变量 MMH3_TAIL_ENHANCE=online 切回旧行为。
TAIL_ENHANCE_MODE = (os.environ.get("MMH3_TAIL_ENHANCE") or "local").strip().lower()


def _enhance_frame_file(dst):
    """按当前引擎清晰化一帧（原位覆盖）。返回 (ok, 用什么引擎)"""
    eng, prov, key, _err = _resolve_engine()
    if TAIL_ENHANCE_MODE == "online" and eng == "online" and key:
        ok, raw, _msg = _online_edit(dst, ENHANCE_INSTRUCTION, prov, key)
        if ok and raw:
            try:
                with open(dst, "wb") as f:
                    f.write(raw)
                return True, "online:%s" % prov
            except Exception:
                pass
    if _upscale_comfy(dst, dst):
        _enhance_png(dst)
        return True, "local:Real-ESRGAN"
    _enhance_png(dst)
    return True, "local:cv2"


def _fill_tail_slot(act, prev_no, video_path, t_end):
    """把上一幕成片末帧清晰化后填进本幕的尾帧槽（原位刷新，不新增资产）。

    槽位判定：先找「需补」占位；没有占位但已有尾帧条目时，**复用那条的 key 原地覆盖**
    —— 这样重渲上一幕后，下一幕的尾帧会被刷新而不是被无视或堆一堆孤儿图。

    返回 (ok, key 或 None, 原因)。渲染 worker 与手动补尾帧共用。
    """
    refs = act.get("refs") or []
    slot, key = None, None
    for i, r in enumerate(refs):
        if str(r).startswith("需补"):
            slot = i
            break
    if slot is None:
        for i, r in enumerate(refs):
            s = str(r)
            if any(w in s for w in _TAIL_WORDS):
                slot = i
                key = s.split("：")[0].split(":")[0].strip() or None
                break
    if slot is None:
        return False, None, "没有尾帧槽位"
    data = STATE["data"] or {}
    root = STATE.get("root") or DEFAULT_ROOT
    adir = os.path.join(root, "assets")
    os.makedirs(adir, exist_ok=True)
    key = key or _next_asset_key(data)
    dst = os.path.join(adir, key + ".png")
    ok, _v = _grab_sharp_frame(video_path, t_end, dst)
    if not ok:
        return False, None, "抽帧失败"
    ok2, how = _enhance_frame_file(dst)
    if not ok2:
        return False, None, "清晰化失败"
    data.setdefault("assets", {})[key] = key + ".png"
    _amap_mut(data)[key] = {
        "name": "ACT-%02d 末帧" % prev_no, "type": "other",
        "desc": "上一幕末帧，作本幕首帧衔接参考"}
    refs[slot] = "%s：上段尾帧（ACT-%02d 末帧画面）" % (key, prev_no)
    old = {m.get("key"): m for m in (act.get("refs_meta") or []) if isinstance(m, dict)}
    nm = []
    for j, rr in enumerate(refs):
        kk = str(rr).split("：")[0].split(":")[0].strip()
        base = old.get(kk) or {}
        nm.append({"slot": j + 1, "key": kk, "role": base.get("role", "other"),
                   "note": base.get("note") or (str(rr).split("：", 1)[1] if "：" in str(rr) else kk)})
    act["refs_meta"] = nm
    # 提示词里的编号必须写「真实槽位号」，不是 refs 长度 —— 尾帧槽不在末尾时两者不同，
    # 写错就会让模型去引用另一张图（管线只按 <Picture N> / @Picture N 对槽）。
    slot_no = next((m["slot"] for m in nm if m["key"] == key), len(refs))
    if key not in (act.get("prompt") or ""):
        # 重填尾帧会换新的图片N，旧衔接句里的编号就失效了 —— 先剔掉旧的再追加，防重复/防错号。
        # 2026-10-26 修：旧版只剔「首帧衔接：」/「[Frame continuity]」开头的行，可本地语法的
        #   <Subject 4>是上一幕尾帧，也是本幕的开场状态，from <Picture 4>
        # 没有那个前缀，剔不掉 → 结果一句对的 + 一句 @图片N 并存，模型收到两份互相冲突的指令。
        # 现在凡「含尾帧字样 + 图片引用」的行一律先剔掉，再统一写本地语法（<Picture N>）。
        _pl = []
        for ln in (act.get("prompt") or "").splitlines():
            _s = ln.lstrip()
            if _s.startswith("[Frame continuity]") or _s.startswith("首帧衔接："):
                continue
            if "尾帧" in _s and ("from <Picture" in _s or "@图片" in _s or "@Picture" in _s):
                continue
            _pl.append(ln)
        _pb = "\n".join(_pl).rstrip()
        if zh_ratio(_pb) >= 0.15:
            # K 必须取本幕现有最大 Subject 编号 + 1，撞号会让模型把尾帧图当成别的角色。
            _k = 1 + max([int(x) for x in re.findall(r"<Subject\s*(\d+)", _pb)] or [0])
            act["prompt"] = _pb + (
                "\n\n首帧衔接：<Subject %d>是上一幕尾帧，也是本幕的开场状态，from <Picture %d>；"
                "本幕第一帧沿用它的构图、光线与人物位置，从静到动自然开始。" % (_k, slot_no))
        else:
            act["prompt"] = _pb + \
                ("\n[Frame continuity] previous act tail frame from <Picture %d>; "
                 "keep its composition and lighting on the first frame, then ease into motion." % slot_no)
    try:
        path = STATE.get("path") or ""
        if path.lower().endswith(".json"):
            _backup_json(path)
            _write_json(path, data)
    except Exception as e:
        return True, key, "写盘失败：%s" % e
    _make_thumb(dst, key)
    return True, key, how


@app.get("/api/placeholder/scan")
def api_placeholder_scan():
    items = _placeholder_scan()
    return {"ok": True, "items": items, "total": len(items),
            "fillable": sum(1 for x in items if x["fillable"])}


@app.post("/api/placeholder/fill")
def api_placeholder_fill(req: PlaceholderFillReq):
    if RENDER["running"]:
        return {"ok": False, "msg": "渲染进行中，暂不能补"}
    _ensure_loaded()
    data = STATE["data"] or {}
    acts = data.get("acts") or []
    root = STATE.get("root") or DEFAULT_ROOT
    adir = os.path.join(root, "assets")
    os.makedirs(adir, exist_ok=True)
    vids = _archive_videos()
    dur = {int(a.get("no") or 0): (round(tc(a.get("end")) - tc(a.get("start")), 2) or 5.0) for a in acts}
    want = set(int(x) for x in (req.acts or []))

    def next_key():
        mx = 0
        for k in (data.get("assets") or {}):
            m = re.match(r"^图片(\d+)$", str(k))
            if m:
                mx = max(mx, int(m.group(1)))
        return "图片%d" % (mx + 1)

    # 上一幕按「幕表顺序」取，不假设编号连号（换包后编号可能跳号/重排）
    prev_map, _last = {}, None
    for _a in sorted(acts, key=lambda x: int(x.get("no") or 0)):
        _n = int(_a.get("no") or 0)
        if _last is not None:
            prev_map[_n] = _last
        _last = _n

    done, skip = [], []
    touched = False
    for a in acts:
        no = int(a.get("no") or 0)
        if want and no not in want:
            continue
        if not any(str(r).startswith("需补") for r in (a.get("refs") or [])):
            continue
        prev = prev_map.get(no)
        if prev is None:
            skip.append({"no": no, "reason": "本段第一幕，没有上一幕可抽"})
            continue
        cand = vids.get(prev)
        if not cand:
            skip.append({"no": no, "reason": "上一幕 ACT-%02d 还没有成片" % prev})
            continue
        f, labels = cand
        if prev not in labels:
            skip.append({"no": no, "reason": "ACT-%02d 的成片不在这一集，抽不到末帧" % prev})
            continue
        pos = labels.index(prev)
        t = max(0.05, sum(dur.get(x, 5.0) for x in labels[:pos + 1]) - 0.05)
        ok, key, how = _fill_tail_slot(a, prev, f, t)
        if ok:
            done.append({"no": no, "key": key, "from": "ACT-%02d" % prev, "how": how})
            touched = True
        else:
            skip.append({"no": no, "reason": how})

    if touched:
        path = STATE.get("path") or ""
        try:
            if path.lower().endswith(".json"):
                _backup_json(path)
                _write_json(path, data)
        except Exception as e:
            return {"ok": False, "msg": "补齐成功但写盘失败：%s" % e}
    return {"ok": True, "done": done, "skip": skip,
            "msg": "已补 %d 处，跳过 %d 处" % (len(done), len(skip))}


@app.post("/api/placeholder/enhance")
def api_placeholder_enhance():
    """对已补齐的尾帧重新抽帧（选最清晰候选帧）并锐化放大，原位覆盖。"""
    if RENDER["running"]:
        return {"ok": False, "msg": "渲染进行中，暂不能处理"}
    _ensure_loaded()
    data = STATE["data"] or {}
    acts = data.get("acts") or []
    root = STATE.get("root") or DEFAULT_ROOT
    adir = os.path.join(root, "assets")
    vids = _archive_videos()
    dur = {int(a.get("no") or 0): (round(tc(a.get("end")) - tc(a.get("start")), 2) or 5.0) for a in acts}
    pat = re.compile(r"^([^：]+)：上段尾帧（ACT-(\d+) 末帧画面）")
    done, skip = [], []
    for a in acts:
        for r in (a.get("refs") or []):
            m = pat.match(str(r))
            if not m:
                continue
            key, prev = m.group(1), int(m.group(2))
            no = int(a.get("no") or 0)
            cand = vids.get(prev)
            if not cand:
                skip.append({"key": key, "reason": "ACT-%02d 无成片" % prev})
                continue
            f, labels = cand
            if prev not in labels:
                skip.append({"key": key, "reason": "ACT-%02d 的成片不在这一集" % prev})
                continue
            pos = labels.index(prev)
            t = max(0.05, sum(dur.get(x, 5.0) for x in labels[:pos + 1]) - 0.05)
            dst = os.path.join(adir, key + ".png")
            if not os.path.isfile(dst):
                skip.append({"key": key, "reason": "资产文件缺失"})
                continue
            before = _frame_sharpness(dst)
            ok, _v = _grab_sharp_frame(f, t, dst)
            if not ok:
                skip.append({"key": key, "reason": "抽帧失败"})
                continue
            # 先试 ComfyUI Real-ESRGAN 真超分；成功后只补锐化，失败退回 cv2 增强
            sr = _upscale_comfy(dst, dst)
            if sr:
                ok2, after = _enhance_png(dst)
                if not ok2:
                    after = None
            else:
                ok2, after = _enhance_png(dst)
            if not ok2:
                skip.append({"key": key, "reason": "增强失败"})
                continue
            _make_thumb(dst, key)
            done.append({"key": key, "act": no, "prev": prev, "sr": sr,
                         "before": round(before, 1), "after": after})
    # 跳过原因聚合，避免刷屏
    agg = {}
    for s in skip:
        agg[s["reason"]] = agg.get(s["reason"], 0) + 1
    skip_out = [{"reason": k, "count": v} for k, v in sorted(agg.items(), key=lambda x: -x[1])]
    return {"ok": True, "done": done, "skip": skip_out,
            "msg": "已增强 %d 张，跳过 %d 张" % (len(done), len(skip))}


@app.get("/api/assets")
def api_assets():
    """资产选择器数据：key / 名称 / 类型

    画布出片期间 STATE 指向画布虚拟剧集，这里必须读真实剧集，
    否则素材库会突然变成 0 张（实测前端就以为"资产丢了"）。
    """
    _ensure_loaded()
    meta = _amap(STATE.get("data") or {})
    fmap = _asset_map()          # key → 磁盘文件；缺图的 key 不会出现在这里
    out = []
    for k, v in meta.items():
        v = v or {}
        out.append({"key": k, "name": v.get("name") or k,
                    "type": v.get("type") or "other",
                    "has": bool(fmap.get(k))})
    return {"ok": True, "items": out,
            "missing": sum(1 for x in out if not x["has"])}


# ---------------- 渲染执行器（真实接线）----------------
class RenderReq(BaseModel):
    segment: int = 0            # 只渲这一段（0=全部已加载）
    acts: list = []             # 或指定幕标签 ["ACT-01", ...]（优先级高于 segment）
    comfy_port: str = "8188"
    params: dict = {}
    force: bool = False         # 忽略断点续传，强制重渲
    ignore_strata: bool = False # 明知本机 Strata 在跑也要启动本地渲染（默认阻止）


def _asset_dirs(root=None, json_path=None):
    """资产图可能落的位置

    豆包出的包结构不统一：有的把图放 assets/，有的藏在 build/assets_staging/。
    分镜 JSON 在 build/ 里时，图也可能跟着在 build/ 下。

    root / json_path 显式传入时**完全不读 STATE** —— 画布子系统靠这两个参数
    在自己的目录里找图，不再需要临时切换全局状态。
    """
    root = (STATE.get("root") or DEFAULT_ROOT) if root is None else root
    cands = [
        os.path.join(root, "assets"),
        os.path.join(root, "build", "assets"),
        os.path.join(root, "assets_staging"),
        os.path.join(root, "build", "assets_staging"),
    ]
    p = (STATE.get("path") or "") if json_path is None else json_path
    if p:
        d = os.path.dirname(p)
        cands += [os.path.join(d, "assets"), os.path.join(d, "assets_staging")]
    seen, out = set(), []
    for c in cands:
        k = os.path.abspath(c).lower()
        if k in seen or not os.path.isdir(c):
            continue
        seen.add(k)
        out.append(c)
    return out


def _key_cn_name(data=None):
    """资产 key → 中文名

    `assets_meta.name` 里常是英文（Chu Ye），中文名只在 `refs_meta.note`（图片1：楚夜）里，
    取出现次数最多的那个。出图工具常把文件存成「中文名_随机码.png」，靠它才能对上。
    data 显式传入时不读 STATE（画布子系统）。
    """
    from collections import Counter
    d = (STATE.get("data") or {}) if data is None else (data or {})
    bag = {}
    for a in d.get("acts") or []:
        for rm in (a.get("refs_meta") or []):
            k = rm.get("key")
            if not k:
                continue
            nm = str(rm.get("note") or "").strip()
            if nm:
                bag.setdefault(k, Counter())[nm] += 1
    return {k: c.most_common(1)[0][0] for k, c in bag.items() if c}


def _asset_map(dirs=None, data=None):
    """资产 key → 本地文件路径

    三级匹配，越往后越松，但都保证「一个 key 只落一个文件」：
      1. assets 里登记的文件名（图片16.png）
      2. key 本身 + 常见扩展名（图片16.jpg）
      3. 资产中文名出现在文件名里（唐小满_c4e8.png）—— 豆包/生图工具常这么存

    dirs / data 显式传入时完全不读 STATE（画布子系统用）。
    """
    out = {}
    dirs = _asset_dirs() if dirs is None else dirs
    if not dirs:
        return out

    files = []
    for d in dirs:
        try:
            for fn in os.listdir(d):
                p = os.path.join(d, fn)
                if os.path.isfile(p) and os.path.splitext(fn)[1].lower() in (".png", ".jpg", ".jpeg", ".webp"):
                    files.append((fn, p))
        except Exception:
            pass

    amap = ((STATE.get("data") or {}) if data is None else (data or {})).get("assets") or {}
    cn_map = _key_cn_name(data)
    keys = list(amap.keys()) + [k for k in _amap(data) if k not in amap]
    for k in keys:
        # 1) 登记的文件名
        fn = amap.get(k)
        if fn:
            for d in dirs:
                p = os.path.join(d, str(fn))
                if os.path.isfile(p):
                    out[k] = p
                    break
        if k in out:
            continue
        # 2) key + 扩展名
        for d in dirs:
            hit = ""
            for ext in (".png", ".jpg", ".jpeg", ".webp"):
                p = os.path.join(d, k + ext)
                if os.path.isfile(p):
                    hit = p
                    break
            if hit:
                out[k] = hit
                break
        if k in out:
            continue
        # 3) 中文名出现在文件名里（要求 ≥2 字，且去掉「：书桌、监控墙」这类补充说明）
        cn = re.sub(r"[：:，,、].*$", "", cn_map.get(k) or "").strip()
        if len(cn) >= 2:
            for fname, p in files:
                if cn in os.path.splitext(fname)[0]:
                    out[k] = p
                    break
    return out


def dialogue_line(d):
    """把一条台词（dict 或 str）整理成「说话人：台词」"""
    if isinstance(d, dict):
        sp = str(d.get("speaker") or "").strip()
        tx = str(d.get("text") or "").strip()
        if sp and sp not in ("旁白", "narrator", "Narrator"):
            return "%s：%s" % (sp, tx) if tx else ""
        return tx
    return str(d or "").strip()


def dialogue_lines(dialogue):
    out = []
    for d in (dialogue or []):
        s = dialogue_line(d)
        if s:
            out.append(s)
    return out


def zh_ratio(s):
    """中文占比（只看文字，不算标点/空白）"""
    s = s or ""
    zh = sum(1 for c in s if "\u4e00" <= c <= "\u9fff")
    word = sum(1 for c in s if c.isascii() and c.isalpha())
    return zh / float(zh + word) if (zh + word) else 0.0


SILENT_NOTE = ("本幕无人说话：所有角色闭口不言、不做口型，只有环境声与物理声"
               "（风声、脚步、衣物摩擦、器物轻响），禁止任何对白、旁白、内心独白。")

_DLG_HEAD = ("本幕台词（唯一允许念出的内容。只念 <d> 里的中文，"
             "角色名、括号、says、语言标记都不要念）：")

_ANNOT_RE = re.compile(r"（[^）]{0,8}）|\([^)]{0,8}\)|【[^】]{0,8}】|\[[^\]]{0,8}\]")


def _h3_dialogue_lines(act):
    """把 dialogue 写成 H3 官方格式：`角色 (S1) says: <d>[Chinese]台词</d>`

    H3 只念 <d> 里的内容。写成「角色：台词」或「他说：『…』」这类，
    标注会被一起念出来；完全没有 <d> 时，模型会按正文语义自己编台词。
    """
    ids = {}
    out = []
    for d in (act.get("dialogue") or []):
        if isinstance(d, dict):
            spk = str(d.get("speaker") or "").strip()
            txt = str(d.get("text") or "").strip()
        else:
            spk, txt = "", str(d or "").strip()
        # 去掉会被念出来的标注，保留标点（标点是断句依据）
        txt = _ANNOT_RE.sub("", txt).strip()
        txt = re.sub(r"^[^：:]{1,6}[：:]\s*", "", txt)   # 误写成「角色：台词」时剥掉前缀
        if not txt:
            continue
        spk = _ANNOT_RE.sub("", spk).strip() or "角色"
        sid = ids.get(spk)
        if not sid:
            sid = "S%d" % (len(ids) + 1)
            ids[spk] = sid
        lang = "English" if (zh_ratio(txt) < 0.15) else "Chinese"
        out.append("%s (%s) says: <d>[%s]%s</d>" % (spk, sid, lang, txt))
    return out


def prompt_with_dialogue(act, prompt):
    """把台词按 H3 官方 `<d>` 格式并入提示词。

    规则来自原版 V6.x 的实测结论：
    - 台词只能出现在 `<d>[语言]原文</d>` 里，角色名与 (S1) 标识写在 `<d>` 外面；
    - `<d>` 内不要写「角色：」「（低声）」这类标注，否则会被念出来；
    - 台词单一语言，中英混排必读乱；
    - **没有台词时必须显式声明「本幕无人说话」**，否则模型会按"盘问/说笑"等
      语义自己编一段台词（实测翻车）。
    """
    p = prompt or ""
    if "<d>" in p:                      # 已经是官方格式，不重复注入
        return p, []
    lines = _h3_dialogue_lines(act)
    if not lines:
        if zh_ratio(p) >= 0.15 and "无人说话" not in p:
            return p.rstrip() + "\n\n" + SILENT_NOTE, []
        return p, []
    body = "\n".join(lines)
    add = [ln for ln in lines if ln.split("<d>", 1)[-1] not in p]
    if not add:
        return p, []
    return p.rstrip() + "\n\n" + _DLG_HEAD + "\n" + body, add
    if "【台词】" in (prompt or "") or zh_ratio(prompt) < 0.15:
        return prompt, []
    add = [ln for ln in lines if (ln.split("：", 1)[-1] or ln) not in (prompt or "")]
    if not add:
        return prompt, []
    body = "\n".join("- " + ln for ln in add)
    tail = ("\n\n【台词】角色对白用中文念出，口型与收音按中文对白处理：\n" + body)
    return (prompt or "").rstrip() + tail, add


AUTO_META_MARK = "<!-- oubu-auto-meta -->"


def _render_meta_html(data=None, ep_key=None):
    """渲染器内部入参：一个内嵌 storyboardMeta 的 HTML。

    编译模块的 batch_render_pipeline 只认这条入参（传空列表会静默不出片），
    但它读到的数据必须==当前 JSON。所以这里把它降级成「编译产物」：
    每次渲染都从 JSON 现场写到系统临时目录，逐次覆盖；
    绝不读、也不写剧集目录里的任何 HTML。JSON 是唯一事实来源。

    ep_key：临时目录名。不传则取当前剧集的目录名（原有行为）。
    画布子系统显式传自己的 key，不读 STATE。
    """
    data = data if isinstance(data, dict) else (STATE.get("data") or {})
    if not (data or {}).get("acts"):
        raise RuntimeError("分镜 JSON 里没有 acts，无法装配渲染参数")

    key = re.sub(r'[\\/:*?"<>|]+', "_", ep_key or _ep_key())[:60] or "默认"
    d = os.path.join(tempfile.gettempdir(), "oubu_render_meta", key)
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, "storyboard_meta.html")

    meta = {
        "meta": data.get("meta") or {},
        "assets": data.get("assets") or {},
        "assets_meta": _amap(data),
        "acts": data.get("acts") or [],
    }
    tmp = dst + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("<!doctype html>\n%s\n<html><head><meta charset=\"utf-8\">"
                    "<title>%s</title></head>\n<body>\n"
                    "<script>\nconst storyboardMeta = %s;\n</script>\n"
                    "</body></html>\n"
                    % (AUTO_META_MARK, key, json.dumps(meta, ensure_ascii=False)))
        os.replace(tmp, dst)
        return dst
    except Exception as e:
        raise RuntimeError("生成渲染入参失败：%s" % e)


# 编译后的管线用这组关键词判定「这条 ref 是尾帧/首帧接力图」（ui/layout.py 第 2771 行）。
# 命中后它**只**认两个来源：本批上一步的 last_frame_server，或 render_progress 里上幕的记录；
# 两者都空就 continue 丢弃，绝不回落到资产表 —— 所以尾帧图只能通过第 32 个位置参数
# init_tail_frame_img 送进去，塞在 refs 里没用。
_TAIL_WORDS = ("尾帧", "首帧", "续接", "上段", "上一幕")


def _tail_img_for(act):
    """本幕的尾帧图本地路径（送进 init_tail_frame_img），没有则 None"""
    try:
        amap = _asset_map()
        for r in (act.get("refs") or []):
            s = str(r)
            if not any(w in s for w in _TAIL_WORDS):
                continue
            k = s.split("：")[0].split(":")[0].strip()
            p = amap.get(k)
            if p and os.path.isfile(p):
                return p
    except Exception:
        pass
    return None


# ── 首帧锚定（2026-10-26）────────────────────────────────────────────────
# 根因：MiniMaxH3ReferenceToVideo 的 ref_images 只是「参考条件」，它随每个采样步参与
# 生成，但**没有帧位置**（comfy_extras/nodes_minimax_h3.py:296 只把图 encode 成 ref_block，
# 没有任何 resolved_frame_index）。所以把上一幕末帧塞进 ref 槽，它永远不会落在本幕第 0 帧，
# 而是整段被它牵着走 —— 实测「成片最后一帧 vs 注入图」灰度差 3.7~24.9（几乎同图），
# 「首帧 vs 注入图」14~59（差很远）。这就是「每幕结尾都是同一张画」+ 逐幕传染的来源。
# 官方节点里唯一能指定帧位置的是 MiniMaxH3AddGuide(frame_idx=...)：它把图编码成
# keyframe latent 挂进 conditioning，被 sampler 当硬约束。frame_idx=0 即真·首帧。
# 所以：尾帧图不再占 refs 槽，改为 抽帧 → 存 <剧集>/_first/ACT-xx.png → 上传 →
# 在 /prompt 提交前插 AddGuide。链路与管线字节码零冲突。
_FIRST_SUB = "_first"
_CUR_GUIDE = [None]          # 本幕要锚成第 0 帧的 ComfyUI 图片名；None = 不锚定
_GUIDE_NODE_OK = [None]      # ComfyUI 是否有 MiniMaxH3AddGuide（None=未查）
# latent 片段续接（2026-12-21）：上一幕最后 K 帧的 ComfyUI 图片名列表（按时间先后）。
# 非空时 AddGuide 用 ImageBatch 串成多帧片段贴在 frame 0..K-1，优先于单帧首帧。
_CUR_CLIP = [[]]


def _anchor_dir():
    """本集首帧锚定图目录（<剧集>/_first）。

    注意：不要叫 `_first_dir`——第 15 行已有一个 `_first_dir(*cands)` 负责「从候选里挑第一个
    存在的目录」（给 SKILL_SRC_DIRS 用）。同名会把那个覆盖掉，`/api/spec/skillpack` 直接 500。
    """
    root = STATE.get("root") or DEFAULT_ROOT
    d = os.path.join(root, _FIRST_SUB)
    os.makedirs(d, exist_ok=True)
    return d


def _first_p(no):
    """本幕的首帧锚定图本地路径，没有则 None"""
    p = os.path.join(_anchor_dir(), "ACT-%02d.png" % int(no))
    return p if os.path.isfile(p) else None


def _drop_stale_first(no):
    """删掉本幕残留的首帧锚定图（换人/换场后它只会把错的人再带回来）。

    文件不存在、被占用都当无事发生 —— 这只是清理，不该让渲染流程报错。
    真正的拦截在 _fp 取值处，这里只是不留垃圾。
    """
    try:
        p = os.path.join(_anchor_dir(), "ACT-%02d.png" % int(no))
        if os.path.isfile(p):
            os.remove(p)
            RENDER["messages"].append("🧽 已删除过期的首帧锚定图 ACT-%02d.png" % int(no))
    except Exception:
        pass


def _scene_keys(act):
    """本幕引用的场景资产 key 集合，用来判「跨场景」。

    优先读 refs_meta 的 role=scene；老包没有 refs_meta 时退回 assets_meta 的 type，
    再不行按 refs 里的中文名兜底（「场景」「空镜」出现即视为场景资产）。
    """
    ks = set()
    for m in (act or {}).get("refs_meta") or []:
        try:
            if str(m.get("role") or "").lower() == "scene" and m.get("key"):
                ks.add(str(m["key"]).strip())
        except Exception:
            continue
    if ks:
        return ks
    meta = (STATE.get("data") or {}).get("assets_meta") or {}
    for r in (act or {}).get("refs") or []:
        s = str(r)
        k = s.split("：")[0].split(":")[0].strip()
        m = meta.get(k) if isinstance(meta, dict) else None
        if isinstance(m, dict) and str(m.get("type") or "").lower() == "scene":
            ks.add(k)
            continue
        if ("场景" in s or "空镜" in s) and k:
            ks.add(k)
    return ks


def _cross_scene(prev_act, act):
    """相邻两幕引用的场景资产完全不同 → 跨场景。

    跨场景还拿上一幕末帧当本幕第 0 帧，上一场的人和背景会被硬带进新场景
    （历史错例：天眼风水师 幕15 巷口 → 幕16 考场闪回，首帧却是巷口两人）。
    以前靠分镜「不写尾帧槽」规避，现在锚定是自动的，只能在这里判。
    """
    a, b = _scene_keys(prev_act), _scene_keys(act)
    return bool(a) and bool(b) and not (a & b)


def _lead_name(act):
    """本幕主主体是谁 —— 取自提示词里**第一个** `【主体-XXX】` 小标题。

    不能拿「refs 里第一个 character 槽」当主主体：refs 的人物顺序是按资产号排的，
    不反映谁是画面主角。例：ACT-19 提示词主主体是苏仪（指炉威胁），
    refs 却是 图片9/图片15(角色甲)/图片4(角色乙) —— 按槽位取就错认成角色甲。
    """
    import re as _r
    p = str((act or {}).get("prompt") or "")
    m = _r.search(r"【主体[-－]\s*([^】]{1,40})】", p)
    if not m:
        return ""
    s = m.group(1).strip()
    # 「角色甲与角色乙」保留全串：同一组主角出现在相邻两幕要判成「没换人」
    return s


def _lead_key(act):
    """主主体的角色资产 key（仅用于日志展示）。按名字去 refs 里对，对不上退回第一个 character。"""
    name = _lead_name(act)
    if name:
        for m in (act or {}).get("refs_meta") or []:
            try:
                if name in str(m.get("note") or "") and m.get("key"):
                    return str(m["key"]).strip()
            except Exception:
                continue
        for r in (act or {}).get("refs") or []:
            s = str(r)
            if name in s:
                return s.split("：")[0].split(":")[0].strip()
    for m in (act or {}).get("refs_meta") or []:
        try:
            if str(m.get("role") or "").lower() == "character" and m.get("key"):
                return str(m["key"]).strip()
        except Exception:
            continue
    meta = (STATE.get("data") or {}).get("assets_meta") or {}
    for r in (act or {}).get("refs") or []:
        k = str(r).split("：")[0].split(":")[0].strip()
        m = meta.get(k) if isinstance(meta, dict) else None
        if isinstance(m, dict) and str(m.get("role") or m.get("type") or "").lower() == "character":
            return k
    rs = (act or {}).get("refs") or []
    return str(rs[0]).split("：")[0].split(":")[0].strip() if rs else ""


def _lead_changed(prev_act, act):
    """相邻两幕的主主体不是同一个角色 → 不能拿上一幕末帧当本幕第 0 帧。

    场景判据（_cross_scene）只管「换地方」，管不了「同一间殿里换人」。
    历史错例：ACT-16 角色甲对峙（末帧是角色甲特写）→ ACT-17 角色乙登场（也是特写），
    两幕同场景 → 旧逻辑认作同场，把角色甲特写的末帧钉成 ACT-17 的第 0 帧，
    角色乙的参考图被压过去，整幕出成角色甲。
    换人时锚定不是「抗跳变」，是「强制造错人」，必须在源头掐掉。

    判不出名字时退回「第一个 character 槽」当身份代理（英文 <Subject N> 风格的老包
    取不到【主体-】，只能这样兜），两边都取不到才返回 False（不拦）。
    """
    a, b = _lead_name(prev_act), _lead_name(act)
    if a and b:
        if a == b or a in b or b in a:      # 「角色甲」→「角色甲与角色乙」仍算同一主角
            return False
        return True
    ka, kb = _lead_key(prev_act), _lead_key(act)
    return bool(ka) and bool(kb) and ka != kb


def _make_first(prev_no, video, t_end):
    """抽 prev_no 幕成片的末帧 → 清晰化 → 写成本幕(prev_no+1)的首帧锚定图。

    首帧图必须是「像素级同一帧」才有衔接意义，所以走 _grab_sharp_frame（末尾 3 帧里挑
    最清晰的那张）+ 本地 Lanczos 轻锐，不做生成式重绘（重绘会换像素，接上去必漂）。

    **抽帧点不再固定取末帧**：本幕若用了首帧锚定图（_first_p(prev_no)），模型会在末镜
    把画面拽回锚定图；这时截末帧＝把同一张图传给下一幕，逐幕固化成一个死循环。
    所以先跑 _tail_new_content_t 找「新内容末刻」，从那一刻抽帧。
    """
    if not video or not os.path.isfile(video):
        return False, None, "无上一幕成片"
    dst = os.path.join(_anchor_dir(), "ACT-%02d.png" % (int(prev_no) + 1))
    anchor = _first_p(prev_no)
    t_pick, info = t_end, {}
    if anchor:
        t_new, info = _tail_new_content_t(video, t_end, anchor)
        why = info.get("why")
        if why == "all_similar":
            return False, None, ("整段与锚定图过于相似（最大灰度差仅 %s）→ 不产出首帧图"
                                % info.get("M"))
        if why == "all_back":
            return False, None, ("末段整段回落成锚定图（最大差 %s < 阈值 %s）→ 不产出首帧图"
                                % (info.get("M"), info.get("thr")))
        if t_new is not None:
            t_pick = t_new
    # max_back 收紧到 0.10s：锚定图与上一幕末帧必须几乎是同一画面，
    # 退太多（老的 0.32s）拼接处会明显「倒退」一下。清晰度交给 _enhance_frame_file。
    ok, _v = _grab_sharp_frame(video, t_pick, dst, max_back=0.10)
    if not ok:
        return False, None, "抽帧失败"
    ok2, how = _enhance_frame_file(dst)
    if not ok2:
        return False, None, "清晰化失败"
    if info.get("why") == "ok" and (info.get("back") or 0) > 0.25:
        how = "%s，避开片尾 %.2fs 回落段" % (how, info["back"])
        if info["back"] > 0.8:
            how += "（末镜与首镜同构图，建议改分镜）"
    return True, dst, how


def _make_clip(prev_no, video, k=5):
    """抽 prev_no 幕成片的最后 k 帧（连续、原分辨率）→ <剧集>/_first/ACT-(prev+1)_clip/f00.png…

    latent 片段续接用：k 必须是 H3 合法片段长度（17k+5：5 / 22），AddGuide 才会按片段
    整体编码成 keyframe latent（<5 帧会被它当单帧处理）。
    返回 (ok, 目录 or None, 说明)。
    """
    if not video or not os.path.isfile(video):
        return False, None, "无上一幕成片"
    try:
        k = int(k or 5)
    except Exception:
        k = 5
    if k not in continuity.CLIP_FRAMES:
        k = 5
    d = os.path.join(_anchor_dir(), "ACT-%02d_clip" % (int(prev_no) + 1))
    try:
        os.makedirs(d, exist_ok=True)
        for f in os.listdir(d):
            if f.lower().endswith(".png"):
                os.remove(os.path.join(d, f))
    except Exception as e:
        return False, None, "片段目录不可写：%s" % e
    dur = 0.0
    try:
        dur = float(_probe_dur(video) or 0)
    except Exception:
        dur = 0.0
    if dur <= 0.05:
        return False, None, "读不到上一幕成片时长"
    try:
        fps = 24.0
        t0 = max(0.0, dur - (k / fps) - 0.02)
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", "%.3f" % t0, "-i", video,
             "-frames:v", str(k), "-fps_mode", "passthrough",
             os.path.join(d, "f%02d.png")],
            capture_output=True, timeout=120)
    except Exception as e:
        return False, None, "抽帧异常：%s" % e
    files = sorted(f for f in os.listdir(d) if f.lower().endswith(".png"))
    if len(files) < k:
        # 抽不满 k 帧（片尾被 trim 得很短 / 帧率不一致）：补齐到 k 帧（重复最后一帧），
        # 片段长度不够 AddGuide 会退化成单帧 —— 宁可补齐也要保持片段形态。
        if not files:
            return False, None, "抽帧失败：%s" % ((r.stderr or b"").decode("utf-8", "replace")[:120])
        import shutil as _sh
        last = os.path.join(d, files[-1])
        for i in range(len(files), k):
            _sh.copyfile(last, os.path.join(d, "f%02d.png" % i))
    return True, d, "末 %d 帧" % k


def _clip_frame_paths(clip_dir):
    """片段目录 → 按帧序排好的 png 路径列表。"""
    if not clip_dir or not os.path.isdir(clip_dir):
        return []
    return [os.path.join(clip_dir, f) for f in sorted(os.listdir(clip_dir))
            if f.lower().endswith(".png")]


def _upload_first(path, port):
    """把首帧图送进 ComfyUI，返回服务端文件名（失败 None）"""
    try:
        import requests as _rq
        with open(path, "rb") as f:
            r = _rq.post("http://127.0.0.1:%s/upload/image" % port,
                         files={"image": ("oubu_first_%s" % os.path.basename(path),
                                          f, "image/png")},
                         data={"overwrite": "true"}, timeout=60)
        if r.status_code == 200:
            return (r.json() or {}).get("name")
        RENDER["messages"].append("⚠️ 首帧图上传被拒：HTTP %s" % r.status_code)
    except Exception as e:
        RENDER["messages"].append("⚠️ 首帧图上传失败：%s" % e)
    return None


# 提示词里各种「指图」写法 → 本地唯一语法 <Picture N>
# 豆包/其它工具会写 @图片3（RH Enhanced 语法）、图片3、图3、Picture 3、@Picture 3、
# 【图片3】。本地 H3 只认 <Picture N>，别的写法一律视作普通文字，静默失效。
_PIC_ALIAS = [
    re.compile(r"@\s*(?:图片|图|Picture|picture|IMAGE|Image|image)\s*(\d+)"),
    re.compile(r"【\s*(?:图片|图|Picture|picture)\s*(\d+)\s*】"),
    re.compile(r"\[\s*(?:图片|图|Picture|picture)\s*(\d+)\s*\]"),
]


def _norm_pic_alias(p):
    """把别名写法统一成 <Picture N>。只动指图标记，一个字的正文都不碰。"""
    out = p or ""
    for rx in _PIC_ALIAS:
        out = rx.sub(lambda m: "<Picture %s>" % m.group(1), out)
    return out


def _remap_picture_numbers(act, prompt):
    """把提示词里的图片编号统一到「本幕槽位号」，两种写法都认。

    为什么要这一步：管线里 refs 数组的第 idx 项 = 第 idx+1 个槽位，
    H3 只认 `<Picture N>` 里的**槽位号**。但写分镜的人手里只有资产号
    （豆包给的 图片1…图片17），要人手数一遍「这张在本幕排第几个」——
    refs 顺序一调、增删一张图，全篇编号立刻错位，而且**不会报错**。

    所以这里接受两种写法，自动判定：
      ① 资产号：`<Picture 1>` 指「图片1」（refs 里查得到的 key）
      ② 槽位号：`<Picture 4>` 指「本幕第 4 张」

    判定靠子集条件：本幕用到的编号**全部落在 refs 的资产号集合内** → 是资产号写法，重排；
    否则是槽位号写法，原样不动。稀疏 refs 下槽位号必然出现不在资产集里的数
    （refs=[图片1,图片4] 却写了 <Picture 2>），所以这个判据不会误伤。

    顺带把 @图片N / 图片N / Picture N / 【图片N】 统一成 <Picture N>。

    返回 (新提示词, 映射表)。映射表空 = 没改编号。
    """
    p = prompt or ""
    if not p:
        return p, {}

    alias = _norm_pic_alias(p)
    if "<Picture" not in alias:
        return p, {}

    slot_of = {}
    # 画布节点：refs 的 key 被统一改成 图片1..N（槽位号），原始资产号（图上标的 图片5/图片8…）
    # 会丢失 —— 用 _cv_build_act 记下的 _cv_orig_slot（原始号→槽位）还原，否则画布提示词里
    # 的 <Picture 5/8/11> 全部指不到真实槽位（静默指错/越界）。
    _cvo = act.get("_cv_orig_slot")
    if isinstance(_cvo, dict) and _cvo:
        try:
            slot_of = {int(k): int(v) for k, v in _cvo.items()}
        except Exception:
            slot_of = {}
    if not slot_of:
        for idx, r in enumerate(act.get("refs") or []):
            m = re.match(r"\s*图片\s*(\d+)", str(r))
            if m:
                slot_of[int(m.group(1))] = idx + 1

    used = set(int(x) for x in re.findall(r"<Picture\s*(\d+)>", alias))
    mapping = {}
    if slot_of and used and used <= set(slot_of):
        mapping = {a: s for a, s in slot_of.items() if a != s and a in used}

    def _sub(m):
        return "<Picture %d>" % mapping.get(int(m.group(1)), int(m.group(1)))

    new = re.sub(r"<Picture\s*(\d+)>", _sub, alias)
    return (new if new != p else p), mapping


def build_render_args(sel_acts, comfy_port="8188", params=None, tail_img=None,
                      data=None, asset_dirs=None, ep_key=None):
    """渲染参数装配（自检与真渲共用，避免两边漂移）

    tail_img：上一幕尾帧图（本地路径），写进位置参数 32 = init_tail_frame_img。
              管线收到后会先上传成服务端文件，再填进本幕的尾帧槽 —— 这是尾帧
              唯一能被真正接进 workflow 的通道。

    data / asset_dirs / ep_key：显式上下文。**三个都传时本函数完全不读 STATE**，
    画布子系统靠它跑自己的那一幕，不需要临时切换全局状态，也就不会影响
    其他任何功能。不传则维持原行为（读当前剧集）。

    返回 dict：positional / sel_labels / sorted_names / flat_sb / html_path / params
    """
    # 渲染器要的是扁平字典：{ "ACT-01": {duration, prompt, refs, refs_meta, start} }
    flat_sb = {}
    merged = {}
    remap_log = {}
    for a in sel_acts:
        lb = "ACT-%02d" % int(a.get("no") or 0)
        _p, _add = prompt_with_dialogue(a, a.get("prompt") or "")
        # 资产号写法兜底：<Picture N> 按槽位号重排（界内资产号管线不纠，会静默指错图）
        _p, _rmap = _remap_picture_numbers(a, _p)
        if _rmap:
            remap_log[lb] = _rmap
        if _add:
            merged[lb] = _add
        flat_sb[lb] = {
            "no": a.get("no"),
            "start": tc(a.get("start")),
            "end": tc(a.get("end")),
            "duration": round(tc(a.get("end")) - tc(a.get("start")), 2) or 5,
            "prompt": _p,
            "refs": a.get("refs") or [],
            "refs_meta": a.get("refs_meta") or [],
            "dialogue": a.get("dialogue") or [],
            "shots": a.get("shots") or [],
        }

    # ---- 引用资产 ----
    names = set()
    for a in sel_acts:
        for r in (a.get("refs") or []):
            k = str(r).split("：")[0].split(":")[0].strip()
            if k:
                names.add(k)
    sorted_names = sorted(names)
    amap = _asset_map(asset_dirs, data)
    asset_paths = [amap.get(k) for k in sorted_names]

    # ---- 参数（前端可覆盖）----
    # 默认值与用户在 ComfyUI 里手工跑通的配置对齐：
    #   CLIP = qwen3vl_32b_minimax_h3_int8_convrot（按用户最新选择）
    #   两次采样都用 ref2va 版 UNET；一采 8 步 / 二采 6 步
    P = {
        "unet1": _render_defaults().get("unet1"),
        "unet2": _render_defaults().get("unet2"),
        "clip": _render_defaults().get("clip"),
        "vae_video": "minimax_h3_video_vae_fp16.safetensors",
        "vae_audio": "minimax_h3_audio_vae_fp32.safetensors",
        "lora_main": "", "lora_main_str": 0.75,
        "lora_debug": "", "lora_debug_str": 0.5,
        "res1_aspect": "16:9 (Widescreen)",
        "res1_mp": _render_defaults().get("res1_mp", 0.4),
        "res2_aspect": "16:9 (Widescreen)",
        "res2_mp": _render_defaults().get("res2_mp", 0.6),
        "steps1": _render_defaults().get("steps1", 8),
        "steps2": _render_defaults().get("steps2", 6),
        "denoise1": 1.0, "denoise2": 0.2,
        "short_edge": _eff_short_edge(),
    }
    P.update(params or {})

    # HTML 入参里的 storyboardMeta 也做同一套重排——管线两条取用路径都覆盖到
    _meta_data = (STATE.get("data") if data is None else data)
    if remap_log:
        _md = dict(_meta_data or {})
        _acts = []
        for _a in (_md.get("acts") or []):
            _a = dict(_a)
            _np, _rm = _remap_picture_numbers(_a, _a.get("prompt") or "")
            if _rm:
                _a["prompt"] = _np
            _acts.append(_a)
        _md["acts"] = _acts
        _meta_data = _md
    html_path = _render_meta_html(_meta_data, ep_key)

    sel_labels = ["ACT-%02d" % a.get("no") for a in sel_acts]
    init_tail = tail_img if (tail_img and os.path.isfile(tail_img)) else None

    positional = [
        MODE_BATCH, "", 5, str(comfy_port),
        P["unet1"], P["unet2"], P["clip"], P["vae_video"], P["vae_audio"],
        P["lora_main"], P["lora_main_str"], P["lora_debug"], P["lora_debug_str"],
        P["res1_aspect"], P["res1_mp"], P["res2_aspect"], P["res2_mp"],
        P["steps1"], P["steps2"], P["denoise1"], P["denoise2"],
        P["short_edge"], 0,
        [], None, None, None, None,
        [html_path],
        json.dumps(flat_sb, ensure_ascii=False),
        json.dumps({}, ensure_ascii=False),
        json.dumps(sorted_names, ensure_ascii=False),
        init_tail, 0, False,
    ] + [None] * MAX_MANUAL_IMAGES + [sel_labels] + [None] * (MAX_FILES - 1) \
      + asset_paths + [None]

    return {"positional": positional, "sel_labels": sel_labels,
            "sorted_names": sorted_names, "flat_sb": flat_sb,
            "merged_dialogue": merged, "tail_img": init_tail,
            "html_path": html_path, "params": P, "asset_paths": asset_paths,
            "remap": remap_log}


# ---------------- 种子注入（每段固定种子） ----------------
# 编译后的渲染管线直接从 minimax_api_workflow.json 读 RandomNoise 节点的 noise_seed，
# 且 35 个位置参数里没有种子位。这里钩 requests.post / Session.post，在推送前改写
# payload 里所有 RandomNoise.noise_seed；只认 ComfyUI 提交格式（json={'prompt': {...}}），
# 其余请求原样透传。
_CUR_SEED = [0]              # 当前幕生效种子（<=0 = 不注入）
_SEED_HOOK_POST = None       # 原 requests.post
_SEED_HOOK_SESS = None       # 原 requests.Session.post
_SEED_HOOK_GET = None        # 原 requests.get（中断拦截用）
_SEED_HOOK_SESS_GET = None   # 原 requests.Session.get


def _apply_seed_to_payload(payload, seed):
    """把种子写进 payload 里所有 RandomNoise 节点，返回改写个数"""
    wf = payload.get("prompt") if isinstance(payload.get("prompt"), dict) else payload
    n = 0
    if not isinstance(wf, dict):
        return 0
    for _nid, node in wf.items():
        if not isinstance(node, dict) or node.get("class_type") != "RandomNoise":
            continue
        ins = node.get("inputs")
        if isinstance(ins, dict) and "noise_seed" in ins:
            ins["noise_seed"] = int(seed)
            n += 1
    return n


# ---------------- 云端节点兼容：缺「透传节点」就自动旁路 ----------------
# 2026-11-08 实测（ACT-52 第 8 集）：云端实例上跑的 ComfyUI 没装 ComfyUI-Easy-Use，
# 而工作流里有 `easy clearCacheAll`（节点 162，标题「清除全部缓存」），它只把
# 186[1] 往下透传给 125 SamplerCustomAdvanced.latent_image。ComfyUI 对未知节点
# 直接 400 missing_node_type，**整幕不渲染**，而报错文本只给节点标题（标题还是中文），
# 很难看出根因是「少装了一个插件」。
#
# 处理：提交前拉一次云端 /object_info 的类名全集，逐个比对 payload 里的 class_type：
#   · 云端不认 + 该节点只有「1 个连线输入、没有静态参数」→ 纯透传，摘掉并让下游接上游
#   · 云端不认 + 带参数 → 摘了会改画面，只报错，让用户去装
# 不靠硬编码名单 —— 名单一错就静默失效（第一版就是这么踩的）。
_PASS_THRU_ONLY = {"easy clearCacheAll"}     # 已知纯透传：即使带参数也按透传摘掉
_NODE_SET = {}                               # port -> (ts, {class_type})
_NODE_SET_TTL = 1800.0                       # 云端节点表 30 分钟拉一次（2.7MB，一次 0.6 秒）
_TRACE = os.path.join(HERE, "logs", "_prompt_trace.jsonl")


def _node_set(port, timeout=25.0):
    """云端 ComfyUI 认得的 class_type 全集（按端口缓存 5 分钟）。取不到返回空集。"""
    key = str(port)
    now = time.time()
    hit = _NODE_SET.get(key)
    if hit and (now - hit[0]) < _NODE_SET_TTL:
        return hit[1]
    s = set()
    try:
        r = requests.get("http://127.0.0.1:%s/object_info" % key, timeout=timeout)
        if r.status_code == 200:
            s = set((r.json() or {}).keys())
    except Exception:
        s = set()
    # 只缓存成功拿到的：拿不到下次还要重试，不能把「网络抖了一下」当成「云端一个节点都没有」
    if s:
        _NODE_SET[key] = (now, s)
    return s


def _trace_prompt(port, wf):
    """记一行提交摘要：查「到底哪个节点云端不认」时唯一的现场证据。"""
    try:
        cls = sorted({str((n or {}).get("class_type")) for n in wf.values()
                      if isinstance(n, dict)})
        os.makedirs(os.path.dirname(_TRACE), exist_ok=True)
        with open(_TRACE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "port": str(port),
                                "nodes": len(wf), "classes": cls},
                               ensure_ascii=False) + "\n")
        # 只留最近 200 行，别让它长成垃圾场
        try:
            with open(_TRACE, encoding="utf-8") as f:
                lines = f.readlines()
            if len(lines) > 200:
                with open(_TRACE, "w", encoding="utf-8") as f:
                    f.writelines(lines[-200:])
        except Exception:
            pass
    except Exception:
        pass


def _bypass_missing_passthrough(payload, port):
    """摘掉云端不认的纯透传节点，下游直接接上游。返回摘掉的条数。"""
    if not port:
        return 0
    wf = (payload or {}).get("prompt") if isinstance(payload, dict) else None
    if not isinstance(wf, dict) or not wf:
        return 0
    have = _node_set(port)
    if not have:
        return 0                     # 拿不到类名表就什么都不动，交回原样（ComfyUI 会自己报 400）
    _trace_prompt(port, wf)

    drop, stubborn = {}, []
    for nid, node in list(wf.items()):
        if not isinstance(node, dict):
            continue
        cls = str(node.get("class_type") or "")
        if not cls or cls in have:
            continue
        ins = node.get("inputs") or {}
        links = [v for v in ins.values() if isinstance(v, list) and len(v) == 2]
        params = [k for k, v in ins.items() if not (isinstance(v, list) and len(v) == 2)]
        title = str((node.get("_meta") or {}).get("title") or cls)
        # 纯透传：只有一个连线输入、没有任何静态参数（或本来就在白名单里）
        if len(links) == 1 and (not params or cls in _PASS_THRU_ONLY):
            drop[str(nid)] = ([links[0][0], links[0][1]], title)
        else:
            stubborn.append("%s(%s)" % (title, cls))

    if stubborn:
        RENDER["messages"].append(
            "❌ 云端缺节点且无法自动旁路：%s —— 这幕会推送失败，需在实例上装对应插件"
            % "、".join(stubborn[:4]))

    if not drop:
        return 0

    def _resolve(link, seen=()):
        """顺着被摘掉的节点往上找，避免两个透传节点串在一起时接成死链。"""
        while str(link[0]) in drop and str(link[0]) not in seen:
            seen = seen + (str(link[0]),)
            up = drop[str(link[0])][0]
            link = [up[0], up[1]]
        return link

    for node in wf.values():
        if not isinstance(node, dict):
            continue
        ins = node.get("inputs")
        if not isinstance(ins, dict):
            continue
        for k, v in list(ins.items()):
            if isinstance(v, list) and len(v) == 2 and str(v[0]) in drop:
                ins[k] = _resolve(v)
    for nid, (_link, title) in drop.items():
        wf.pop(nid, None)
        RENDER["messages"].append("🧩 云端没有「%s」节点，已自动旁路（等价透传，画面不变）" % title)
    return len(drop)


def _is_comfy_submit(url, kw):
    if not isinstance(kw.get("json"), dict):
        return False
    if "/prompt" in str(url):
        return True
    return isinstance(kw["json"].get("prompt"), dict)


# ---- 中断可靠性：让「等 ComfyUI 出片」的阻塞轮询可被打断 ----
# 背景（2026-10-21 实测）：逐幕循环里的 RENDER["stop"] 只在两次 yield 之间被检查，
# 真正的耗时在管线内部轮询 /history/<id> 上。点了中断后 /interrupt 打断了 ComfyUI，
# 但管线还在等一个永远不会出现的 history 记录 → 线程永远不返回 → 前端一直「渲染中」
# （实测卡了 41 分钟）。这里在 requests 层做拦截：中断窗口内任何指向本机 ComfyUI 的
# 阻塞请求立刻抛 _AbortRender，让管线尽快解栈。
class _AbortRender(Exception):
    """用户中断渲染：用来打断管线内部的 requests 轮询。"""
    pass


_STOP_BYPASS = threading.local()     # 补刀请求（/interrupt、/queue）不受拦截
_ABORT_WINDOW = 30.0                 # 中断后多少秒内继续拦截
# 只拦 ComfyUI 的阻塞端点，避免误伤同机其它本地服务（Ollama / 本地 LLM 代理等）
_ABORT_PATHS = ("/prompt", "/history", "/view", "/upload/image",
                "/object_info", "/system_stats", "/models")


def _abort_active():
    if not RENDER.get("stop"):
        return False
    try:
        return (time.time() - float(RENDER.get("stop_at") or 0)) < _ABORT_WINDOW
    except Exception:
        return False


def _abort_guard(url):
    """中断窗口内，拦住指向本机 ComfyUI 的阻塞请求（补刀请求除外）。"""
    if getattr(_STOP_BYPASS, "on", False):
        return
    if not _abort_active():
        return
    u = str(url or "")
    if "/interrupt" in u or "/queue" in u:
        return
    if "127.0.0.1" not in u and "localhost" not in u and "[::1]" not in u:
        return
    try:
        from urllib.parse import urlsplit
        pth = urlsplit(u).path or ""
    except Exception:
        pth = u.split("?", 1)[0]
    # 端点必须落在路径开头才算 ComfyUI（避免 /api/comfy/models 这类子串误判）
    for p in _ABORT_PATHS:
        if pth == p or pth.startswith(p + "/"):
            raise _AbortRender("用户中断")



# ---- 外部工作流模板：让「换 config/minimax_api_workflow.json」真的生效 ----
# 渲染管线的工作流是硬编码在 ui.layout 字节码里的。实测：把 config/ 或 modules/ 下的
# 那个 json 改名或替换，干跑出来的 workflow 一字不变 —— 所以直接换文件是无效的。
# 这里在提交 /prompt 之前，把模板里「两边都存在」的节点静态参数盖上去。
# 母本永远只有一份：本机、云端共用。云端（或任何其它后端）的差异写在补丁里，
# 运行时「深拷贝母本 → 套补丁」，所以改公共参数（步数/采样器/LoRA/码率）只改母本，
# 两边自动同步，不会像两份独立文件那样悄悄分叉。
#   config/minimax_api_workflow.json                母本（本机原样）
#   config/minimax_api_workflow_<backend>.patch.json 补丁（只有该后端要改的节点参数）
_WF_TPL_BASE = os.path.join(HERE, "config", "minimax_api_workflow.json")
_WF_TPL_PATCH_FMT = os.path.join(HERE, "config", "minimax_api_workflow_%s.patch.json")
# 2026-11-09 前的旧做法：整份复制出 minimax_api_workflow_4090d.json。已废弃，
# 代码不再读它（保留为备份，想对照旧值可以看）。
_WF_TPL_CLOUD = os.path.join(HERE, "config", "minimax_api_workflow_4090d.json")
_WF_TPL = {"key": "base", "mtimes": (), "data": None}
_WF_TPL_SKIP = {"115", "127", "128", "206", "214", "215", "243", "306"}
_WF_TPL_DYN = {"image", "value", "noise_seed", "prompt", "text", "audio"}


def _wf_patch_path():
    """当前后端对应的补丁文件；local 或没有补丁则返回 None"""
    try:
        b = _render_backend()
    except Exception:
        return None
    if not b or b == "local":
        return None
    p = _WF_TPL_PATCH_FMT % b
    return p if os.path.isfile(p) else None


def _wf_mtime(p):
    try:
        return os.path.getmtime(p) if p else 0
    except Exception:
        return 0


def _wf_load_patch(path):
    """读补丁，返回 {"节点号": {参数: 值}}；坏文件当作没有补丁"""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        print("[warn] 工作流补丁读取失败（按母本原样跑）：", e)
        return None
    nodes = (d or {}).get("nodes") or {}
    return nodes if isinstance(nodes, dict) and nodes else None


def _wf_apply_patch(tpl, nodes):
    """把补丁里的参数写进母本副本，返回覆盖的参数个数"""
    n = 0
    for nid, ov in nodes.items():
        node = tpl.get(str(nid))
        if not isinstance(node, dict):
            print("[warn] 补丁节点 %s 在母本里不存在，已跳过" % nid)
            continue
        dst = node.setdefault("inputs", {})
        for k, v in (ov or {}).items():
            dst[k] = v
            n += 1
    return n


def _wf_template():
    """母本 + 当前后端补丁，返回深拷贝（调用方随便改，不动缓存）

    缓存同时看两个文件的 mtime，并且看后端对应的补丁路径 —— 切后端、改母本、
    改补丁，三种情况都会立刻重读，都不用重启。
    """
    pat = _wf_patch_path()
    key = pat or "base"
    mt = (_wf_mtime(_WF_TPL_BASE), _wf_mtime(pat))
    if _WF_TPL["data"] is None or key != _WF_TPL["key"] or mt != _WF_TPL["mtimes"]:
        d = None
        try:
            with open(_WF_TPL_BASE, encoding="utf-8") as f:
                d = json.load(f)
        except Exception as e:
            print("[warn] 工作流母本读取失败：", e)
        if isinstance(d, dict) and d:
            if pat:
                nodes = _wf_load_patch(pat)
                if nodes:
                    cnt = _wf_apply_patch(d, nodes)
                    print("[wf] %s → 覆盖 %d 个参数 / %d 个节点"
                          % (os.path.basename(pat), cnt, len(nodes)))
            else:
                try:
                    _b = _render_backend()
                except Exception:
                    _b = "local"
                if _b != "local":
                    print("[warn] 后端 %s 没有补丁文件（config/minimax_api_workflow_%s"
                          ".patch.json），按母本原样跑；213 仍会被 _sync_upscale_mode 纠正"
                          % (_b, _b))
            _WF_TPL["data"] = d
        else:
            _WF_TPL["data"] = None
        _WF_TPL["key"] = key
        _WF_TPL["mtimes"] = mt
    return copy.deepcopy(_WF_TPL["data"]) if _WF_TPL["data"] else None


def _apply_wf_template(body):
    """把模板里的静态参数合并进将要提交的 workflow，返回改动条数

    只覆盖「静态参数」：sampler / scheduler / denoise / attention / EasyCache / 分辨率枚举…
    不动动态项：提示词、参考图文件名、时长、种子，以及界面上能调的 8 个节点
    （CLIP / 双 UNET / 步数 / 双分辨率 / 参考短边 —— 那些由 build_render_args 的 P 字典负责，
    模板反过来盖会跟界面设置打架）。
    """
    tpl = _wf_template()
    if not tpl:
        return 0
    wf = (body or {}).get("prompt")
    if not isinstance(wf, dict):
        return 0
    n = 0
    for nid, node in tpl.items():
        if str(nid) in _WF_TPL_SKIP:
            continue
        cur = wf.get(nid)
        if not isinstance(cur, dict):
            continue
        src = node.get("inputs") or {}
        dst = cur.setdefault("inputs", {})
        for k, v in src.items():
            if isinstance(v, list) or k in _WF_TPL_DYN:
                continue
            if dst.get(k) != v:
                dst[k] = v
                n += 1
    return n


def _comfy_has_guide_node(port="8188"):
    """ComfyUI 是否装了 MiniMaxH3AddGuide（查一次，缓存）"""
    if _GUIDE_NODE_OK[0] is not None:
        return _GUIDE_NODE_OK[0]
    try:
        import requests as _rq
        r = _rq.get("http://127.0.0.1:%s/object_info/MiniMaxH3AddGuide" % port, timeout=10)
        _GUIDE_NODE_OK[0] = (r.status_code == 200 and bool((r.json() or {}).get("MiniMaxH3AddGuide")))
    except Exception:
        _GUIDE_NODE_OK[0] = False
    return _GUIDE_NODE_OK[0]


# ---- 213 那一跳放大：nvidia_rtx_vsr 走不通时改走 Real-ESRGAN ----
# 2026-11-09 实测（AutoDL cqa1，RTX 4090 D，驱动 580.105.08 / CUDA 13.0 / torch 2.12.1+cu130）：
#   nvvfx 0.1.0.1 与 0.2.0.0 都在 NvVFX_Load 报 "code -12"，
#   空载 23G 显存照样复现，改用 TrueHDR（同 SDK 另一个效果）同样报 -12
#   → 是 NvVFX/NGX 与这套驱动环境不兼容，不是显存、不是缺包、不是 VSR 特有。
# Real-ESRGAN 是纯 PyTorch，没有这层依赖；先 4x 超分再缩回目标尺寸，
# 比直接 lanczos 插值多一层细节重建（213 仍是 ImageResizeKJv2，只负责缩）。
_ESRGAN_MODEL = "RealESRGAN_x4plus.pth"      # 默认；config/autodl.json 的 esrgan_model 可覆盖


def _esrgan_model():
    """云端用哪个超分模型。

    24G 的 4090 D 上 4x 很吃亏：超分中间图 3456×1920 × 124 帧 ≈ 10GB，
    显存装不下就得反复 CPU↔GPU 换页。实测单幕 154s（无超分）→ 322s（4x），
    多出来的 168s 里只有 87s 是超分本身，剩下 80s 全是这套换页的代价。
    2x 的中间图只有 1/4（1728×960 ≈ 2.5GB），缩到 1216×672 的输出完全够用。
    """
    try:
        m = str((_autodl_cfg() or {}).get("esrgan_model") or "").strip()
    except Exception:
        m = ""
    return m if m.lower().endswith(".pth") else _ESRGAN_MODEL
# 4x 超分之后缩回目标尺寸用的滤波。必须是 GPU 支持的（lanczos 只有 CPU 实现，
# kjnodes 在 device=gpu 时会直接 raise "Lanczos is not supported on the GPU"）。
# area = 盒式重采样，专门做降采样，无振铃，且 GPU 上一条 kernel 就完事：
# 实测 3456×1920 → 1216×672 × 124 帧，CPU lanczos 约 180 秒，GPU area 不到 2 秒。
_ESRGAN_DOWN_METHOD = "area"

# 本机模板原本用的放大方式（nvidia_rtx_vsr）。模板文件保持本机原样，
# 云端靠 _sync_upscale_mode() 在提交前临时改成 real_esrgan —— 两边互不污染。
_UPSCALE_LOCAL_METHOD = "nvidia_rtx_vsr"
_UPSCALE_CLOUD_METHOD = "real_esrgan"

# 按端口缓存可用性：8188=本机、8189=云端隧道，两个端口要各查各的。
# 值 =(是否可用, 记录时刻)。可用就永久缓存；不可用只缓存 60 秒 ——
# 云端新实例常常是「ComfyUI 先起来、模型还在传」，查早了不能把超分永久钉成关闭。
_ESRGAN_OK = {}
_ESRGAN_RETRY_SEC = 60


def _combo_options(v):
    """从 object_info 的下拉框定义里挖出所有可选字符串。

    同一个字段有两种写法，必须都吃：
      旧版  "model_name": [["a.pth", "b.pth"], {其他}]          ← 第一项就是列表
      新版  "model_name": ["COMBO", {"options": ["a.pth"]}]     ← 类型标记 + options
    2026-11 云端 ComfyUI 已切到新版；旧写法本机可能还在用，所以两路都解析。
    """
    out = []
    if isinstance(v, list):
        for x in v:
            out += _combo_options(x)
    elif isinstance(v, dict):
        for k in ("options", "values"):
            if isinstance(v.get(k), list):
                out += [x for x in v[k] if isinstance(x, str)]
    elif isinstance(v, str):
        out.append(v)
    return out


def _comfy_has_esrgan(port="8188"):
    """ComfyUI 是否同时具备 UpscaleModelLoader 节点与当前选定的超分模型"""
    model = _esrgan_model()
    key = "%s|%s" % (port, model)     # 缓存跟着模型名走，换模型立刻重查
    import time as _t
    hit = _ESRGAN_OK.get(key)
    if hit and (hit[0] or _t.time() - hit[1] < _ESRGAN_RETRY_SEC):
        return hit[0]
    try:
        import requests as _rq
        r = _rq.get("http://127.0.0.1:%s/object_info/UpscaleModelLoader" % port, timeout=15)
        if r.status_code != 200:
            return False                      # 连不上不算结论，不写缓存
        j = (r.json() or {}).get("UpscaleModelLoader") or {}
        req = (j.get("input") or {}).get("required") or {}
        names = _combo_options(req.get("model_name"))
        has_model = any(str(x) == model for x in names)
        r2 = _rq.get("http://127.0.0.1:%s/object_info/ImageUpscaleWithModel" % port, timeout=15)
        has_node = r2.status_code == 200 and "ImageUpscaleWithModel" in (r2.json() or {})
    except Exception:
        return False                          # 网络抖动不缓存
    ok = bool(has_node and has_model)
    _ESRGAN_OK[key] = (ok, _t.time())
    if has_node and not has_model:
        RENDER["messages"].append(
            "⚠️ 这台 ComfyUI 缺 %s（放在 models/upscale_models/）→ 本幕退回普通缩放"
            % model)
    elif not has_node:
        RENDER["messages"].append(
            "⚠️ 这台 ComfyUI 没有 ImageUpscaleWithModel 节点 → 本幕退回普通缩放")
    return ok


def _sync_upscale_mode(wf):
    """按当前后端决定 213 那一跳怎么写，保证「本地不受云端改动影响」。

    模板文件永远保持本机原样（nvidia_rtx_vsr + cpu）：
      - 后端 = autodl → 改写为 real_esrgan + gpu，随后由 _apply_upscale_model 注入超分节点
      - 后端 = local  → 原样不动；万一有人把模板存成了 real_esrgan，这里强制改回
    返回实际采用的方式，供日志用。
    """
    if not isinstance(wf, dict):
        return None
    cloud = False
    try:
        cloud = _render_backend() == "autodl"
    except Exception:
        cloud = False
    mode = _UPSCALE_CLOUD_METHOD if cloud else _UPSCALE_LOCAL_METHOD
    for nd in wf.values():
        if str((nd or {}).get("class_type")) != "ImageResizeKJv2":
            continue
        inp = nd.get("inputs") or {}
        if cloud:
            inp["upscale_method"] = _UPSCALE_CLOUD_METHOD
            inp["device"] = "gpu"          # GPU 上只能用 area 降采样，_apply_upscale_model 会改
        else:
            if inp.get("upscale_method") == _UPSCALE_CLOUD_METHOD:
                inp["upscale_method"] = _UPSCALE_LOCAL_METHOD
            if inp.get("device") == "gpu":
                inp["device"] = "cpu"
    return mode


def _free_node_id(wf, start=910):
    """找一个没被占用的节点号（900/901 是首帧锚定在用）"""
    i = start
    used = set(str(k) for k in (wf or {}))
    while str(i) in used:
        i += 1
    return i


def _apply_upscale_model(body, port=None):
    """把「VAE 解码 → 二采分辨率」那一跳的放大换成 Real-ESRGAN 超分。

    只在 ImageResizeKJv2 的 upscale_method 写成 "real_esrgan" 时动手（云端模板里配的就是它），
    插完立刻把它改成 area —— 那个节点只负责缩回目标尺寸。

    链路：VAEDecode →[UpscaleModelLoader + ImageUpscaleWithModel]→ ImageResizeKJv2(area) → 下游
    模型由 config/autodl.json 的 esrgan_model 决定（2x / 4x），24G 卡推荐 2x。
    """
    wf = (body or {}).get("prompt")
    if not isinstance(wf, dict):
        return 0
    model = _esrgan_model()
    hit = [nid for nid, nd in wf.items()
           if str((nd or {}).get("class_type")) == "ImageResizeKJv2"
           and ((nd or {}).get("inputs") or {}).get("upscale_method") == "real_esrgan"]
    if not hit:
        return 0
    if not _comfy_has_esrgan(port or "8188"):
        RENDER["messages"].append(
            "⚠️ ComfyUI 没有 UpscaleModelLoader/ImageUpscaleWithModel → 本幕退回普通缩放")
        for nid in hit:
            wf[nid]["inputs"]["upscale_method"] = _ESRGAN_DOWN_METHOD
        return 0
    n = 0
    for nid in hit:
        inp = wf[nid].get("inputs") or {}
        src = inp.get("image")
        if not (isinstance(src, list) and len(src) == 2):
            inp["upscale_method"] = "lanczos"
            continue
        lid = _free_node_id(wf, 910)
        wf[str(lid)] = {"class_type": "UpscaleModelLoader",
                        "inputs": {"model_name": model}}
        wid = _free_node_id(wf, lid + 1)
        wf[str(wid)] = {"class_type": "ImageUpscaleWithModel",
                        "inputs": {"upscale_model": [str(lid), 0],
                                   "image": [str(src[0]), int(src[1])]}}
        inp["image"] = [str(wid), 0]
        inp["upscale_method"] = _ESRGAN_DOWN_METHOD   # 这一层只负责缩回目标尺寸（GPU 用 area）
        n += 1
    if n:
        _scale = "2x" if "x2" in model.lower() else ("4x" if "x4" in model.lower() else "")
        RENDER["messages"].append(
            "🔍 二采前超分：Real-ESRGAN %s → 缩回目标尺寸（替代 RTX VSR，%d 处）"
            % (_scale or model, n))
    return n



def _apply_first_guide(body, port=None):
    """在 /prompt 提交前，把「上一幕末帧图」钉成本幕第 0 帧。

    做法：加一个 LoadImage(900) 直读上传好的首帧图，加一个
    MiniMaxH3AddGuide(901) 接在 H3 节点的 positive 与下游之间，
    把所有原本吃 186[0] 的输入端改吃 901[0]。
    只在 _CUR_GUIDE 有值（本幕确实有首帧图）时才动 —— 首幕零副作用。
    """
    name = _CUR_GUIDE[0]
    clip = [x for x in (_CUR_CLIP[0] or []) if x]
    if not name and not clip:
        return 0
    wf = (body or {}).get("prompt")
    if not isinstance(wf, dict):
        return 0
    h3id = None
    for nid, node in wf.items():
        if "MiniMaxH3ReferenceToVideo" in str((node or {}).get("class_type")):
            h3id = nid
            break
    if h3id is None:
        return 0                       # 不是参考生视频这条链，别乱插
    vae_id = None
    for nid, node in wf.items():
        ins = (node or {}).get("inputs") or {}
        if str((node or {}).get("class_type")) == "VAELoader" and "video" in str(ins.get("vae_name", "")):
            vae_id = nid
            break
    if vae_id is None:
        return 0
    if not _comfy_has_guide_node(port or "8188"):
        RENDER["messages"].append("⚠️ ComfyUI 没有 MiniMaxH3AddGuide 节点 → 本幕不做首帧锚定")
        return 0
    def _resolve_transparent(lr):
        """把「单输入纯透传节点」解引用回源头。

        一采的 latent_image 接的是 easy clearCacheAll(162)，它只是把 186[1] 透传下去。
        让 AddGuide 直接吃 186[1]，省掉对清缓存节点的依赖。
        """
        nd = wf.get(str(lr[0])) or {}
        _ins = nd.get("inputs") or {}
        if len(_ins) == 1:
            (ov,) = _ins.values()
            if isinstance(ov, list) and len(ov) == 2 and str(ov[0]) == h3id and ov[1] == 1:
                return [h3id, 1]
        return list(lr)

    def _latent_of(cid):
        """该 conditioning 消费端所在的采样链用的是哪个 latent（SamplerCustomAdvanced.latent_image）。"""
        for _nid, _nd in wf.items():
            _ins = (_nd or {}).get("inputs") or {}
            _g = _ins.get("guider")
            if not (isinstance(_g, list) and len(_g) == 2 and str(_g[0]) == str(cid)):
                continue
            _li = _ins.get("latent_image")
            if isinstance(_li, list) and len(_li) == 2:
                return _resolve_transparent([str(_li[0]), _li[1]])
        return None

    # 双阶段工作流：一采/二采的 latent 分辨率不同，而 AddGuide 会把它接到的 latent
    # 尺寸 ×16 当成目标像素尺寸来 resize 首帧图。共用一个 Guide 时，首帧 latent 只能
    # 按其中一条链的分辨率编码，另一条链就会 RuntimeError: shape mismatch。
    # 所以按 latent 源分桶，一条链一个 Guide，且 positive 都直接取 186[0]——
    # 绝不能串联，否则 keyframe 会累加，A 链的低分辨率 keyframe 会带进 B 链。
    buckets = {}
    for nid, node in wf.items():
        _ins = (node or {}).get("inputs") or {}
        for k, v in _ins.items():
            if isinstance(v, list) and len(v) == 2 and str(v[0]) == h3id and v[1] == 0:
                lr = _latent_of(nid) or [h3id, 1]
                buckets.setdefault(tuple(lr), []).append((nid, k))
    if not buckets:
        return 0
    # 图像来源：优先 latent 片段续接（多帧 ImageBatch → AddGuide 当连续片段整体编码成
    # keyframe latent，贴在 frame 0..K-1）；否则退回单帧首帧锚定。节点号一律动态分配，
    # 避免和 900/901 撞车（片段要 K 个 LoadImage + K-1 个 ImageBatch）。
    img_ref = None
    if len(clip) >= 2:
        _ids = []
        for nm in clip:
            _lid = str(_free_node_id(wf, 900))
            wf[_lid] = {"class_type": "LoadImage", "inputs": {"image": nm},
                        "_meta": {"title": "欧布布续接片段帧"}}
            _ids.append(_lid)
        _cur = _ids[0]
        for j, lid in enumerate(_ids[1:], 1):
            _bid = str(_free_node_id(wf, 900))
            wf[_bid] = {"class_type": "ImageBatch",
                        "inputs": {"image1": [_cur, 0], "image2": [lid, 0]},
                        "_meta": {"title": "欧布布续接片段拼接 %d" % j}}
            _cur = _bid
        img_ref = [_cur, 0]
        img_title = "欧布布续接片段 %d 帧" % len(clip)
    else:
        _one = name or (clip[0] if clip else "")
        _lid = str(_free_node_id(wf, 900))
        wf[_lid] = {"class_type": "LoadImage", "inputs": {"image": _one},
                    "_meta": {"title": "欧布布首帧锚定图"}}
        img_ref = [_lid, 0]
        img_title = "欧布布首帧锚定图"
    n = 0
    for i, (lr, cons) in enumerate(buckets.items()):
        gid = str(_free_node_id(wf, 960 + i * 2))
        wf[gid] = {"class_type": "MiniMaxH3AddGuide",
                   "inputs": {"positive": [h3id, 0], "latent": list(lr),
                              "vae": [vae_id, 0], "image": list(img_ref), "frame_idx": 0},
                   "_meta": {"title": "%s · 链%d" % (img_title, i + 1)}}
        for cid, ck in cons:
            wf[cid]["inputs"][ck] = [gid, 0]
            n += 1
    return n


# ── 打斗 / 动作 LoRA（2026-10-29）──────────────────────────────────────────
# 为什么不走 build_render_args 里的 lora_main / lora_debug：
#   modules/core/dual_workflow.pyc 的 apply_dual_params 确实认这四个参数，但它只
#   写「已经存在的节点 310（主）/ 205（调试）」。而实际提交的 payload 是
#   build_final_workflow 按模块开关现拼的，config/minimax_api_workflow.json 里
#   41 个节点全查过，**没有 310 / 205** —— 所以那两个参数一直是空转的。
#   能真正插进去的位置只有提交前改 payload，与首帧锚定（_apply_first_guide）同一条路。
#
# 插在哪：EasyCache 的 model 上游（一采 178 / 二采 231 各一个）。
#   ① EasyCache 下游同时喂 BasicGuider 和 BasicScheduler，改它一处两条分叉都吃到；
#   ② 放它上游而不是直接改 guider，是为了让缓存判据仍作用在「已叠 LoRA 的模型」上；
#   ③ 「一采cache加速」模块关掉时 EasyCache 会消失，于是退回改 BasicGuider。
#
# 权重从哪来：作者自己的 `剑斗多参模式workflowREF2VA.json`（同为 ref2va）用
#   Bunny_weapon_combatV1 0.90(一采)/0.65(二采)。但他那条链上还叠了 turbo
#   lightx2v 0.7 —— 加速 LoRA 会稀释动作幅度，所以本管线（不叠加速 LoRA）按比例
#   下调到 0.70/0.45。数值写在 config/combat_lora.json，随时可调。
_LORA_LIST_OK = {}           # port -> (ts, names)；带 TTL，空名单也会过期重查
_LORA_LIST_TTL = 60.0        # 秒。空表不再永久缓存（2026-11-22 修：曾把空表钉死一整天）
_LORA_LAST_ERR = [""]        # 最近一次取名单失败的原因，报错时带出来
_LORA_CFG = [0.0, None]      # (mtime, cfg) —— 按 mtime 缓存，改 json 刷新即生效


LORA_CFG_PATH = os.path.join(HERE, "config", "combat_lora.json")


def _lora_port():
    """查 LoRA 名单该问哪个端口。

    2026-11-23：以前设置页写死 8188。选 AutoDL 后端时那问的是**本机**的 ComfyUI，
    本机没开就整片「未在线」，其实云端（隧道 8189）好好的；反过来本机开着、云端缺
    三条 LoRA，页面却显示「已找到」。渲染不受影响 —— _apply_combat_lora 用的是
    实际提交 URL 上的端口，这里只管「看一眼」的那个页面。
    """
    try:
        b = _render_backend()
    except Exception:
        return "8188"
    if b == "autodl":
        try:
            return str((_autodl_cfg() or {}).get("local_port") or 8189)
        except Exception:
            return "8189"
    return "8188"


def _lora_cfg():
    """读 config/combat_lora.json。文件不存在 = 关闭，绝不抛异常。"""
    p = LORA_CFG_PATH
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return {"enabled": False}
    if _LORA_CFG[1] is not None and _LORA_CFG[0] == mt:
        return _LORA_CFG[1]
    try:
        with open(p, encoding="utf-8") as f:
            cfg = json.load(f) or {}
    except Exception:
        cfg = {"enabled": False}
    _LORA_CFG[0], _LORA_CFG[1] = mt, cfg
    return cfg


def _norm_loras(cfg):
    """把配置里的 LoRA 收成统一列表：[{file, w, w2, enabled}, ...]

    w  = 一采强度（决定动作骨架）
    w2 = 二采强度（只细化，缺省 = w）
    强度 0 或 enabled=false = 这条不挂（链上留空位，不影响其它条）。

    兼容旧版单条写法（顶层 file/w1/w2）—— 改成 3 条链之后旧配置不用手改。
    """
    out = []
    raw = (cfg or {}).get("loras")
    if isinstance(raw, list) and raw:
        for it in raw:
            if not isinstance(it, dict):
                continue
            f = str(it.get("file") or "").strip()
            if not f:
                continue
            try:
                w = float(it["w"]) if it.get("w") is not None else float(it.get("w1") or 0)
            except Exception:
                w = 0.0
            try:
                w2 = float(it["w2"]) if it.get("w2") is not None else w
            except Exception:
                w2 = w
            out.append({"file": f, "w": w, "w2": w2,
                        "enabled": bool(it.get("enabled", True))})
        return out
    f = str((cfg or {}).get("file") or "").strip()
    if f:
        try:
            w = float((cfg or {}).get("w1") or 0)
        except Exception:
            w = 0.0
        try:
            w2 = float(cfg["w2"]) if cfg.get("w2") is not None else w
        except Exception:
            w2 = w
        out.append({"file": f, "w": w, "w2": w2, "enabled": True})
    return out


def _lora_names(port="8188", force=False):
    """ComfyUI 的 lora_name 候选列表（含子目录写法 H3\\xxx）。

    2026-11-22 两个修：
    ① 空结果也带 TTL（60 秒）——以前空表被永久缓存，只要有一次在 ComfyUI
       没起来 / 走了代理的时候查过，整台机器之后每一幕都「找不到 LoRA」，
       直到重启工作台。这是「一条都没解析出来」的真正原因。
    ② 改用 urllib + 空 ProxyHandler。系统设了 HTTP_PROXY 时 requests 会把
       127.0.0.1 也送去代理，必然连不上（本机 curl 也得 --noproxy '*'）。
    """
    port = str(port or "8188")
    now = time.time()
    if not force:
        c = _LORA_LIST_OK.get(port)
        if c and now - c[0] < _LORA_LIST_TTL:
            return c[1]
    names, err = [], ""
    try:
        import urllib.request as _uq
        _op = _uq.build_opener(_uq.ProxyHandler({}))
        with _op.open("http://127.0.0.1:%s/object_info/LoraLoaderModelOnly" % port,
                      timeout=8) as _r:
            d = json.loads(_r.read().decode("utf-8", "replace")) or {}
        req = (d.get("LoraLoaderModelOnly") or {}).get("input") or {}
        lst = ((req.get("required") or {}).get("lora_name") or [[]])[0] or []
        names = [str(x) for x in lst]
    except Exception as e:
        err = "127.0.0.1:%s 打不通（%s）" % (port, e)
    _LORA_LAST_ERR[0] = err
    _LORA_LIST_OK[port] = (now, names)
    return names


def _match_chain(loras, port):
    """把配置项解析成 (name, item)；返回 (chain, missing)"""
    chain, missing = [], []
    for it in loras:
        if not it.get("enabled"):
            continue
        nm = _resolve_lora(it["file"], port)
        if not nm:
            missing.append(it["file"])
            continue
        chain.append((nm, it))
    return chain, missing


def _resolve_lora(file, port="8188"):
    """把配置里的文件名解析成 ComfyUI 认的 lora_name（文件可能落在子目录里）。"""
    names = _lora_names(port)
    if not names:
        return None
    if file in names:
        return file
    fn = str(file).replace("\\", "/").split("/")[-1]
    for x in names:
        if x.replace("\\", "/").split("/")[-1] == fn:
            return x
    return None


def _lora_stage(wf, nid):
    """nid 所在的采样链是第几采（1 / 2）。

    判据是**latent 的来源**，不认节点号：二采的 latent 必过
    PT_H3ConcatAVLatent（一采结果先扩分辨率、再和音频 latent 拼一起），
    一采的 latent 直接来自 MiniMaxH3ReferenceToVideo。
    """
    def _up(start, depth=3):
        """从 start 往上走 depth 层，收集能碰到的节点 id。"""
        seen, cur = set(), {str(start)}
        for _ in range(depth):
            nxt = set()
            for cid in cur:
                nd = wf.get(cid) or {}
                for v in ((nd.get("inputs") or {})).values():
                    if isinstance(v, list) and len(v) == 2:
                        nxt.add(str(v[0]))
            seen |= nxt
            if not nxt:
                break
            cur = nxt
        return seen

    for sid, snd in wf.items():
        if str((snd or {}).get("class_type")) != "SamplerCustomAdvanced":
            continue
        ins = (snd or {}).get("inputs") or {}
        g = ins.get("guider")
        if not (isinstance(g, list) and len(g) == 2):
            continue
        # 注意要把 guider 自己也算进来：EasyCache 在 guider 上游（深度 1 能碰到），
        # 但模块开关关掉 EasyCache 后锚点就是 BasicGuider 本身，不补这一步会判错采。
        if str(nid) not in _up(g[0]) and str(nid) != str(g[0]):
            continue
        li = ins.get("latent_image")
        src = wf.get(str(li[0])) if isinstance(li, list) and len(li) == 2 else None
        return 2 if "ConcatAVLatent" in str((src or {}).get("class_type") or "") else 1
    return 1


# ── 武戏自动识别（2026-10-30）──────────────────────────────────────────────
# combat_lora.json 的 acts 填 "auto" 时，逐幕打分，>= auto_min 才上 LoRA。
# 四个信号全部取自分镜 JSON 本身，不认某个包的命名习惯，所以**换任何 zip 都能判**：
#   ① 标题：命中「武戏/打斗/交手…」直接定案；命中「文戏/对话/叙旧…」直接否决。
#   ② refs / refs_meta 里的「战斗态 / 战态 / 武态 / 战损」—— 分镜作者换角色卡
#      形态时留下的显式语义标记。当前包 9 幕武戏 9 幕全中，是最干净的一条。
#   ③ 动作动词加权密度：劈/斩/横扫/格挡/闪身/腾空/撞飞… 记 3 分；
#      冲/刺/爆/轰/扑/抓/撕/砸… 记 1 分。
#      **「撞」故意不计分** —— 文戏 ACT-11~23 每幕恰好都有一个「撞」（撞见/撞上），
#      计分会让 13 幕文戏全部误判。
#   ④ <d> 台词字数占比 < 0.8%：武戏没空说话。只作加分项，不单独定罪。
# 兜底：整包一幕后都没判出武戏 → 说明这个包的写法不认识（标题没标、没用战斗态卡、
#       动词也少）。此时**退回全幕生效**并告警 —— 宁可文戏多吃一点，也不能让武戏裸奔。
_COMBAT_T_YES = ("武戏", "打斗", "交手", "对决", "激战", "厮杀", "搏杀", "混战",
                 "拼杀", "死斗", "追打", "开打", "动作戏", "战斗")
_COMBAT_T_NO = ("文戏", "对话", "对白", "谈判", "叙旧", "交代", "过场")
_COMBAT_R_YES = ("战斗态", "战态", "武态", "战损", "负伤态")
_COMBAT_V3 = ("劈", "斩", "砍", "横扫", "格挡", "闪身", "翻滚", "蹬地", "挥砍",
              "抡", "踢", "膝撞", "撞飞", "打飞", "缠斗", "近身", "连击",
              "劈落", "回旋", "腾空", "缴械", "贴身", "反手", "压制", "硬接")
_COMBAT_V1 = ("冲", "刺", "爆", "轰", "扑", "抓", "撕", "甩", "砸", "崩",
              "掠", "弹", "拽", "顶", "架", "挡")
_COMBAT_CACHE = {}            # {ep_key: {no: (bool, score, why)}} —— key 带剧集根，避免串包


def _combat_score(act):
    """给一幕打武戏分。返回 (score, why_list)；why 只用于日志，判据全在分里。"""
    if not isinstance(act, dict):
        return 0, []
    title = str(act.get("title") or act.get("name") or "")
    prompt = str(act.get("prompt") or "")
    why = []
    for k in _COMBAT_T_NO:
        if k in title:
            return -999, ["标题否:" + k]
    # 分镜作者在 act.genre 显式标注「武戏/文戏」→ 与标题命中同等优先级，直接定案
    if str(act.get("genre") or "") == "武戏":
        return 999, ["genre:武戏"]
    if str(act.get("genre") or "") == "文戏":
        return -999, ["genre:文戏"]
    for k in _COMBAT_T_YES:
        if k in title:
            return 999, ["标题:" + k]
    s = 0
    blob = ""
    try:
        blob = json.dumps(act.get("refs"), ensure_ascii=False) + \
               json.dumps(act.get("refs_meta"), ensure_ascii=False)
    except Exception:
        blob = str(act.get("refs") or "") + str(act.get("refs_meta") or "")
    hit_r = [k for k in _COMBAT_R_YES if k in blob]
    if hit_r:
        # 只给 9 分（不到阈值的一半）。理由：文戏收尾也常用战斗态卡 —— 角色刚打完
        # 回到桌前，卡片还停在战态（本包 ACT-36「苏仪退场」就是）。12 分能让它单靠
        # 卡+动词混过 15 分线，9 分就必须再叠「台词极少」才够，正好把这种幕挡掉。
        s += 9
        why.append("卡:" + hit_r[0])
    n3 = sum(prompt.count(k) for k in _COMBAT_V3)
    n1 = sum(prompt.count(k) for k in _COMBAT_V1)
    if n3 or n1:
        s += n3 * 3 + n1
        why.append("动词%d(%d*3+%d)" % (n3 * 3 + n1, n3, n1))
    try:
        dh = "".join(re.findall(r"<d[^>]*>(.*?)</d>", prompt, re.S))
        ratio = len(dh) / max(1, len(prompt))
        if ratio < 0.008:
            s += 6
            why.append("台词%.1f%%" % (ratio * 100))
        elif ratio >= 0.02:
            why.append("台词%.1f%%(文)" % (ratio * 100))
    except Exception:
        pass
    return s, why


def _combat_acts_map():
    """当前剧集整包的武戏判定表 {幕号: (bool, score, why)}。按剧集根+数据指纹缓存。

    返回 None = 这一包一个武戏都没判出来（判据失效，调用方应退回全幕生效）。
    """
    data = STATE.get("data") or {}
    acts = (data or {}).get("acts") or []
    if not acts:
        return None
    try:
        key = "%s|%d" % (STATE.get("root") or "", len(acts))
        mt = os.path.getmtime(STATE.get("path") or "") if STATE.get("path") else 0
        key += "|%s" % mt
    except Exception:
        key = "%s|%d" % (STATE.get("root") or "", len(acts))
    # 改 auto_min / 换阈值也要让缓存失效，所以把配置 mtime 也塞进 key
    try:
        key += "|c%s" % os.path.getmtime(os.path.join(HERE, "config", "combat_lora.json"))
    except Exception:
        pass
    ck = _COMBAT_CACHE.get(key)
    if ck is not None:
        return ck
    th = 15
    try:
        th = int(_lora_cfg().get("auto_min") or 15)
    except Exception:
        th = 15
    mp, hit = {}, 0
    for a in acts:
        try:
            no = int(a.get("no") or 0)
        except Exception:
            continue
        sc, why = _combat_score(a)
        ok = sc >= th
        if ok:
            hit += 1
        mp[no] = (ok, sc, why)
    _COMBAT_CACHE.clear()          # 只留当前包，防无限长
    _COMBAT_CACHE[key] = mp
    if not hit:
        # 「0 幕武戏」有两种成因，必须分开处理：
        #   ① 判据失效（标题没标、战斗态卡没挂、动词少）→ 返回 None，
        #      调用方兜底按武戏链全幕生效；
        #   ② 作者逐幕在标题里写了「文戏」→ 这是人工定案，判定表是有效的，
        #      把 mp 交回调用方走文戏链。若这里也兜底成武戏，一个纯文戏包
        #      会整包挂上 Combat 0.65 + KinetiX 1.5，说话的口型与呼吸被
        #      战斗 LoRA 搅烂 —— ACT-32「人声稀烂」就是这条链叠出来的。
        explicit = sum(1 for v in mp.values() if v[1] <= -999)
        if explicit and explicit >= max(1, int(len(mp) * 0.6)):
            return mp
        return None
    return mp


def _motion_in_chain(loras):
    """链里 Motion_Repair 那条的索引；没有返回 None。按文件名匹配，大小写不敏感。"""
    for i, it in enumerate(loras or []):
        if "motion_repair" in str(it.get("file") or "").lower():
            return i
    return None


# 加速类 LoRA（6 步蒸馏）必须同时挂在文武两条链上：
# 它不改内容取向，只把采样压到少步可用。少了它，6 步就是裸跑，必糊。
_ACCEL_WORDS = ("pika", "lightning", "lcm", "turbo", "hyper", "dmd", "sprint")


def _is_accel_lora(it):
    """这条是不是「少步加速」LoRA。显式 global:true 也算，方便挂别的加速件。"""
    if not isinstance(it, dict):
        return False
    if it.get("global") is True:
        return True
    f = str(it.get("file") or "").lower()
    return any(w in f for w in _ACCEL_WORDS)


def _accel_in_chain(loras):
    return [dict(it) for it in (loras or []) if _is_accel_lora(it) and it.get("enabled", True)]


def _dialogue_loras(cfg, combat_loras):
    """从武戏链派生文戏链。

    文戏只留一条 Motion_Repair_V2（通用动作连续性修复，Civitai 明确写了
    适用走路/舞蹈/多人互动，不只是战斗），强度自动降到配置值（默认 0.18，
    落在作者建议的「配 Combat 时 0.5-0.7、单用 0.9」之下——文戏只需要
    修偶发掉帧，不需要重构动作节奏）。Combat V2 与 KinetiX 是武戏专用，
    文戏挂上会凭空加挥械动作，一律不进这条链。

    配置 `chains.dialogue` 若显式给出，则完全按它走（可留空数组＝文戏不挂）。
    """
    chains = cfg.get("chains") or {}
    # 空数组 = 没配，走自动派生；要「文戏一条都不挂」就显式放一条 enabled:false
    if (isinstance(chains, dict) and isinstance(chains.get("dialogue"), list)
            and chains["dialogue"]):
        return _norm_loras({"loras": chains["dialogue"]}), "配置 chains.dialogue"
    mi = _motion_in_chain(combat_loras)
    if mi is None:
        # 没有 Motion_Repair：文戏不挂动作件，但加速件仍要挂
        return _accel_in_chain(_norm_loras(cfg)), "武戏链里没有 Motion_Repair → 文戏只挂加速件"
    try:
        w = float(cfg.get("dialogue_motion_w") or 0.18)
    except Exception:
        w = 0.18
    w = max(0.05, min(0.30, w))          # 用户给的 0.15-0.2 区间，留一点调节余量
    out = [dict(combat_loras[mi])]
    out[0]["w"] = round(w, 3)
    out[0]["w2"] = round(w * 0.7, 3)     # 二采再降一档：作者建议二采 0.2-0.3
    out[0]["enabled"] = True
    # 加速件沿用它自己的强度（不走文戏降权）：蒸馏 LoRA 靠强度维持「少步可用」，
    # 降到 0.3 就等于退回非蒸馏模型却只给 6 步 —— 那才是糊的根源。
    have = {str(x.get("file") or "").lower() for x in out}
    for ac in _accel_in_chain(_norm_loras(cfg)):
        if str(ac.get("file") or "").lower() not in have:
            out.append(ac)
    return out, "自动降权 %.2f/%.2f ＋ 加速件 %d 条" % (
        out[0]["w"], out[0]["w2"], len(out) - 1)


def _select_lora_chain(cfg, RENDER):
    """按当前幕判定文武戏，返回 (要挂的链, 说明)。判定失败一律退回武戏链（兜底）。"""
    all_loras = _norm_loras(cfg)
    chains = cfg.get("chains") or {}
    combat = (all_loras if not (isinstance(chains, dict) and "combat" in chains)
              else _norm_loras({"loras": chains.get("combat") or []}))

    def _as_dialogue(reason):
        dlg, how = _dialogue_loras(cfg, combat)
        RENDER["lora_note"] = "文戏 → %s（%s）" % (reason, how)
        return dlg

    acts = cfg.get("acts")
    auto = isinstance(acts, str) and acts.strip().lower() == "auto"
    if auto:
        try:
            cur = int(RENDER.get("current_no") or 0)
        except Exception:
            cur = 0
        mp = _combat_acts_map()
        # ⚠️ 三种「判不出来」的情况一律按武戏链全幕生效，绝不静默不挂。
        fallback = ""
        if not mp:
            fallback = "本包判不出武戏幕（分镜表没读到）→ 按武戏链全幕生效"
        else:
            yes = sorted(k for k, v in mp.items() if v[0])
            if not RENDER.get("lora_auto_logged"):
                RENDER["lora_auto_logged"] = True
                RENDER["messages"].append(
                    "🥊 打斗 LoRA·auto 判定：%d/%d 幕为武戏%s"
                    % (len(yes), len(mp),
                       ("（" + "、".join("ACT-%02d" % x for x in yes[:12]) +
                        ("…" if len(yes) > 12 else "") + "）") if yes else ""))
            if not yes:
                # 全包没武戏，但如果是作者逐幕标了「文戏」，那是定案不是失效，
                # 必须走文戏链（纯文戏包整包挂战斗 LoRA 会把说话动作搅烂）。
                explicit = sum(1 for v in mp.values() if v[1] <= -999)
                if explicit and explicit >= max(1, int(len(mp) * 0.6)):
                    return _as_dialogue("全包 %d/%d 幕标题明确标「文戏」"
                                        % (explicit, len(mp)))
                fallback = "全包 0 幕判为武戏 → 按武戏链全幕生效（判据不适配这个包）"
            elif cur and cur not in mp:
                fallback = "ACT-%02d 不在分镜表里 → 按武戏链全幕生效" % cur
        if fallback:
            RENDER["lora_note"] = fallback
            if not RENDER.get("lora_fallback_logged"):
                RENDER["lora_fallback_logged"] = True
                RENDER["messages"].append(
                    "⚠️ 打斗 LoRA：%s（config/combat_lora.json 可把 acts 改成幕号列表）" % fallback)
            return combat
        if cur:
            ok, sc, why = mp.get(cur, (False, 0, []))
            if not ok:
                return _as_dialogue("分 %d · %s" % (sc, "、".join(why[:3])))
            RENDER["lora_note"] = "武戏 → 挂（分 %d · %s）" % (sc, "、".join(why[:2]))
        return combat
    if acts:
        try:
            cur = int(RENDER.get("current_no") or 0)
        except Exception:
            cur = 0
        try:
            want = [int(x) for x in acts]
        except Exception:
            want = []
        if cur and want and cur not in want:
            return _as_dialogue("不在 acts 列表 %s 里" % want)
        RENDER["lora_note"] = "在 acts 列表里 → 挂武戏链"
    return combat


def _apply_combat_lora(body, port=None):
    """在 /prompt 提交前，把 LoRA 插进一采/二采的 model 链。返回插入条数。

    只动「model」这一根线：不碰 conditioning、不碰 latent，与首帧锚定的
    MiniMaxH3AddGuide 完全正交，两者可以同时开。

    2026-11-22：按幕号选链——武戏挂 Combat+KinetiX(+Motion)，
    文戏只挂降权后的 Motion_Repair_V2。标题前缀「武戏」「文戏」直接定案。
    """
    cfg = _lora_cfg()
    if not cfg.get("enabled"):
        return 0
    RENDER["lora_note"] = ""
    loras = _select_lora_chain(cfg, RENDER)
    if not loras:
        return 0
    wf = (body or {}).get("prompt")
    if not isinstance(wf, dict):
        return 0
    port = port or "8188"

    # 先把文件名解析成 ComfyUI 认的 lora_name。缺一条只跳过那一条，
    # 绝不整链放弃 —— 三条里少一条也比全裸奔强。
    chain, missing = _match_chain(loras, port)
    if not chain and missing:
        # 全都没匹配上：先怀疑「名单本身是空的」（ComfyUI 当时没起 / 代理拦截），
        # 强制重查一次再说。名字没错却整链失效，九成是这里。
        if _lora_names(port, force=True):
            chain, missing = _match_chain(loras, port)
        else:
            RENDER["messages"].append(
                "⚠️ 取不到 ComfyUI(:%s) 的 LoRA 名单%s → 本幕按原样渲（先确认 ComfyUI 开着、端口对）"
                % (port, ("：" + _LORA_LAST_ERR[0]) if _LORA_LAST_ERR[0] else ""))
            return 0
    if missing:
        RENDER["messages"].append(
            "⚠️ ComfyUI(:%s) 里找不到 LoRA：%s → 跳过，其余照挂（共 %d 个候选名）"
            % (port, "、".join(missing), len(_lora_names(port))))
    if not chain:
        RENDER["messages"].append("⚠️ LoRA 链一条都没解析出来 → 本幕按原样渲")
        return 0

    # 锚点：优先 EasyCache（一改两吃），没有就退 BasicGuider
    anchors = [str(nid) for nid, nd in wf.items()
               if str((nd or {}).get("class_type")) == "EasyCache"]
    if not anchors:
        anchors = [str(nid) for nid, nd in wf.items()
                   if str((nd or {}).get("class_type")) == "BasicGuider"]
    used, idx = 0, 0
    per_stage = {1: [], 2: []}
    for aid in anchors:
        node = wf.get(aid)
        if not isinstance(node, dict):
            continue
        prev = (node.get("inputs") or {}).get("model")
        if not (isinstance(prev, list) and len(prev) == 2):
            continue
        st = _lora_stage(wf, aid)
        changed = False
        for nm, it in chain:
            try:
                w = float(it.get("w2" if st == 2 else "w") or 0)
            except Exception:
                w = 0.0
            if w <= 0:                     # 0 = 这条不挂，链上不留节点
                continue
            nid = str(910 + idx)
            while nid in wf:
                idx += 1
                nid = str(910 + idx)
            wf[nid] = {"class_type": "LoraLoaderModelOnly",
                       "inputs": {"model": list(prev), "lora_name": nm,
                                  "strength_model": w},
                       "_meta": {"title": "LoRA · %s · %d采 %.2f" % (nm, st, w)}}
            prev = [nid, 0]
            per_stage[st].append("%s %.2f" % (nm.replace(".safetensors", ""), w))
            used += 1
            changed = True
            idx += 1
        if changed:
            node["inputs"]["model"] = prev
    if used:
        tag = "｜".join("%d采 %s" % (s, " + ".join(per_stage[s]))
                        for s in (1, 2) if per_stage[s])
        RENDER["messages"].append("🥊 LoRA 链（%d 条）：%s" % (len(chain), tag))
        RENDER["lora_last"] = tag
    return used


# ---------------- LoRA 链配置 API（设置页 ⑤） ----------------
# 2026-11-20：单条 LoRA 改成链。设置页每行一条，勾选 + 文件名 + 强度，
# 从下往上串进 model 链（list 顺序 = 串联顺序）。改完写回 combat_lora.json，
# _lora_cfg 按 mtime 重读，所以下一幕就生效，不用重启工作台。
@app.get("/api/lora/cfg")
def api_lora_cfg_get(refresh: str = ""):
    cfg = _lora_cfg()
    loras = _norm_loras(cfg)
    # 问当前后端那个端口（云端 = 隧道 8189），不然设置页拿本机名单冒充云端的
    _lp = _lora_port()
    names = _lora_names(_lp, force=bool(refresh))
    online = bool(names)
    out = []
    for it in loras:
        d = dict(it)
        # found=None 表示 ComfyUI 未在线，前端不标红（否则全红误导）
        d["found"] = bool(_resolve_lora(it["file"], _lp)) if online else None
        out.append(d)
    chains = cfg.get("chains") or {}
    return {"ok": True,
            "enabled": bool(cfg.get("enabled")),
            "acts": cfg.get("acts", "auto"),
            "auto_min": int(cfg.get("auto_min") or 15),
            "dialogue_motion_w": float(cfg.get("dialogue_motion_w") or 0.18),
            "chains": {"combat": chains.get("combat") if isinstance(chains, dict) else None,
                       "dialogue": chains.get("dialogue") if isinstance(chains, dict) else None},
            "loras": out,
            "comfy_online": online,
            "port": _lp,
            "backend": _render_backend(),
            "candidates": names}


@app.post("/api/lora/cfg")
def api_lora_cfg_post(req: dict):
    try:
        with open(LORA_CFG_PATH, encoding="utf-8") as f:
            cur = json.load(f) or {}
    except Exception:
        cur = {}
    if "enabled" in req:
        cur["enabled"] = bool(req.get("enabled"))
    if req.get("acts") not in (None, ""):
        cur["acts"] = req.get("acts")
    if req.get("auto_min") not in (None, ""):
        try:
            cur["auto_min"] = max(0, min(100, int(req["auto_min"])))
        except Exception:
            pass
    # 2026-11-22：前端保存主链时同步更新 chains.combat，chains.dialogue 保持不动
    if isinstance(req.get("loras"), list) and isinstance(cur.get("chains"), dict):
        cur["chains"]["combat"] = [
            {"file": str(it.get("file") or "").strip(),
             "w": float(it.get("w") or 0), "w2": float(it.get("w2") or it.get("w") or 0),
             "enabled": bool(it.get("enabled", True))}
            for it in req["loras"] if isinstance(it, dict) and str(it.get("file") or "").strip()
        ]
    if req.get("dialogue_motion_w") not in (None, ""):
        try:
            cur["dialogue_motion_w"] = max(0.05, min(0.30, float(req["dialogue_motion_w"])))
        except Exception:
            pass
    if isinstance(req.get("loras"), list):
        rows = []
        for it in req["loras"]:
            if not isinstance(it, dict):
                continue
            fn = str(it.get("file") or "").strip()
            if not fn:
                continue
            try:
                w = float(it["w"]) if it.get("w") is not None else 0.0
            except Exception:
                w = 0.0
            try:
                w2 = float(it["w2"]) if it.get("w2") is not None else w
            except Exception:
                w2 = w
            rows.append({"file": fn,
                         "w": round(max(0.0, min(4.0, w)), 3),
                         "w2": round(max(0.0, min(4.0, w2)), 3),
                         "enabled": bool(it.get("enabled", True))})
        cur["loras"] = rows
        # 旧版单条字段一并清掉，免得两套数据打架
        for k in ("file", "w1", "w2"):
            cur.pop(k, None)
    try:
        os.makedirs(os.path.dirname(LORA_CFG_PATH), exist_ok=True)
        with open(LORA_CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=1)
    except Exception as e:
        return {"ok": False, "msg": "保存失败：%s" % e}
    _LORA_CFG[0], _LORA_CFG[1] = 0.0, None      # 下一幕强制重读
    return {"ok": True, "msg": "已保存 LoRA 链（下一幕生效，不用重启）"}


# ---------------- 每幕规格日志：让「这一幕为什么这么慢」有据可查 ----------------
# 35s/it 到底是帧数多了、分辨率高了、参考图多了，还是 LoRA 让编译图散了？
# 以前这些问题只能靠事后翻 ComfyUI 的 comfyui.log，而它不记分辨率也不记参考图张数。
# 这里在提交那一刻，直接从真的发出去的那份 payload 里把自变量量出来落盘。
_SAFE_EXPR_RE = re.compile(r"^[-0-9a-zA-Z_*+()%.,\s]+$")
_PERF_PREV = {}


def _wf_num(wf, ref, depth=0):
    """把输入端口解析成数字：支持字面量、[节点, 槽]，以及再套一层的 value 引用。"""
    if isinstance(ref, bool):
        return None
    if isinstance(ref, (int, float)):
        return float(ref)
    if not (isinstance(ref, list) and len(ref) == 2) or depth > 4:
        return None
    node = wf.get(str(ref[0]))
    if not isinstance(node, dict):
        return None
    ins = node.get("inputs") or {}
    for k in ("value", "float", "int", "number", "seconds"):
        v = ins.get(k)
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, list):
            got = _wf_num(wf, v, depth + 1)
            if got is not None:
                return got
    return None


def _mp_to_wh(mp, aspect, multiple):
    """复刻 ResolutionSelector 的算法。注意它拿 1024×1024 当 1MP，不是 1e6，
    所以 0.4MP 算出来是 864×480、0.6MP 是 1056×608、0.7MP 是 1152×640。"""
    try:
        m = re.search(r"(\d+)\s*:\s*(\d+)", str(aspect or ""))
        wr, hr = (float(m.group(1)), float(m.group(2))) if m else (1.0, 1.0)
        scale = (float(mp) * 1024.0 * 1024.0 / (wr * hr)) ** 0.5
        mult = int(multiple) or 8
        return (int(round(wr * scale / mult)) * mult,
                int(round(hr * scale / mult)) * mult)
    except Exception:
        return None


def _wf_act_spec(wf):
    """从 payload 里量出这一幕的规格：秒数/帧数/两采分辨率/步数/参考图数。"""
    spec = {"res": [], "steps": [], "refs": 0}
    if not isinstance(wf, dict):
        return spec
    for nid in sorted(wf, key=lambda x: (len(str(x)), str(x))):
        node = wf.get(nid)
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "")
        ins = node.get("inputs") or {}
        if ct == "ComfyMathExpression" and "frames" not in spec:
            expr = str(ins.get("expression") or "")
            if "24" not in expr:                       # 认帧数表达式，别认到别的数学节点
                continue
            a = _wf_num(wf, ins.get("values.a"))
            if a is None:
                continue
            spec["sec"] = round(a, 2)
            try:
                if _SAFE_EXPR_RE.match(expr):
                    # 必须整词替换：str.replace("a", ...) 会把 max 拆成 m(5.0)x（踩过）
                    expr2 = re.sub(r"\ba\b", "(%r)" % float(a), expr)
                    val = eval(expr2, {"__builtins__": {}},
                               {"max": max, "min": min, "round": round, "abs": abs})
                    spec["frames"] = int(round(float(val)))
            except Exception:
                pass
        elif ct == "ResolutionSelector":
            wh = _mp_to_wh(ins.get("megapixels"), ins.get("aspect_ratio"),
                           ins.get("multiple"))
            if wh:
                tag = str(((node.get("_meta") or {}).get("title")) or "").strip()
                spec["res"].append("%s%.2fMP %d×%d"
                                   % ((tag + " ") if tag else "",
                                      float(ins.get("megapixels") or 0), wh[0], wh[1]))
        elif ct == "BasicScheduler":
            st = _wf_num(wf, ins.get("steps"))
            if st:
                spec["steps"].append(int(st))
        n_ref = sum(1 for k, v in ins.items()
                    if str(k).startswith("ref_images.ref_image_")
                    and isinstance(v, list))
        spec["refs"] = max(spec["refs"], n_ref)
    return spec


def _log_act_spec(body, port=None):
    """提交瞬间记一行「本幕规格」到渲染日志 + logs/render_perf.jsonl。

    只对视频工作流生效（靠帧数表达式里的 24fps 认），画布出图那种不写。
    顺手把「上一幕到本幕提交」的墙钟差也记下来，这样单幕耗时不用再靠人掐表。
    """
    spec = _wf_act_spec((body or {}).get("prompt") or {})
    if not spec.get("frames") and not spec.get("res"):
        return
    try:
        act = int(RENDER.get("current_no") or 0)
    except Exception:
        act = 0
    # 同一幕常会提交两次（主采样 + 收尾小任务），规格完全一样就只记一次
    key = (act, spec.get("frames"), tuple(spec["res"]), tuple(spec["steps"]))
    pv = _PERF_PREV.get("key")
    if pv == key and (time.time() - float(_PERF_PREV.get("ts") or 0)) < 600:
        return
    now = time.time()
    rec = {
        "at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "episode": os.path.basename((STATE.get("root") or STATE.get("path") or "").rstrip("\\/")),
        "act": act,
        "sec": spec.get("sec"),
        "frames": spec.get("frames"),
        "res": spec["res"],
        "steps": spec["steps"],
        "refs": int(spec["refs"] or 0),
        "lora": RENDER.get("lora_last") or None,
        "lora_note": RENDER.get("lora_note") or "",
        "port": str(port or ""),
    }
    if _PERF_PREV.get("ts"):
        rec["prev_act"] = _PERF_PREV.get("act")
        rec["prev_elapsed_s"] = round(now - float(_PERF_PREV["ts"]), 1)
    _PERF_PREV.update(key=key, ts=now, act=act)
    bits = []
    if rec["sec"]:
        bits.append("%.1fs" % float(rec["sec"]))
    if rec["frames"]:
        bits.append("%d 帧" % int(rec["frames"]))
    bits.extend(rec["res"])
    if rec["steps"]:
        bits.append("步数 " + "+".join(str(x) for x in rec["steps"]))
    bits.append("参考图 %d 张" % rec["refs"])
    bits.append("LoRA " + (rec["lora"] or ("不挂（%s）" % rec["lora_note"]
                                           if rec["lora_note"] else "关")))
    RENDER["messages"].append(("📐 ACT-%02d 本幕规格：%s" % (act, " · ".join(bits)))
                              if act else ("📐 本幕规格：" + " · ".join(bits)))
    try:
        d = os.path.join(HERE, "logs")
        if not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "render_perf.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _seed_hook_install():
    global _SEED_HOOK_POST, _SEED_HOOK_SESS, _SEED_HOOK_GET, _SEED_HOOK_SESS_GET
    if _SEED_HOOK_POST is not None:
        return
    try:
        import requests as _rq
        _SEED_HOOK_POST = _rq.post
        _SEED_HOOK_SESS = _rq.Session.post
        _SEED_HOOK_GET = _rq.get
        _SEED_HOOK_SESS_GET = _rq.Session.get

        def _rewrite(url, kw):
            try:
                if not _is_comfy_submit(url, kw):
                    return
                _apply_wf_template(kw["json"])
                _pt = re.search(r":(\d+)/", str(url))
                _port = _pt.group(1) if _pt else None
                # 先摘掉云端没有的透传节点：它必须在 LoRA / AddGuide 之前做，
                # 否则后续钩子会把新节点接到一个即将被删掉的节点上。
                try:
                    _bypass_missing_passthrough(kw["json"], _port)
                except Exception as _ne:
                    RENDER["messages"].append("⚠️ 节点兼容处理失败：%s" % _ne)
                # 二采前的那一跳放大：RTX VSR 走 NvVFX，在 CUDA 13 驱动上初始化不了，
                # 改由 Real-ESRGAN 4x 超分后再缩回目标尺寸。必须在模板覆盖 213 之后做。
                # 先按后端定方式：本机保持 nvidia_rtx_vsr，只有云端才换 real_esrgan。
                try:
                    _m = _sync_upscale_mode(kw["json"])
                    if _m == _UPSCALE_CLOUD_METHOD:
                        _apply_upscale_model(kw["json"], _port)
                except Exception as _ue:
                    RENDER["messages"].append("⚠️ 超分注入失败（本幕走普通缩放）：%s" % _ue)
                # 打斗 LoRA 先插：它只动 model 线，插完 AddGuide 再动 conditioning，
                # 两者互不影响；反过来的话 AddGuide 的报错会连累 LoRA 不生效。
                try:
                    _apply_combat_lora(kw["json"], _port)
                except Exception as _le:
                    RENDER["messages"].append("⚠️ 打斗 LoRA 注入失败：%s" % _le)
                try:
                    _g = _apply_first_guide(kw["json"], _port)
                    if _g and (_CUR_CLIP[0] or _CUR_GUIDE[0]):
                        if _CUR_CLIP[0]:
                            RENDER["messages"].append(
                                "🧬 latent 续接：第 0–%d 帧 = 上一幕末 %d 帧片段（改接 %d 个采样入口）"
                                % (len(_CUR_CLIP[0]) - 1, len(_CUR_CLIP[0]), _g))
                        else:
                            RENDER["messages"].append(
                                "📌 首帧锚定：第 0 帧 = %s（改接 %d 个采样入口）" % (_CUR_GUIDE[0], _g))
                except Exception as _ge:
                    RENDER["messages"].append("⚠️ 首帧锚定注入失败：%s" % _ge)
                # 送进模型的参考图清单：尾帧图若还混在里面，说明它又会被当「参考」而不是首帧
                try:
                    _wf = (kw["json"] or {}).get("prompt") or {}
                    _rip = []
                    for _nid, _nd in _wf.items():
                        for _k, _v in ((_nd or {}).get("inputs") or {}).items():
                            if not str(_k).startswith("ref_images.ref_image_"):
                                continue
                            _src = _wf.get(str(_v[0])) if isinstance(_v, list) else None
                            _nm = str(((_src or {}).get("inputs") or {}).get("image") or "")
                            if _nm:
                                _rip.append(os.path.basename(_nm))
                            else:
                                _rip.append(str(_k).rsplit("_", 1)[-1])
                    if _rip:
                        RENDER["messages"].append("🧩 本幕参考图 %d 张：%s"
                                                  % (len(_rip), "、".join(_rip)))
                except Exception:
                    pass
                try:
                    _log_act_spec(kw["json"], _port)
                except Exception:
                    pass
                s = _CUR_SEED[0]
                if s and s > 0:
                    _apply_seed_to_payload(kw["json"], s)
            except Exception:
                pass

        def _hooked_post(url, **kw):
            _abort_guard(url)
            _rewrite(url, kw)
            return _SEED_HOOK_POST(url, **kw)

        def _hooked_sess_post(self, url, **kw):
            _abort_guard(url)
            _rewrite(url, kw)
            return _SEED_HOOK_SESS(self, url, **kw)

        def _hooked_get(url, **kw):
            _abort_guard(url)
            return _SEED_HOOK_GET(url, **kw)

        def _hooked_sess_get(self, url, **kw):
            _abort_guard(url)
            return _SEED_HOOK_SESS_GET(self, url, **kw)

        _rq.post = _hooked_post
        _rq.Session.post = _hooked_sess_post
        _rq.get = _hooked_get
        _rq.Session.get = _hooked_sess_get
    except Exception:
        _SEED_HOOK_POST = _SEED_HOOK_SESS = None
        _SEED_HOOK_GET = _SEED_HOOK_SESS_GET = None


def _seed_hook_remove(gen=None):
    """撤回钩子。传 gen 时只撤自己那一代（防止僵尸线程撤掉新任务的钩子）。"""
    global _SEED_HOOK_POST, _SEED_HOOK_SESS, _SEED_HOOK_GET, _SEED_HOOK_SESS_GET
    if gen is not None and RENDER.get("gen") != gen:
        return
    if _SEED_HOOK_POST is None and _SEED_HOOK_SESS is None:
        return
    try:
        import requests as _rq
        if _SEED_HOOK_POST is not None:
            _rq.post = _SEED_HOOK_POST
        if _SEED_HOOK_SESS is not None:
            _rq.Session.post = _SEED_HOOK_SESS
        if _SEED_HOOK_GET is not None:
            _rq.get = _SEED_HOOK_GET
        if _SEED_HOOK_SESS_GET is not None:
            _rq.Session.get = _SEED_HOOK_SESS_GET
    except Exception:
        pass
    _SEED_HOOK_POST = _SEED_HOOK_SESS = None
    _SEED_HOOK_GET = _SEED_HOOK_SESS_GET = None


def _render_worker(req: RenderReq):
    my_gen = RENDER["gen"] = (RENDER.get("gen") or 0) + 1
    RENDER["running"] = True
    RENDER["worker_alive"] = True
    RENDER["stop"] = False
    RENDER["stop_at"] = None
    RENDER["messages"] = []
    RENDER["video"] = None
    RENDER["error"] = None
    RENDER["done"] = 0
    RENDER["current"] = None
    RENDER["current_no"] = None
    RENDER["current_started"] = None
    RENDER["plan"] = []
    RENDER.pop("lora_auto_logged", None)   # 每轮渲染重新打一次武戏判定汇总
    RENDER.pop("lora_fallback_logged", None)
    RENDER["lora_note"] = ""               # 本幕 LoRA 决定（挂/不挂 + 理由）
    RENDER["lora_last"] = ""               # 本幕实际插入的权重串（1采 0.70，2采 0.45）
    RENDER["plan_done"] = []
    import time as _t
    RENDER["started"] = _t.time()
    # 让用户在本批日志里直接看到片尾剪裁状态（默认关闭＝成片保留 ComfyUI 原始时长）
    try:
        RENDER["messages"].append(
            "✂️ 片尾回落剪裁：开启（会剪掉片尾糊回锚定图的那段）"
            if _trim_backfall_on() else
            "🎞 片尾回落剪裁：关闭 → 成片按 ComfyUI 原始时长归档（下一幕首帧仍取「新内容末刻」）")
    except Exception:
        pass
    # 本轮实际用过的种子（幕 → 种子），结束统一追加到 logs/render_seeds.jsonl
    _seeds_used = {}
    _st_path = STATE.get("path") or ""
    try:
        data = STATE["data"]
        if not data:
            raise RuntimeError("没有已加载的分镜数据")
        # ---- 筛选目标幕 ----
        acts = data.get("acts") or []
        if req.acts:
            want = {str(a) for a in req.acts}
            sel_acts = [a for a in acts if ("ACT-%02d" % a.get("no")) in want or str(a.get("no")) in want]
        elif req.segment:
            sel_acts = [a for a in acts if (a.get("group") or 0) == req.segment]
        else:
            sel_acts = acts
        if not sel_acts:
            raise RuntimeError("没有匹配的幕（segment=%s acts=%s）" % (req.segment, req.acts))
        # ---- 渲染后端：本地 ComfyUI 或 RunningHub 云端（本地回环代理）----
        comfy_port = str(req.comfy_port or "8188")
        _rhp = None
        _be = _render_backend()
        if _be == "custom":
            try:
                _rhp = custom_api.video_proxy(
                    prefer=(_gen_settings().get("custom_video_id") or ""), log=_rh_log)
            except Exception as e:
                raise RuntimeError("自定义视频接口不可用：%s" % e)
            _rhp.last_error = ""
            _rhp.fatal = ""
            comfy_port = str(_rhp.port)
            RENDER["messages"].append(
                "🔌 云端渲染：自定义接口「%s」（代理 127.0.0.1:%d）"
                % (_rhp.item.get("name"), _rhp.port))
        elif _be == "rhtv":
            cfg = _rhtv_cfg()
            if not (cfg.get("jwt") or "").strip():
                raise RuntimeError("rhTV 通道已开启，但没填登录态 JWT（⚙ 设置 → 云端渲染 → rhTV）")
            if not str(cfg.get("canvas_id") or "").strip().isdigit():
                raise RuntimeError("rhTV 通道需要画布 ID（纯数字，画布地址栏 /canvas/<这串数字>）")
            try:
                _rhp = rhtv_bridge.shared(cfg, log=_rh_log)
            except Exception as e:
                raise RuntimeError("rhTV 代理启动失败：%s" % e)
            _rhp.last_error = ""
            _rhp.fatal = ""
            comfy_port = str(_rhp.port)
            RENDER["messages"].append(
                "🆓 云端渲染：rhTV 画布（代理 127.0.0.1:%d · 画布 %s · %s · 平台内计费）"
                % (_rhp.port, cfg.get("canvas_id"), cfg.get("resolution") or "768p"))
        elif _be == "runninghub":
            cfg = _rh_cfg()
            if not (cfg.get("api_key") or "").strip():
                raise RuntimeError("云端渲染已开启，但没填 RunningHub API Key（⚙ 设置 → 云端渲染）")
            try:
                _rhp = rh_bridge.shared(cfg, log=_rh_log)
            except Exception as e:
                raise RuntimeError("RunningHub 代理启动失败：%s" % e)
            _rhp.last_error = ""
            _rhp.fatal = ""
            comfy_port = str(_rhp.port)
            RENDER["messages"].append(
                "☁️ 云端渲染：RunningHub（代理 127.0.0.1:%d → %s%s）"
                % (_rhp.port, cfg.get("base"),
                   ("，实例 " + cfg["instance"]) if cfg.get("instance") else ""))
        elif _be == "autodl":
            cfg = _autodl_cfg()
            if not (cfg.get("host") or "").strip():
                raise RuntimeError("AutoDL 后端已开启，但没填实例地址（⚙ 设置 → 云端渲染 → AutoDL）")
            try:
                _rhp = autodl_bridge.shared(cfg, log=_rh_log)
            except Exception as e:
                raise RuntimeError("AutoDL 隧道建立失败：%s" % e)
            _rhp.last_error = ""
            _rhp.fatal = ""
            comfy_port = str(_rhp.port)
            RENDER["messages"].append(
                "🟢 云端渲染：AutoDL 实例（隧道 127.0.0.1:%d → %s:%d · 远端 ComfyUI %d）"
                % (_rhp.port, cfg.get("host"), int(cfg.get("ssh_port") or 22),
                   int(cfg.get("remote_port") or 6006)))
            # 首帧锚定 / LoRA 注入都靠遍历 payload 节点号，云端节点结构必须与本地工作流
            # 一致才有意义。这里只提醒一次，逐项核对交给「环境自检」接口。
            RENDER["messages"].append(
                "ℹ️ 云端环境未自动校验，第一次接入请先点「环境自检」确认节点与模型齐备")
        _rp_aspect = _comfy_params_aspect(req.params or {})
        args = build_render_args(sel_acts, comfy_port=comfy_port,
                                 params=_rp_aspect)
        positional = args["positional"]
        sel_labels = args["sel_labels"]
        sorted_names = args["sorted_names"]
        RENDER["total"] = len(sel_acts)
        RENDER["plan"] = list(sel_labels)
        # 路线 / 参数 / 阶段：给「剧集结构」页流光跑马灯用（与 tela worker 同一套字段）
        _P = args.get("params") or {}
        _be_lbl = {"custom": "云端 API·自定义", "rhtv": "云端 API·rhTV",
                   "runninghub": "云端 API·RunningHub",
                   "autodl": "云端 API·AutoDL"}.get(_be)
        _ratio_lbl, _ = _aspect_of_params(_P)
        RENDER["route"] = _be_lbl or "ComfyUI 双采"
        RENDER["params"] = _comfy_ui_params(_P, _ratio_lbl)
        RENDER["stages"] = _comfy_ui_stages(
            int(_P.get("steps1") or 8), float(_P.get("res1_mp") or 0.4),
            int(_P.get("steps2") or 6), float(_P.get("res2_mp") or 0.6), _ratio_lbl)
        RENDER["stage_idx"] = 0
        RENDER["stage_t0"] = _t.time()
        _r_st_ix = {p["k"]: i for i, p in enumerate(RENDER["stages"])}

        def _r_set_stage(k):
            j = _r_st_ix.get(k)
            if j is None or j == RENDER.get("stage_idx"):
                return
            RENDER["stage_idx"] = j
            RENDER["stage_t0"] = _t.time()

        if req.force:
            try:
                pp = _progress_path()
                if os.path.isfile(pp):
                    with open(pp, encoding="utf-8") as f:
                        pg = json.load(f)
                    node = pg.get("done") if isinstance(pg.get("done"), dict) else pg
                    if isinstance(node, dict):
                        for lb in sel_labels:
                            node.pop(lb, None)
                        with open(pp, "w", encoding="utf-8") as f:
                            json.dump(pg, f, ensure_ascii=False, indent=1)
                        RENDER["messages"].append("♻️ 已清除 %d 幕的断点记录，强制重渲" % len(sel_labels))
            except Exception as fe:
                RENDER["messages"].append("⚠️ 清理断点失败：%s" % fe)

        RENDER["messages"].append("🚀 渲染启动：%d 幕 · 资产 %d 项（逐幕驱动，末帧→下一幕首帧锚定）" % (len(sel_acts), len(sorted_names)))
        # 2026-10-26 起「尾帧接力」这个开关只影响旧行为；新链路一律走首帧锚定（见 _apply_first_guide）。
        try:
            _relay = bool(UIL.rs.get("tail_relay")) if hasattr(UIL, "rs") else True
        except Exception:
            _relay = True
        if _relay:
            RENDER["messages"].append(
                "ℹ️ 尾帧接力开关=开，但新链路不再把末帧塞参考图槽 → 本开关对本轮无效")
        _seed_hook_install()
        import re as _re
        _ts = time.strftime("%Y%m%d_%H%M%S")
        _base = os.path.splitext(STATE.get("name") or "render")[0]
        acts_by = {int(a.get("no") or 0): a for a in (STATE["data"] or {}).get("acts") or []}
        # 续接开关：首帧锚定 / latent 片段续接（config/continuity.json，可在设置里改）
        _CONT = continuity.load()
        RENDER["messages"].append(
            "🔗 续接：首帧锚定 %s · latent 片段续接 %s"
            % ("开" if _CONT.get("first_frame") else "关",
               ("开（%d 帧）" % int(_CONT.get("latent_frames") or 5)) if _CONT.get("latent") else "关"))

        def _auto_first(no, src):
            """渲染完一幕：抽末帧 → 清晰化 → 存成本幕+1 的首帧锚定图。"""
            try:
                nxt = acts_by.get(no + 1)
                if not nxt:
                    return
                cur = acts_by.get(no) or {}
                if _cross_scene(cur, nxt):
                    RENDER["messages"].append(
                        "⏭ ACT-%02d 与上一幕不是同一场景 → 不生成首帧锚定图"
                        "（免得把上一场的人和背景带进来）" % (no + 1))
                    return
                if _lead_changed(cur, nxt):
                    RENDER["messages"].append(
                        "⏭ ACT-%02d 主主体换人（%s → %s）→ 不生成首帧锚定图"
                        "（免得把上一幕的主角钉成本幕第 0 帧）"
                        % (no + 1, _lead_name(cur), _lead_name(nxt)))
                    _drop_stale_first(no + 1)
                    return
                dur = round(tc(cur.get("end")) - tc(cur.get("start")), 2) or 5.0
                ok, p, how = _make_first(no, src, dur)
                if ok:
                    RENDER["messages"].append(
                        "📌 ACT-%02d 末帧已存 → ACT-%02d 首帧锚定图（%s）" % (no, no + 1, how))
                else:
                    RENDER["messages"].append("⚠️ 首帧图生成跳过：%s" % how)
            except Exception as te:
                RENDER["messages"].append("⚠️ 首帧图生成异常：%s" % te)

        def _ensure_first(act):
            """渲染前兜底：本幕首帧图缺失，或上一幕成片比它新（==上一幕才渲过/重渲过）→ 现场刷一次。"""
            try:
                no = int(act.get("no") or 0)
                if no <= 1:
                    return
                prev = acts_by.get(no - 1)
                if not prev:
                    return
                if _cross_scene(prev, act):
                    RENDER["messages"].append(
                        "⏭ ACT-%02d 与上一幕不是同一场景 → 不做首帧锚定（首镜用空镜/主角单人起手）" % no)
                    return
                if _lead_changed(prev, act):
                    RENDER["messages"].append(
                        "⏭ ACT-%02d 主主体换人（%s → %s）→ 不做首帧锚定（首镜用主角单人起手）"
                        % (no, _lead_name(prev), _lead_name(act)))
                    _drop_stale_first(no)
                    return
                pv = _act_video("ACT-%02d" % (no - 1))
                if not pv or not os.path.isfile(pv):
                    RENDER["messages"].append(
                        "⚠️ ACT-%02d 上一幕无成片 → 本幕不做首帧锚定（衔接靠提示词）" % no)
                    return
                # 上一幕成片若还是旧包留下的，抽它的末帧就是往本幕灌脏图 —— 宁可留空
                _pf, _ = _act_fresh(no - 1, prev, pv)
                if not _pf:
                    RENDER["messages"].append(
                        "⚠️ ACT-%02d 上一幕成片与当前分镜不符 → 首帧不刷新（先重渲上一幕）" % (no - 1))
                    return
                cur_p = _first_p(no)
                if cur_p and os.path.getmtime(cur_p) >= os.path.getmtime(pv) - 1:
                    return      # 首帧图不比上一幕成片旧，无需重做
                dur = round(tc(prev.get("end")) - tc(prev.get("start")), 2) or 5.0
                ok, _p, how = _make_first(no - 1, pv, dur)
                RENDER["messages"].append(
                    ("🖼 ACT-%02d 首帧锚定图已补（%s）" if ok else "⚠️ ACT-%02d 首帧锚定图补失败：%s")
                    % (no, how))
            except Exception as te:
                RENDER["messages"].append("⚠️ 首帧兜底异常：%s" % te)

        for i, act in enumerate(sel_acts, 1):
            if RENDER["stop"]:
                RENDER["messages"].append("⏹ 已请求中断")
                break
            no = int(act.get("no") or 0)
            lb = "ACT-%02d" % no
            try:
                # 断点续传：已有成片且内容是当前分镜的 → 跳过（仍顺带为下一幕补尾帧）
                if not req.force:
                    exist = _act_video(lb)
                    if exist and os.path.isfile(exist):
                        _fresh, _why = _act_fresh(no, act, exist)
                        if _fresh:
                            RENDER["messages"].append(
                                "⏩ %s 已有成片，跳过（断点续传 · %s）" % (lb, _why))
                            RENDER["done"] = i
                            RENDER["plan_done"].append(lb)
                            _auto_first(no, exist)
                            continue
                        RENDER["messages"].append(
                            "♻️ %s 旧成片与当前分镜不符，重渲（不用旧片末帧）" % lb)
                        # 渲染器内部（ui/layout.pyc）也按 render_progress 判「此前已渲染成功，跳过」，
                        # 不清这条记录会出现「日志说重渲、实际一步没跑」。这里只清本幕。
                        _drop_progress_labels([lb])
                RENDER["current"] = lb
                RENDER["current_no"] = no
                RENDER["current_started"] = _t.time()
                _r_set_stage("prep")
                RENDER["messages"].append("🎬 %s 开始渲染（第 %d/%d 幕）" % (lb, i, len(sel_acts)))
                # 图↔词对照：出片前把「本幕传了哪几张图 / 提示词把槽位 N 说成了什么」打进日志，
                # 肉眼一比就知道有没有张冠李戴或传了不引用（见 08 分册 5.14.28）
                try:
                    for _ln in _refmap_lines(act):
                        RENDER["messages"].append(_ln)
                except Exception:
                    pass
                # 每段固定种子：段内共用；未设用全局默认；<=0 每幕随机
                _seg_g = _gint(act.get("group"))
                _sd = _act_seed(act)
                _src = "段固定" if str(_seg_g) in _segment_seeds() else ("全局默认" if _sd > 0 else "随机")
                if _sd <= 0:
                    _sd = secrets.randbelow(281474976710656)
                _CUR_SEED[0] = _sd
                _seeds_used[lb] = _sd
                RENDER["messages"].append("🌱 %s 种子 %d（第 %d 段 · %s）" % (lb, _sd, _seg_g, _src))
                _ensure_first(act)
                # 本幕续接：首帧锚定 / latent 片段续接（开关在 config/continuity.json）
                _CUR_GUIDE[0] = None
                _CUR_CLIP[0] = []
                # 跨场景 / 换主主体的幕即便 _first/ 里还剩上一轮的老图也不能用
                _pv_act = acts_by.get(no - 1) or {}
                _anchor_ok = not (_cross_scene(_pv_act, act) or _lead_changed(_pv_act, act))
                _why_fp = ""
                if no > 1 and _lead_changed(_pv_act, act):
                    _why_fp = "换主主体（%s → %s）" % (_lead_name(_pv_act), _lead_name(act))
                elif no > 1 and _cross_scene(_pv_act, act):
                    _why_fp = "跨场景"
                elif no <= 1:
                    _why_fp = "首幕"
                if not _CONT.get("first_frame") and not _CONT.get("latent"):
                    RENDER["messages"].append("📌 %s 无续接（首帧锚定 / latent 续接都已关闭）" % lb)
                elif _anchor_ok:
                    # 1) latent 片段续接：上一幕末 K 帧整体编码成 keyframe latent 贴在第 0..K-1 帧
                    _clip_ok = False
                    if _CONT.get("latent"):
                        _pv = _act_video("ACT-%02d" % (no - 1))
                        if _pv and os.path.isfile(_pv):
                            _okc, _cd, _cwhy = _make_clip(no - 1, _pv, int(_CONT.get("latent_frames") or 5))
                            if _okc:
                                _names = []
                                for _cf in _clip_frame_paths(_cd):
                                    _cn = _upload_first(_cf, comfy_port)
                                    if _cn:
                                        _names.append(_cn)
                                if len(_names) >= 2:
                                    _CUR_CLIP[0] = _names
                                    _clip_ok = True
                                    RENDER["messages"].append(
                                        "🧬 %s latent 续接：上一幕%s → latent 片段（第 0–%d 帧，%d 张）"
                                        % (lb, _cwhy, len(_names) - 1, len(_names)))
                                else:
                                    RENDER["messages"].append("⚠️ %s latent 续接：片段上传失败 → 退回单帧首帧" % lb)
                            else:
                                RENDER["messages"].append("⚠️ %s latent 续接：%s → 退回单帧首帧" % (lb, _cwhy))
                        else:
                            _why_fp = _why_fp or "上一幕无成片"
                    # 2) 首帧锚定（latent 片段已贴时不再重复挂单帧：片段优先）
                    if not _clip_ok and _CONT.get("first_frame"):
                        _fp = _first_p(no)
                        if _fp:
                            _gn = _upload_first(_fp, comfy_port)
                            if _gn:
                                _CUR_GUIDE[0] = _gn
                                RENDER["messages"].append(
                                    "📌 %s 首帧锚定：%s（上一幕末帧→第 0 帧）" % (lb, os.path.basename(_fp)))
                            else:
                                RENDER["messages"].append("⚠️ %s 首帧图上传失败 → 本幕无首帧锚定" % lb)
                        else:
                            RENDER["messages"].append("📌 %s 无首帧锚定（%s）" % (lb, _why_fp or "上一幕无成片"))
                    elif not _clip_ok and not _CONT.get("first_frame"):
                        RENDER["messages"].append("📌 %s 无首帧锚定（首帧锚定已关闭）" % lb)
                else:
                    RENDER["messages"].append("📌 %s 无续接（%s）" % (lb, _why_fp))
                try:
                    aargs = build_render_args([act], comfy_port=comfy_port,
                                              params=_rp_aspect, tail_img=None)
                except Exception as be:
                    RENDER["messages"].append("⚠️ %s 参数装配失败：%s" % (lb, be))
                    RENDER["plan_done"].append(lb)
                    continue
                if aargs.get("remap"):
                    for _lb, _mp in aargs["remap"].items():
                        RENDER["messages"].append(
                            "🔢 %s 检测到资产号写法，已按槽位重排：%s"
                            % (_lb, "、".join("Picture %d→%d" % (k, v)
                                             for k, v in sorted(_mp.items()))))
                gen = UIL.batch_render_pipeline(*aargs["positional"])
                act_video = None
                try:
                    for y in gen:
                        if RENDER["stop"]:
                            break
                        if isinstance(y, tuple):
                            for x in y:
                                if isinstance(x, str) and x.strip():
                                    msg = x.strip()[:400]
                                    RENDER["messages"].append(msg)
                                    _r_set_stage(_stage_from_msg(msg))
                                    if ("temp_render_act_" in x or x.strip().endswith(".mp4")) \
                                            and os.path.isfile(x.strip()):
                                        act_video = x.strip()
                        elif isinstance(y, str):
                            RENDER["messages"].append(y[:400])
                            _r_set_stage(_stage_from_msg(y))
                except Exception as ge:
                    if RENDER["stop"]:
                        RENDER["messages"].append("⏹ %s 已中断" % lb)
                    else:
                        RENDER["messages"].append("⚠️ %s 渲染异常：%s" % (lb, ge))
                finally:
                    try:
                        gen.close()
                    except Exception:
                        pass
                if _rhp is not None and _rhp.fatal:
                    RENDER["messages"].append("❌ RunningHub 任务失败：%s" % _rhp.fatal)
                    RENDER["error"] = _rhp.fatal
                    break
                if RENDER["stop"]:
                    RENDER["messages"].append("⏹ 已中断于 %s" % lb)
                    break
                if not act_video:
                    RENDER["messages"].append("⚠️ %s 没有产出成片" % lb)
                    RENDER["plan_done"].append(lb)
                    continue
                # 逐幕归档
                _r_set_stage("finish")
                dst = act_video        # 归档失败时兜底：_auto_first 仍可用原始成片
                try:
                    os.makedirs(_out_dir(), exist_ok=True)
                    dst = os.path.join(_out_dir(), "%s_%s_%s.mp4" % (_base, lb, _ts))
                    shutil.copy2(act_video, dst)
                    # 先剪掉片尾被锚定图拽回去的回落段：它必须在 faststart / 封面 /
                    # 首帧抽帧之前完成，否则封面和下一幕锚定图取到的都是那段废镜头
                    try:
                        _tk_ok, _tk = _trim_backfall(dst, _first_p(no))
                        if _tk_ok:
                            RENDER["messages"].append(
                                "✂️ %s 已剪掉片尾 %.2fs 回落段（%.2fs → %.2fs，末帧=下一幕首帧）"
                                % (lb, _tk.get("back", 0), _tk.get("old", 0), _tk.get("new", 0)))
                        elif _tk.get("why") not in ("no_backfall", "no_file", "disabled"):
                            RENDER["messages"].append(
                                "ℹ️ %s 未剪回落段（%s）" % (lb, _tk.get("why")))
                    except Exception as te:
                        RENDER["messages"].append("⚠️ %s 回落裁剪异常：%s" % (lb, te))
                    # 再把 moov 挪到文件头，然后截封面：否则浏览器要跳到文件尾读索引，
                    # 偶发卡在 0.05 秒的一张静止画面（见 _faststart 注释）
                    _fs_ok = _faststart(dst)
                    _make_poster(dst)
                    SESSION_VIDEOS[(_ep_key(), lb)] = dst
                    RENDER["video"] = dst
                    _sig_put(lb, act)          # 记内容指纹，下次判「跳过」靠它
                    RENDER["messages"].append("📦 %s 已归档%s" % (lb, "" if _fs_ok else "（faststart 未生效，播放可能需刷新）"))
                except Exception as ae:
                    RENDER["messages"].append("⚠️ %s 归档失败：%s" % (lb, ae))
                # 自动首帧：抽本幕末帧存成下一幕的首帧锚定图，下一步立即可用
                # 用归档后（已裁剪）的文件，保证锚定图与成片末帧是同一帧
                _auto_first(no, dst)
                # 片子已经落在本机了，云端那份就是垃圾：按开关清掉，别把数据盘写满
                _autodl_clean_output()
                RENDER["done"] = i
                RENDER["plan_done"].append(lb)
                RENDER["messages"].append("✅ %s 完成（%d/%d）" % (lb, i, len(sel_acts)))
            finally:
                # 无论成功/失败/跳过/中断，都要把「正在渲」清掉，不然前端光带会一直挂着
                RENDER["current"] = None
                RENDER["current_no"] = None
                RENDER["current_started"] = None
                # 首帧锚定只对本幕有效：必须清掉，否则画布/单幕渲染会沿用上一幕的锚定图
                _CUR_GUIDE[0] = None
                _CUR_CLIP[0] = []
        RENDER["messages"].append("✅ 渲染流程结束")
        # 批量队列：渲完自动拼接合集
        if QUEUE.get("auto_export") and QUEUE.get("labels") and not RENDER.get("error"):
            try:
                pairs = []
                for lb in QUEUE["labels"]:
                    vv = _act_video(lb)
                    if vv and os.path.isfile(vv):
                        pairs.append((lb, vv))
                if pairs:
                    threading.Thread(target=_export_worker,
                                     args=(ExportReq(acts=list(QUEUE["labels"])), pairs),
                                     daemon=True).start()
                    RENDER["messages"].append("📦 队列完成，已自动开始导出合集（%d 幕）" % len(pairs))
            except Exception as qe:
                RENDER["messages"].append("⚠️ 自动导出失败：%s" % qe)
    except Exception as e:
        RENDER["error"] = "%s: %s" % (type(e).__name__, e)
        RENDER["messages"].append("❌ " + RENDER["error"])
    finally:
        _seed_hook_remove(my_gen)
        _CUR_SEED[0] = 0
        # 中断后可能有「僵尸线程」晚于新任务才退出：只允许自己那一代收尾
        if RENDER.get("gen") == my_gen:
            # 种子留痕：随机出来的种子也记进分镜，下次想复现同一条有据可查。
            # 放在这一代判断里 —— 否则僵尸线程会往新任务的日志里塞自己那轮的消息。
            try:
                _n_seed = _save_render_seeds(_seeds_used, only_path=_st_path)
                if _n_seed:
                    RENDER["messages"].append(
                        "🌱 已记录本轮 %d 幕的实际种子（logs/render_seeds.jsonl）" % _n_seed)
            except Exception:
                pass
            RENDER["running"] = False
            RENDER["worker_alive"] = False
            RENDER["finished"] = _t.time()
            RENDER["current"] = None
            RENDER["current_no"] = None
            RENDER["current_started"] = None


# ══════════════════════════════════════════════════════════════════════════
# tela 出片通道（独立于 ComfyUI 的第二条路线）
#   与本地 ComfyUI 路线的分工：
#     · ComfyUI = 主链，双采 14+4 步、EasyCache、一采/二采分 LoRA 强度、首帧锚定。
#     · tela    = 旁路，单采 6 步 Pika 蒸馏，参数走 CLI，工艺简单、速度快 4-5 倍。
#   两条路共用 RENDER 状态与归档目录，前端不区分；只是 worker 不同。
#   绝不互相调用：tela worker 不碰 _apply_combat_lora / _apply_wf_template，
#   ComfyUI worker 不碰 tela_bridge。
# ══════════════════════════════════════════════════════════════════════════
def _sr_mode_label(cfg):
    try:
        return video_sr.mode_name(video_sr.norm_mode(cfg.get("sr_mode")))
    except Exception:
        return str(cfg.get("sr_mode") or "")


def _tela_ui_stages(cfg, w, h, ratio=16 / 9.0, ratio_label="16:9"):
    """tela 出片的人话阶段表（画布节点 + 剧集结构整片跑马灯共用）。

    每项带 k（机器键）/ t（短名）/ d（一句人话：在干嘛 + 用什么参数 + 大概多久）。
    """
    steps = int(cfg.get("steps") or 6)
    mp = float(cfg.get("mp") or 0.5)
    mp_txt = ("%.2f" % mp).rstrip("0").rstrip(".") + "MP"
    plan = [
        {"k": "prep", "t": "准备",
         "d": "准备素材：读参考图、处理续接帧、编译提示词（约 30 秒）"},
        {"k": "sample1", "t": "一采",
         "d": "一采出片：tela 单采 · %d 步 · %s · %dx%d（约 2–3 分钟）" % (steps, mp_txt, w, h)},
    ]
    if bool(cfg.get("refine")):
        r_mpv = float(cfg.get("refine_mp") or 0)
        if r_mpv > 0 and r_mpv != mp:
            rw, rh = tela_bridge._mp_size(r_mpv, ratio=ratio)
            r_mp_txt = ("%.2f" % r_mpv).rstrip("0").rstrip(".") + "MP"
        else:
            rw, rh = w, h
            r_mp_txt = mp_txt
        r_st = int(cfg.get("refine_steps") or 0) or steps
        plan.append({"k": "refine", "t": "二采",
                     "d": "二采细化：%d 步 · %s · %dx%d · 去噪 %.2f（约 2–3 分钟）"
                          % (r_st, r_mp_txt, rw, rh, float(cfg.get("refine_denoise") or 0.2))})
    if bool(cfg.get("sr")):
        plan.append({"k": "sr", "t": "超分", "d": "自动超分：%s（约 1–2 分钟）" % _sr_mode_label(cfg)})
    plan.append({"k": "finish", "t": "归档", "d": "收尾归档：裁尾、封装、保存成片（约 10 秒）"})
    return plan


def _tela_ui_params(cfg, w, h, ratio_label="16:9", lora_note=""):
    """tela 出片的参数摘要一行（跑马灯里显示「设置的参数是怎么样的」）。"""
    steps = int(cfg.get("steps") or 6)
    mp = float(cfg.get("mp") or 0.5)
    mp_txt = ("%.2f" % mp).rstrip("0").rstrip(".") + "MP"
    parts = ["一采 %d步 %s %dx%d" % (steps, mp_txt, w, h),
             "%s 比例%s" % (cfg.get("sampler") or "lcm", ratio_label)]
    if bool(cfg.get("refine")):
        r_mpv = float(cfg.get("refine_mp") or 0)
        r_mp_txt = (("%.2f" % r_mpv).rstrip("0").rstrip(".") + "MP") if r_mpv > 0 else mp_txt
        r_st = int(cfg.get("refine_steps") or 0) or steps
        parts.append("二采 %d步 %s 去噪%.2f" % (r_st, r_mp_txt, float(cfg.get("refine_denoise") or 0.2)))
    if bool(cfg.get("sr")):
        parts.append("超分 " + _sr_mode_label(cfg))
    if lora_note:
        parts.append("LoRA " + str(lora_note))
    return " · ".join(parts)


def _comfy_ui_params(rd=None, ratio_label="16:9", overlay=None):
    """ComfyUI 双采 / 云端通道的参数摘要一行。"""
    d = dict(rd or _render_defaults())
    for k, v in (overlay or {}).items():
        if v not in (None, ""):
            d[k] = v
    try:
        s1 = int(d.get("steps1") or 8)
        s2 = int(d.get("steps2") or 6)
        m1 = float(d.get("res1_mp") or 0.4)
        m2 = float(d.get("res2_mp") or 0.6)
    except Exception:
        s1, s2, m1, m2 = 8, 6, 0.4, 0.6
    clip = (str(d.get("clip") or "").replace("qwen3vl_32b_minimax_h3_", "")
            .replace(".safetensors", ""))
    return "一采 %d步 %.2fMP → 二采 %d步 %.2fMP · 比例%s%s" % (
        s1, m1, s2, m2, ratio_label, (" · " + clip) if clip else "")


def _comfy_ui_stages(steps1, res1, steps2, res2, ratio_label="16:9"):
    return [
        {"k": "prep", "t": "准备",
         "d": "准备素材：上传参考图、处理续接首帧、拼装工作流（约 1 分钟）"},
        {"k": "sample1", "t": "一采",
         "d": "ComfyUI 一采：%d 步 · %.2fMP · 比例 %s（约 4–5 分钟）" % (steps1, res1, ratio_label)},
        {"k": "sample2", "t": "二采",
         "d": "ComfyUI 二采重绘：%d 步 · %.2fMP · 比例 %s（约 2–3 分钟）" % (steps2, res2, ratio_label)},
        {"k": "finish", "t": "归档", "d": "收尾归档：裁尾、封装、保存成片（约 10 秒）"},
    ]


def _stage_from_msg(s):
    """ComfyUI 管线吐出来的日志 → 阶段键（猜不出来返回 ''）。"""
    t = str(s or "")
    if any(k in t for k in ("二采", "fl2va", "重绘", "denoise2")):
        return "sample2"
    if any(k in t for k in ("一采", "ref2va", "正在渲染")):
        return "sample1"
    if any(k in t for k in ("渲染成功", "已归档", "保存成片", "全部完成")):
        return "finish"
    return ""


def _tela_lora_short(t_loras):
    """LoRA 链一行短摘要（给 params 用，别太长）。"""
    try:
        return " + ".join("%s×%.2g" % (str(l.get("file") or "").split(".")[0][:14], float(l.get("w", 1)))
                          for l in (t_loras or []) if l and l.get("enabled", True))
    except Exception:
        return ""


def _tela_work_dir():
    """tela 的工作目录必须在**纯 ASCII 路径**下。

    tela 是 C++ 单二进制，Windows 上 fopen/fopen 走的是 ANSI 路径，父目录只要有
    中文就报 `Illegal byte sequence` / `No such file`。所以不能放在成片目录
    （`<成片输出>\\<中文剧集名>`）里，统一落到 tela 安装根的 work/。
    剧集用 ep_key 的短哈希做子目录，避免同名串台。
    """
    import hashlib
    _cfg = tela_bridge._load_cfg()
    root = (_cfg.get("work") or os.path.join(_cfg.get("home") or os.path.join(HERE, "tela"), "work"))
    root = root.replace("/", os.sep)
    tag = hashlib.md5((_ep_key() or "default").encode("utf-8")).hexdigest()[:8]
    d = os.path.join(root, tag)
    os.makedirs(d, exist_ok=True)
    return d


def _progress_mark(lb, by="tela"):
    """把一幕登记进渲染器进度文件，让前端「已渲」标记与断点续传认得它。

    主链的进度是 ui.layout.pyc 自己写的，tela 通道不经过它，不补这一步会出现：
    片子在成片目录里、前端列表却显示未渲染，下次勾选全段又会重渲一遍。
    只写 done 节点，不碰 pyc 的其它字段。
    """
    try:
        p = _progress_path()
        pg = {}
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    pg = json.load(f) or {}
            except Exception:
                pg = {}
        if not isinstance(pg.get("done"), dict):
            # 主链的进度文件是**顶层 ACT 字典**（ACT-01 → {video…}），没有 done 节点。
            # 早先这里误建了 done 节点，_read_progress 优先读 done，结果把已有的
            # ACT-01..05 记录全挡掉，前端只剩新渲的那一幕。
            pg.pop("done", None)
            pg[lb] = {"video": None, "last_frame_server": None, "video_server": None,
                      "comfy_port": "", "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                      "by": by}
            node = None
        else:
            node = pg["done"]
        if node is not None:
            node[lb] = {"ts": time.time(), "by": by}
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(pg, f, ensure_ascii=False, indent=1)
        return True
    except Exception:
        return False


def _tela_skip_if_done(no, act, lb, force, ratio=None):
    """tela 通道的断点续传判定：已有成片且内容仍是当前分镜 → 跳过。

    判据与主链完全一致（_act_fresh：指纹优先、mtime 兜底），这样两条路混着跑
    也不会互相覆盖：ComfyUI 渲过的段，tela 默认也认「已渲」。
    ratio：整片视频规格对应的宽高比（None = 16:9），超分尺寸核对按同一画幅算。
    """
    if force:
        return False, ""
    try:
        exist = _act_video(lb)
        if not exist or not os.path.isfile(exist):
            return False, ""
        fresh, why = _act_fresh(no, act, exist)
        if fresh:
            # 视频规格变了：旧成片画幅与当前选定规格不符 → 不跳过，按新规格重渲
            # （否则剧集结构里改了 9:16 还是留着旧的 16:9 成片，等于规格没生效）
            try:
                _c0 = tela_bridge._load_cfg()
                _ew0, _eh0 = tela_bridge._mp_size(_c0.get("mp", 0.5),
                                                  ratio=(ratio or (16 / 9.0)))
                _ow0, _oh0 = _probe_wh(exist)
                if _ow0 and _oh0:
                    _r_old = float(_ow0) / float(_oh0)
                    _r_new = float(_ew0) / float(_eh0)
                    if abs(_r_old - _r_new) / max(_r_new, 0.01) > 0.08:
                        RENDER["messages"].append(
                            "🔁 %s 已有成片画幅 %dx%d 与当前规格不符（应为约 %dx%d）→ 按新规格重渲"
                            % (lb, _ow0, _oh0, _ew0, _eh0))
                        return False, ""
            except Exception:
                pass
            # 开了超分：已渲成片必须先「够大」才算完成，否则（之前没开超分渲的旧片）
            # 不跳过，重出带超分的版本。关超分时行为不变。
            try:
                _c = tela_bridge._load_cfg()
                if bool(_c.get("sr")):
                    _sc = video_sr.mode_scale(_c.get("sr_mode"))
                    _ew, _eh = tela_bridge._mp_size(_c.get("mp", 0.5),
                                                    ratio=(ratio or (16 / 9.0)))
                    _ow, _oh = _probe_wh(exist)
                    if _ow and _oh and (_ow < _ew * _sc - 8 or _oh < _eh * _sc - 8):
                        return False, ""
            except Exception:
                pass
            return True, why or "内容未变"
        return False, ""
    except Exception:
        return False, ""


def _tela_loras_from_chain(chain, base_cfg):
    """把 ComfyUI 的文武戏链映射成 tela 能吃的单采 LoRA 列表。

    差异必须显式处理，不能直接照搬：
      · tela 是单采，没有 w2，只能给一个强度 —— 取一采 w；
      · 武戏件（Combat / KinetiX / Motion_Repair）按 combat_scale 折算并封顶
        combat_cap：默认 0.8/1.3 是 6 步蒸馏的保守档；面板拉到 1.0/2.0 就是
        ComfyUI 面板数值原样照搬（用户要「像 ComfyUI 一样自己调」就走这一档）；
      · 加速件（Pika/LCM/Turbo…）封顶 accel_cap，且**tela 面板的 loras[0].w
        优先覆盖链里的同名件** —— 否则设置页的 Pika 强度写了不生效；
      · ComfyUI 的 lora 名可能是子路径，tela 只按裸文件名在模型根下找；
      · 找不到文件的直接丢，别让整幕因为一条缺失而失败。
    """
    def _num(v, default):
        try:
            x = float(v)
            return x if x > 0 else default
        except Exception:
            return default

    scale = _num(base_cfg.get("combat_scale"), 0.8)
    cap = _num(base_cfg.get("combat_cap"), 1.3)
    accel_cap = _num(base_cfg.get("accel_cap"), 1.6)
    # tela 设置页写的加速件强度是「覆盖值」，不是兜底值。原来只写进 cfg["loras"]
    # 却被按幕切链整体覆盖，面板改了等于没改。这里按裸文件名优先取。
    accel_override = {}
    for it in (base_cfg.get("loras") or []):
        if not isinstance(it, dict) or not it.get("enabled", True):
            continue
        if not _is_accel_lora(it):
            continue
        f0 = os.path.basename(str(it.get("file") or "").strip()).lower()
        if f0:
            accel_override[f0] = _num(it.get("w"), 0)

    out = []
    seen = set()
    roots = []
    for k in ("models", "comfy_models"):
        d = str(base_cfg.get(k) or "").replace("/", os.sep)
        if d:
            roots.append(os.path.join(d, "loras"))
    for it in (chain or []):
        if not isinstance(it, dict) or not it.get("enabled", True):
            continue
        f = os.path.basename(str(it.get("file") or "").strip())
        if not f or f.lower() in seen:
            continue
        # tela 只按裸文件名在模型根下找；ComfyUI 那边的子目录名在这里无效，
        # 所以先确认文件真在某个根的 loras/ 下，缺了就丢（别让整幕失败）。
        if roots and not any(os.path.isfile(os.path.join(r, f)) for r in roots):
            continue
        try:
            w = float(it.get("w") or 0)
        except Exception:
            w = 0.0
        if w <= 0:
            continue
        if _is_accel_lora({"file": f}):
            w = accel_override.get(f.lower(), w)
            w = round(min(w, accel_cap), 2)
        else:
            w = round(min(w * scale, cap), 2)
        if w <= 0:
            continue
        seen.add(f.lower())
        out.append({"file": f, "w": w, "w2": w, "enabled": True})
    if not out:
        return [dict(x) for x in (base_cfg.get("loras") or []) if x.get("enabled", True)]
    return out


def _tela_lora_line(loras, w4=False):
    """日志用：把链写成人能读的一行，顺带标出折叠方式。"""
    seg = []
    for l in (loras or []):
        f = str(l.get("file") or "")
        short = f.replace(".safetensors", "")
        for suf in ("_h3_flex_ref2va_v1_bf16", "_V2", "_v2", "_act_weapon_speed_h3_v1"):
            short = short.replace(suf, "")
        if "pika" in f.lower():
            short = "Pika"
        elif "combat" in f.lower():
            short = "Combat"
        elif "motion_repair" in f.lower():
            short = "Motion"
        elif "kinetix" in f.lower():
            short = "KinetiX"
        seg.append("%s %.2f" % (short, float(l.get("w") or 0)))
    return " ＋ ".join(seg)


def _tela_first_ascii_dir():
    """tela 的首帧锚定图目录：<tela work>/_first（纯 ASCII，tela 读不了中文路径）。"""
    d = os.path.join(_tela_work_dir(), "_first")
    os.makedirs(d, exist_ok=True)
    return d


def _tela_first_anchor(prev_act, act):
    """tela 通道本幕的首帧锚定图（ASCII 路径）——None = 不锚。

    与 ComfyUI 通道共用同一张锚定图（<剧集>/_first/ACT-xx.png = 上一幕末帧，由 _make_first
    抽帧+清晰化），只是 tela 读不了中文路径，复制一份到 <tela work>/_first/ 再走 --first-frame。
    判定完全照搬 ComfyUI：首幕 / 跨场景 / 换主主体 一律不锚；上一幕成片与当前分镜不符不锚。
    返回 (path or None, 说明)。
    """
    no = int((act or {}).get("no") or 0)
    dst = os.path.join(_tela_first_ascii_dir(), "ACT-%02d.png" % no)
    try:
        if os.path.isfile(dst):
            os.remove(dst)          # 旧的 ASCII 副本一律清掉：不锚时不能留着误导
    except Exception:
        pass
    try:
        if no <= 1:
            return None, "首幕"
        if not prev_act:
            return None, "无上一幕分镜"
        if _cross_scene(prev_act, act):
            return None, "跨场景"
        if _lead_changed(prev_act, act):
            _drop_stale_first(no)
            return None, "换主主体（%s → %s）" % (_lead_name(prev_act), _lead_name(act))
        pv = _act_video("ACT-%02d" % (no - 1))
        if not pv or not os.path.isfile(pv):
            return None, "上一幕无成片"
        try:
            _pf, _ = _act_fresh(no - 1, prev_act, pv)
            if not _pf:
                return None, "上一幕成片与当前分镜不符（先重渲上一幕）"
        except Exception:
            pass
        cur_p = _first_p(no)
        if not (cur_p and os.path.getmtime(cur_p) >= os.path.getmtime(pv) - 1):
            dur = round(tc(prev_act.get("end")) - tc(prev_act.get("start")), 2) or 5.0
            ok, _p, how = _make_first(no - 1, pv, dur)
            if not ok:
                return None, "首帧图生成失败：%s" % how
            cur_p = _first_p(no)
        if not cur_p:
            return None, "无首帧图"
        shutil.copyfile(cur_p, dst)
        return dst, "ACT-%02d 末帧 → 第 0 帧" % (no - 1)
    except Exception as e:
        return None, "首帧锚定异常：%s" % e


def _tela_clip_anchor(prev_act, act, k=5):
    """tela 通道 latent 片段续接：上一幕末 k 帧（ASCII 路径，按时间序）→ (paths, 原因)。

    tela CLI 的 --first-frame 只收单张图，但它有隐藏的多帧钉帧入口 --pins：
    给每张 --ref 一个帧号（none=不钉），被钉的参考图按帧号编码成逐帧 keyframe latent。
    于是把上一幕末 k 帧（k=5/22，H3 合法片段 17k+5）追加在真实参考图后面、
    pins 填 none…,0,1,…,k-1 → 等价于 ComfyUI 的多帧 AddGuide 片段（钉住第 0..k-1 帧）。
    判定照搬 _tela_first_anchor：首幕 / 跨场景 / 换主主体 / 上一幕无成片或指纹不符 → 不接。
    返回 (paths or [], 说明)；旧片段帧先清空，避免不接时残留误导。
    """
    no = int((act or {}).get("no") or 0)
    dst_dir = os.path.join(_tela_first_ascii_dir(), "ACT-%02d_clip" % no)
    try:
        if os.path.isdir(dst_dir):
            for f in os.listdir(dst_dir):
                if f.lower().endswith(".png"):
                    os.remove(os.path.join(dst_dir, f))
    except Exception:
        pass
    try:
        if no <= 1:
            return [], "首幕"
        if not prev_act:
            return [], "无上一幕分镜"
        if _cross_scene(prev_act, act):
            return [], "跨场景"
        if _lead_changed(prev_act, act):
            _drop_stale_first(no)
            return [], "换主主体（%s → %s）" % (_lead_name(prev_act), _lead_name(act))
        pv = _act_video("ACT-%02d" % (no - 1))
        if not pv or not os.path.isfile(pv):
            return [], "上一幕无成片"
        try:
            _pf, _ = _act_fresh(no - 1, prev_act, pv)
            if not _pf:
                return [], "上一幕成片与当前分镜不符（先重渲上一幕）"
        except Exception:
            pass
        try:
            k = int(k or 5)
        except Exception:
            k = 5
        if k not in continuity.CLIP_FRAMES:
            k = 5
        ok, cdir, why = _make_clip(no - 1, pv, k)
        if not ok:
            return [], "片段抽帧失败：%s" % why
        srcs = _clip_frame_paths(cdir)
        if len(srcs) < 2:
            return [], "片段帧不足（%d 帧）" % len(srcs)
        try:
            os.makedirs(dst_dir, exist_ok=True)
            out = []
            for j, src in enumerate(srcs[:k]):
                dst = os.path.join(dst_dir, "f%02d.png" % j)
                shutil.copyfile(src, dst)
                out.append(dst)
            return out, "ACT-%02d 末 %d 帧 → 第 0–%d 帧" % (no - 1, len(out), len(out) - 1)
        except Exception as e:
            return [], "片段帧复制失败：%s" % e
    except Exception as e:
        return [], "片段续接异常：%s" % e


def _tela_auto_first(no, src, acts_by, log=None):
    """tela 通道渲完一幕：抽末帧 → 清晰化 → 存成下一幕的锚定图（_first/ACT-(no+1).png）。

    等价于 ComfyUI worker 里的 _auto_first：断点续传跳过的幕也要调，否则下一幕没图可锚。
    """
    try:
        nxt = acts_by.get(no + 1)
        if not nxt or not src or not os.path.isfile(src):
            return
        cur = acts_by.get(no) or {}
        if _cross_scene(cur, nxt):
            if log:
                log("⏭ ACT-%02d 与上一幕不是同一场景 → 不生成首帧锚定图" % (no + 1))
            return
        if _lead_changed(cur, nxt):
            if log:
                log("⏭ ACT-%02d 主主体换人（%s → %s）→ 不生成首帧锚定图"
                    % (no + 1, _lead_name(cur), _lead_name(nxt)))
            _drop_stale_first(no + 1)
            return
        dur = round(tc(cur.get("end")) - tc(cur.get("start")), 2) or 5.0
        ok, p, how = _make_first(no, src, dur)
        if log:
            if ok:
                log("📌 ACT-%02d 末帧已存 → ACT-%02d 首帧锚定图（%s）" % (no, no + 1, how))
            else:
                log("⚠️ 首帧图生成跳过：%s" % how)
    except Exception as te:
        if log:
            log("⚠️ 首帧图生成异常：%s" % te)


def _tela_seed_of(act, cfg_seed=0):
    """本幕种子：分镜 meta.segment_seeds → 全局默认 → 0（随机由 tela 处理）。"""
    data = STATE.get("data") or {}
    no = int(act.get("no") or 0)
    try:
        ss = (data.get("meta") or {}).get("segment_seeds") or {}
        if str(no) in ss or no in ss:
            return int(ss.get(str(no), ss.get(no)) or 0)
    except Exception:
        pass
    try:
        return int((_render_defaults() or {}).get("seed") or cfg_seed or 0)
    except Exception:
        return int(cfg_seed or 0)


def _render_worker_tela(req):
    """tela 通道的渲染 worker。结构对齐 ComfyUI worker：同一份 RENDER 状态。"""
    cfg = tela_bridge._load_cfg()
    RENDER["running"] = True
    RENDER["worker_alive"] = True
    RENDER["stop"] = False
    RENDER["messages"] = []
    RENDER["video"] = None
    RENDER["error"] = None
    RENDER["done"] = 0
    RENDER["current"] = None
    RENDER["current_no"] = None
    RENDER["current_started"] = None
    RENDER["plan"] = []
    RENDER["plan_done"] = []
    RENDER["lora_last"] = "tela · 按幕切链"
    RENDER["lora_note"] = "tela 通道：按幕复用文武戏链；强度取一采 w，加速件不强降；二采可选（开关在设置页）"
    import time as _t
    RENDER["started"] = _t.time()
    _ts = time.strftime("%Y%m%d_%H%M%S")
    _base = os.path.splitext(STATE.get("name") or "render")[0]
    try:
        data = STATE["data"]
        if not data:
            raise RuntimeError("没有已加载的分镜数据")
        acts = data.get("acts") or []
        if req.acts:
            want = {str(a) for a in req.acts}
            sel_acts = [a for a in acts if ("ACT-%02d" % a.get("no")) in want or str(a.get("no")) in want]
        elif req.segment:
            sel_acts = [a for a in acts if (a.get("group") or 0) == req.segment]
        else:
            sel_acts = acts
        if not sel_acts:
            raise RuntimeError("没有匹配的幕（segment=%s acts=%s）" % (req.segment, req.acts))

        # 覆盖参数（前端可传 mp / vram_budget / ram_budget / loras）
        for k in ("mp", "vram_budget", "ram_budget", "checkpoint", "steps", "crf",
                  "combat_scale", "combat_cap", "accel_cap", "refine", "refine_denoise",
                  "refine_mp", "refine_steps"):
            if isinstance(req.params, dict) and k in req.params and req.params[k] not in (None, ""):
                cfg[k] = req.params[k]
        if isinstance(req.params, dict) and isinstance(req.params.get("loras"), list):
            cfg["loras"] = req.params["loras"]

        exe = tela_bridge.tela_exe(cfg)
        if not exe:
            raise RuntimeError("找不到 tela.exe（config/tela.json 的 home 指向 %s）"
                               % cfg.get("home"))
        _asp_lbl, _asp_ratio = _aspect_of_params(req.params)
        _w, _h = tela_bridge._mp_size(cfg.get("mp", 0.5), ratio=_asp_ratio)
        RENDER["total"] = len(sel_acts)
        RENDER["plan"] = ["ACT-%02d" % int(a.get("no") or 0) for a in sel_acts]
        _refine_on = bool(cfg.get("refine"))
        _refine_dn = float(cfg.get("refine_denoise") or 0.2)
        _refine_desc = "关"
        if _refine_on:
            _refine_desc = "开 denoise %.2f" % _refine_dn
            _rmp = float(cfg.get("refine_mp") or 0)
            _rst = int(cfg.get("refine_steps") or 0)
            if _rmp > 0:
                _rw, _rh = tela_bridge._mp_size(_rmp, ratio=_asp_ratio)
                _refine_desc += " → %dx%d" % (_rw, _rh)
            if _rst > 0:
                _refine_desc += " → %d 步" % _rst
        _sr_on = bool(cfg.get("sr"))
        _sr_mode = video_sr.norm_mode(cfg.get("sr_mode"))
        # 路线 / 参数 / 阶段：给「剧集结构」页流光跑马灯用
        RENDER["route"] = "tela 单采"
        RENDER["params"] = _tela_ui_params(cfg, _w, _h, _asp_lbl,
                                           lora_note=_tela_lora_short(cfg.get("loras") or []))
        RENDER["stages"] = _tela_ui_stages(cfg, _w, _h, ratio=_asp_ratio, ratio_label=_asp_lbl)
        RENDER["stage_idx"] = 0
        RENDER["stage_t0"] = _t.time()
        _stages = RENDER["stages"]
        _st_ix = {p["k"]: i for i, p in enumerate(_stages)}

        def _set_stage(k):
            RENDER["stage_idx"] = _st_ix.get(k, 0)
            RENDER["stage_t0"] = _t.time()
        _CONT = continuity.load()
        RENDER["messages"].append(
            "⚡ tela 通道：%d 幕 · %dx%d（规格 %s）· %d 步 %s · LoRA 按幕切链（武戏×%s≤%s／加速≤%s）· vram %s / ram %s · 二采 %s · 超分 %s · 首帧锚定 %s · latent 续接 %s"
            % (len(sel_acts), _w, _h, _asp_lbl, int(cfg.get("steps") or 6),
               cfg.get("sampler") or "lcm", cfg.get("combat_scale", 0.8),
               cfg.get("combat_cap", 1.3), cfg.get("accel_cap", 1.6),
               cfg.get("vram_budget"), cfg.get("ram_budget"),
               _refine_desc,
               ("开 " + video_sr.mode_name(_sr_mode)) if _sr_on else "关",
               "开" if _CONT.get("first_frame") else "关",
               ("开（%d 帧·--pins 逐帧钉住）" % int(_CONT.get("latent_frames") or 5)) if _CONT.get("latent") else "关"))
        if _sr_on:
            _srok, _srwhy = video_sr.available(cfg)
            if not _srok:
                RENDER["messages"].append("  ⚠️ 超分环境未就绪（%s）→ 本批超分会失败并退回未超分原片" % _srwhy)

        # 参考图按幕 ASCII 化到 .tela/refs/ACT-xx/
        work = _tela_work_dir()
        amap = _asset_map()
        _seeds = {}
        acts_by = {int(a.get("no") or 0): a for a in acts}

        def _anchor_log(m):
            RENDER["messages"].append("  " + str(m))

        for i, act in enumerate(sel_acts, 1):
            if RENDER.get("stop"):
                RENDER["messages"].append("⏹ 用户中断，tela 通道停止")
                break
            no = int(act.get("no") or 0)
            lb = "ACT-%02d" % no
            RENDER["current"] = lb
            RENDER["current_no"] = no
            RENDER["current_started"] = _t.time()
            _set_stage("prep")
            RENDER["params"] = _tela_ui_params(cfg, _w, _h, _asp_lbl,
                                               lora_note=_tela_lora_short(cfg.get("loras") or []))

            # 断点续传：已有成片且内容仍是当前分镜 → 跳过（force 时全部重渲）
            _skip, _why = _tela_skip_if_done(no, act, lb, bool(req.force), ratio=_asp_ratio)
            if _skip:
                RENDER["messages"].append("⏩ %s 已有成片，跳过（断点续传 · %s）" % (lb, _why))
                # 跳过的幕也要给下一幕备好首帧锚定图（照搬 ComfyUI 的 _auto_first）
                try:
                    _tela_auto_first(no, _act_video(lb), acts_by, log=_anchor_log)
                except Exception:
                    pass
                RENDER["done"] = i
                RENDER["plan_done"].append(lb)
                RENDER["current"] = None
                RENDER["current_no"] = None
                RENDER["current_started"] = None
                continue

            keys = []
            for r in (act.get("refs") or []):
                k = str(r).split("：")[0].split(":")[0].strip()
                if k and k not in keys:
                    keys.append(k)
            paths = [amap.get(k) for k in keys if amap.get(k)]
            if not paths:
                RENDER["messages"].append("⚠️ %s 没有可用参考图，跳过" % lb)
                RENDER["done"] = i
                RENDER["plan_done"].append(lb)
                continue
            refs = tela_bridge.prepare_refs(paths, cfg, os.path.join(work, "refs", lb))

            # prompt 落盘：必须先把【图片N】/@图片N 归一成 <Picture N>，再按槽位重排。
            # tela 只认 <Picture N>，不认中文别名 —— 漏这一步，模型完全收不到
            # 参考图绑定，画面会只剩场景、人物全部消失（实测 ACT-05 空殿就是这个）。
            _p, _add = prompt_with_dialogue(act, act.get("prompt") or "")
            _p = _norm_pic_alias(_p)
            _p, _rmap = _remap_picture_numbers(act, _p)
            if _rmap:
                RENDER["messages"].append("  %s 🔢 图片号按槽位重排：%s" % (lb, _rmap))
            pf = os.path.join(work, "prompt_%s.txt" % lb)
            with open(pf, "w", encoding="utf-8", newline="\n") as f:
                f.write(_p)

            out_raw = os.path.join(work, "%s_%s.mp4" % (lb, _ts))
            sec = _act_dur(act)
            seed = _tela_seed_of(act)
            _seeds[str(no)] = seed

            # 按幕切 LoRA 链：复用 ComfyUI 那套文武戏判定（标题/战斗态卡/动词打分），
            # 映射成 tela 的单采链。之前 tela 只挂 Pika，武戏等于裸奔。
            try:
                _lcfg = _lora_cfg()
                _chain = _select_lora_chain(_lcfg, RENDER) if _lcfg.get("enabled") else []
            except Exception as _le:
                _chain = []
                RENDER["messages"].append("  %s ⚠️ 文武戏判定失败，按配置链渲：%s" % (lb, _le))
            t_loras = _tela_loras_from_chain(_chain, cfg)
            cfg_act = dict(cfg)
            cfg_act["loras"] = t_loras
            RENDER["lora_last"] = _tela_lora_line(t_loras)
            RENDER["lora_note"] = RENDER.get("lora_note") or "tela 通道 · 按幕切链"
            RENDER["messages"].append(
                "  %s 🥊 LoRA 链（%d 条·单采）：%s"
                % (lb, len(t_loras), _tela_lora_line(t_loras)))

            def _log(msg, _lb=lb):
                RENDER["messages"].append("  %s %s" % (_lb, msg))

            def _prog(pct):
                RENDER["current_pct"] = max(0, min(100, int(pct)))

            # 幕间续接（开关在 config/continuity.json）：
            #   latent 片段续接 → 上一幕末 K 帧追加在参考图后，--pins 逐帧钉到第 0..K-1 帧；
            #   首帧锚定 → 上一幕末帧走 --first-frame 钉第 0 帧（与 ComfyUI 共用 _first/ACT-xx.png）。
            # latent 可用时优先，片段失败/不接再退回单帧首帧。
            _refs_n = len(refs)
            _clip_paths = []
            if _CONT.get("latent"):
                _cp, _cwhy = _tela_clip_anchor(acts_by.get(no - 1) or {}, act,
                                               int(_CONT.get("latent_frames") or 5))
                if _cp:
                    refs = refs + _cp
                    cfg_act["pins"] = ",".join(["none"] * _refs_n + [str(j) for j in range(len(_cp))])
                    _clip_paths = _cp
                    RENDER["messages"].append("  %s 🧬 latent 续接：%s（--pins 逐帧钉住）" % (lb, _cwhy))
                else:
                    RENDER["messages"].append(
                        "  %s ⚠️ latent 续接跳过（%s）%s"
                        % (lb, _cwhy, "→ 退回单帧首帧" if _CONT.get("first_frame") else "→ 本幕不续接"))
            if not _clip_paths:
                if _CONT.get("first_frame"):
                    _ff, _ffwhy = _tela_first_anchor(acts_by.get(no - 1) or {}, act)
                    if _ff:
                        cfg_act["first_frame"] = _ff
                        RENDER["messages"].append("  %s 📌 首帧锚定：%s（%s）"
                                                  % (lb, os.path.basename(_ff), _ffwhy))
                    else:
                        RENDER["messages"].append("  %s 📌 无首帧锚定（%s）" % (lb, _ffwhy))
                elif not _CONT.get("latent"):
                    RENDER["messages"].append("  %s 📌 无续接（首帧锚定 / latent 续接都已关闭）" % lb)

            RENDER["messages"].append("🎬 %s 开始（%d 张参考图%s，%.1fs，种子 %d）"
                                      % (lb, _refs_n,
                                         ("＋%d 帧续接片段" % len(_clip_paths)) if _clip_paths else "",
                                         sec, seed))
            # 跑马灯参数补上本幕种子 + LoRA 链
            RENDER["params"] = _tela_ui_params(
                cfg, _w, _h, _asp_lbl,
                lora_note=(_tela_lora_short(t_loras) or "") +
                          ("" if not seed else " · 种子%d" % int(seed)))
            _set_stage("sample1")
            res = tela_bridge.run_one(pf, refs, out_raw, cfg_act, sec, seed=seed,
                                      size=(_w, _h),
                                      on_log=_log, on_progress=_prog,
                                      stop_flag=lambda: bool(RENDER.get("stop")))
            RENDER.pop("current_pct", None)
            if not res.get("ok"):
                RENDER["messages"].append("❌ %s 失败（rc=%s，日志 %s）：%s"
                                          % (lb, res.get("rc"), res.get("log"),
                                             (res.get("err") or "")[:400]))
                RENDER["done"] = i
                continue

            # 二采细化：一采成片当 canvas，低 denoise 在 latent 空间重采样一遍。
            # 音轨直接从一采片带过去（--audio 传文件路径 = 保留原音轨，不重生成）。
            # 失败不废掉整幕：退回一采片归档，只在日志标一句。
            out_final = out_raw
            _total_elapsed = float(res.get("elapsed", 0) or 0)
            if _refine_on and not RENDER.get("stop"):
                _ref_out = os.path.join(work, "%s_%s_refine.mp4" % (lb, _ts))
                cfg_ref = dict(cfg_act)
                _canvas_v = out_raw
                _r_mp = float(cfg.get("refine_mp") or 0)
                _r_steps = int(cfg.get("refine_steps") or 0)
                _r_note = "沿用一采 %dx%d / %d 步" % (_w, _h, int(cfg.get("steps") or 6))
                _r_size = (_w, _h)
                if _r_mp > 0 and _r_mp != float(cfg.get("mp") or 0):
                    # 高二采像素量：先把一采成片放大到目标尺寸当 canvas（tela 的 canvas 与 --size 同尺寸），
                    # 再用目标像素量重采样。ffmpeg lanczos 放大不做生成，只补像素；细节由二采 DiT 补。
                    _tw2, _th2 = tela_bridge._mp_size(_r_mp, ratio=_asp_ratio)
                    _r_size = (_tw2, _th2)
                    _canvas2 = os.path.join(work, "%s_%s_canvas.mp4" % (lb, _ts))
                    _ff = _ffmpeg_bin()
                    try:
                        _rs = subprocess.run(
                            [_ff, "-y", "-v", "error", "-i", out_raw, "-an",
                             "-vf", "scale=%d:%d:flags=lanczos" % (_tw2, _th2),
                             "-c:v", "libx264", "-preset", "veryfast", "-crf", "10",
                             "-pix_fmt", "yuv420p", _canvas2],
                            capture_output=True, text=True, timeout=900)
                        if _rs.returncode == 0 and os.path.isfile(_canvas2) and os.path.getsize(_canvas2) > 0:
                            _canvas_v = _canvas2
                            cfg_ref["mp"] = _r_mp
                            _r_note = "%dx%d（一采原片放大当 canvas）" % (_tw2, _th2)
                        else:
                            _log("⚠️ 二采放大 canvas 失败（%s）→ 退回一采原尺寸二采"
                                 % ((_rs.stderr or "").strip()[:160] or ("rc=%s" % _rs.returncode)))
                    except Exception as _e:
                        _log("⚠️ 二采放大 canvas 异常（%s）→ 退回一采原尺寸二采" % _e)
                if _r_steps > 0 and _r_steps != int(cfg.get("steps") or 6):
                    cfg_ref["steps"] = _r_steps
                    cfg_ref["knots"] = tela_bridge.knots_for_steps(_r_steps, cfg.get("knots"))
                    _r_note += " · %d 步 knots=%s" % (_r_steps, cfg_ref["knots"])
                cfg_ref["canvas"] = _canvas_v
                cfg_ref["denoise"] = _refine_dn
                cfg_ref["audio"] = out_raw           # 保留一采音轨
                cfg_ref.pop("first_frame", None)     # 二采沿用一采首帧，不再重复锚定
                cfg_ref.pop("pins", None)            # 同理：一采已把帧钉住，二采 canvas 自带
                _refs_ref = refs[:_refs_n]           # 二采只喂真实参考图，不带续接片段帧
                _log("🔁 二采细化开始（denoise %.2f，%s，沿用一采音轨，同 prompt/refs/seed）"
                     % (_refine_dn, _r_note))
                _set_stage("refine")
                RENDER["current_pct"] = 0
                res2 = tela_bridge.run_one(
                    pf, _refs_ref, _ref_out, cfg_ref, sec, seed=seed, size=_r_size,
                    on_log=_log, on_progress=_prog,
                    stop_flag=lambda: bool(RENDER.get("stop")))
                RENDER.pop("current_pct", None)
                _total_elapsed += float(res2.get("elapsed", 0) or 0)
                if res2.get("ok"):
                    out_final = _ref_out
                    _log("✅ 二采完成，归档二采片（一采片留在 work 备查）")
                else:
                    _log("⚠️ 二采失败（rc=%s）：%s → 退回一采片归档"
                         % (res2.get("rc"), (res2.get("err") or "")[:200]))

            # 出片后自动超分（Real-ESRGAN）：先二采、再超分。
            # 失败不废掉整幕：退回未超分片归档，只在日志标一句。
            if _sr_on and not RENDER.get("stop"):
                _sr_out = os.path.join(work, "%s_%s_sr.mp4" % (lb, _ts))
                _log("🔎 超分开始（%s，出片后自动后处理）" % video_sr.mode_name(_sr_mode))
                _set_stage("sr")
                RENDER["current_pct"] = 0

                def _sr_prog(pct):
                    RENDER["current_pct"] = max(0, min(100, int(pct)))

                res_sr = video_sr.upscale_video(
                    out_final, _sr_out, mode=_sr_mode, cfg=cfg, ffmpeg=_ffmpeg_bin(),
                    log=_log, on_progress=_sr_prog,
                    stop_flag=lambda: bool(RENDER.get("stop")))
                RENDER.pop("current_pct", None)
                _total_elapsed += float(res_sr.get("elapsed") or 0)
                if res_sr.get("ok"):
                    out_final = _sr_out
                    _log("✅ 超分完成（%s，%d 帧，%.0fs）"
                         % (video_sr.mode_name(_sr_mode), int(res_sr.get("frames") or 0),
                            float(res_sr.get("elapsed") or 0)))
                else:
                    _log("⚠️ 超分失败：%s → 退回未超分片归档" % (res_sr.get("err") or "未知错误"))

            # 归档：与 ComfyUI 同一命名规范，下游（审查/导出/首帧）不用改
            _set_stage("finish")
            try:
                out_dir = _out_dir()
                # 新剧集第一次渲染时该目录还不存在，copy 会直接 WinError 3。
                # 主链在 copy 前有 makedirs，tela 分支必须同样先建。
                os.makedirs(out_dir, exist_ok=True)
                dst = os.path.join(out_dir, "%s_%s_%s.mp4" % (_base, lb, _ts))
                shutil.copy2(out_final, dst)
                _faststart(dst)
                _make_poster(dst)
                SESSION_VIDEOS[(_ep_key(), lb)] = dst
                RENDER["video"] = dst
                RENDER["messages"].append(
                    "💾 %s 归档 → %s" % (lb, os.path.basename(dst)))
            except Exception as ae:
                # 归档失败不等于片子没了：原始文件还在 work 目录，直接指过去，
                # 别让「完成」后面挂着一个看不见的成片。
                dst = out_final if os.path.isfile(out_final) else out_raw
                RENDER["video"] = dst if os.path.isfile(dst) else RENDER.get("video")
                RENDER["messages"].append(
                    "⚠️ %s 归档失败（片子仍在 %s）：%s" % (lb, dst, ae))
            try:
                vdur = _probe_dur(dst)
            except Exception:
                vdur = sec
            _sig_put(lb, act)
            _progress_mark(lb)
            # 本幕末帧 → 下一幕首帧锚定图（供 --first-frame 用；跨场景/换主主体不生成）
            _tela_auto_first(no, dst if os.path.isfile(dst) else out_final, acts_by, log=_anchor_log)
            RENDER["done"] = i
            RENDER["plan_done"].append(lb)
            RENDER["messages"].append("✅ %s 完成（%d/%d）· %.1fs 片长 · 耗时 %.0fs（%.1fs/秒）%s"
                                      % (lb, i, len(sel_acts), vdur, _total_elapsed,
                                         (_total_elapsed / max(0.1, vdur)),
                                         " · 含二采" if out_final != out_raw else ""))
            RENDER["current"] = None
            RENDER["current_no"] = None
            RENDER["current_started"] = None
        RENDER["messages"].append("✅ tela 渲染流程结束")
        try:
            _save_render_seeds(_seeds, only_path=STATE.get("path") or "")
        except Exception:
            pass
    except Exception as e:
        RENDER["error"] = "%s: %s" % (type(e).__name__, e)
        RENDER["messages"].append("❌ " + RENDER["error"])
    finally:
        RENDER["running"] = False
        RENDER["worker_alive"] = False
        RENDER["finished"] = _t.time()
        RENDER["current"] = None
        RENDER["current_no"] = None
        RENDER["current_started"] = None


def _ffprobe_bin():
    """按「内置 → 本机 → PATH」的顺序找 ffprobe（与 _ffmpeg_bin 同一套目录）。"""
    try:
        for c in (os.path.join(HERE, "runtime", "ffmpeg", "bin", "ffprobe.exe"),
                  r"D:\ffmpeg\bin\ffprobe.exe",
                  r"C:\ffmpeg\bin\ffprobe.exe",
                  shutil.which("ffprobe") or ""):
            if c and os.path.isfile(c):
                return c
    except Exception:
        pass
    return "ffprobe"


def _probe_dur(path):
    """ffprobe 取时长；失败返回 0。"""
    try:
        r = subprocess.run([_ffprobe_bin(), "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", path],
                           capture_output=True, timeout=20, text=True)
        return float((r.stdout or "").strip() or 0)
    except Exception:
        return 0.0


def _probe_wh(path):
    """ffprobe 取首条视频流的 (w, h)；失败返回 (0, 0)。"""
    try:
        fp = os.path.join(os.path.dirname(_ffmpeg_bin()), "ffprobe.exe")
        exe = fp if os.path.isfile(fp) else (shutil.which("ffprobe") or "ffprobe")
        r = subprocess.run([exe, "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "stream=width,height", "-of", "csv=p=0", path],
                           capture_output=True, timeout=20, text=True)
        parts = ((r.stdout or "").strip().splitlines() or [""])[0].split(",")
        return int(parts[0]), int(parts[1])
    except Exception:
        return 0, 0


@app.get("/api/engine/tela")
def api_tela_get():
    """tela 通道的状态与配置：路径、GPU、可用权重、当前参数。"""
    cfg = tela_bridge._load_cfg()
    exe = tela_bridge.tela_exe(cfg)
    info = {}
    ok = False
    if exe:
        try:
            ok, info = tela_bridge.probe(cfg, timeout=90)
        except Exception as e:
            info = {"why": str(e)}
    w, h = tela_bridge._mp_size(cfg.get("mp", 0.5))
    return {"ok": True, "backend": _render_backend(), "installed": bool(exe),
            "exe": exe, "probe_ok": ok, "gpu": info.get("gpu", ""),
            "supported": info.get("supported", False),
            "ffmpeg": info.get("ffmpeg", False),
            "checkpoints": info.get("checkpoints", []),
            "why": info.get("why", ""), "raw": info.get("raw", "")[:1200],
            "settings": cfg, "size": [w, h],
            "sr_ready": video_sr.available(cfg)[0], "sr_why": video_sr.available(cfg)[1],
            "ffprobe": shutil.which("ffprobe") or "",
            "ffmpeg_path": shutil.which("ffmpeg") or "",
            "path_head": (os.environ.get("PATH") or "")[:300],
            "continuity": continuity.load(),
            "est_sec_5s": round(tela_bridge.est_seconds(cfg.get("mp", 0.5), 5.0))}


@app.get("/api/continuity")
def api_continuity_get():
    """幕间续接开关：首帧锚定 / latent 片段续接。全局，所有出片通道共用。"""
    return {"ok": True, "continuity": continuity.load(),
            "clip_frames": list(continuity.CLIP_FRAMES)}


class ContinuityReq(BaseModel):
    first_frame: bool = True
    latent: bool = False
    latent_frames: int = 5


@app.post("/api/continuity")
def api_continuity_post(req: ContinuityReq):
    patch = {}
    _fs = getattr(req, "model_fields_set", None) or getattr(req, "__fields_set__", set())
    if "first_frame" in _fs:
        patch["first_frame"] = bool(req.first_frame)
    if "latent" in _fs:
        patch["latent"] = bool(req.latent)
    if "latent_frames" in _fs:
        patch["latent_frames"] = int(req.latent_frames)
    cfg, err = continuity.save(patch)
    if err:
        return {"ok": False, "msg": "保存失败：%s" % err, "continuity": cfg}
    return {"ok": True, "continuity": cfg, "msg": "已保存续接设置"}


class TelaCfgReq(BaseModel):
    home: str = ""
    models: str = ""
    comfy_models: str = ""
    cache: str = ""
    spill: str = ""
    checkpoint: str = ""
    text_encoder: str = ""
    loras: list = []
    sampler: str = ""
    knots: str = ""
    steps: int = 0
    cfg: float = 0
    quant_dit: str = ""
    quant_attn: str = ""
    vram_budget: str = ""
    ram_budget: str = ""
    combat_scale: float = 0
    combat_cap: float = 0
    accel_cap: float = 0
    refine: bool = False
    refine_denoise: float = 0
    refine_mp: float = 0
    refine_steps: int = 0
    sr: bool = False
    sr_mode: str = ""
    crf: int = 0
    mp: float = 0
    audio: str = ""
    backend: str = ""


@app.post("/api/engine/tela")
def api_tela_post(req: TelaCfgReq):
    patch = {}
    for k in ("home", "models", "comfy_models", "cache", "spill", "checkpoint",
              "sampler", "knots", "quant_dit", "quant_attn", "vram_budget", "ram_budget",
              "audio"):
        v = getattr(req, k, "")
        if isinstance(v, str) and v.strip():
            patch[k] = v.strip()
    if req.loras:
        patch["loras"] = req.loras
    if req.steps:
        patch["steps"] = int(req.steps)
    if req.cfg:
        patch["cfg"] = float(req.cfg)
    for k in ("combat_scale", "combat_cap", "accel_cap"):
        v = getattr(req, k, 0)
        if v and v > 0:
            patch[k] = float(v)
    # 二采：开关要能显式关掉（False 也要写），denoise 只在合理区间保存
    _fs = getattr(req, "model_fields_set", None) or getattr(req, "__fields_set__", set())
    if "text_encoder" in _fs:
        patch["text_encoder"] = str(req.text_encoder or "").strip()
    if "refine" in _fs:
        patch["refine"] = bool(req.refine)
    if req.refine_denoise and 0 < float(req.refine_denoise) < 1:
        patch["refine_denoise"] = float(req.refine_denoise)
    # 二采像素量 / 二采步数：0 要能写回（复位成「与一采相同」）
    if "refine_mp" in _fs:
        try:
            patch["refine_mp"] = max(0.0, round(float(req.refine_mp or 0), 2))
        except Exception:
            pass
    if "refine_steps" in _fs:
        patch["refine_steps"] = max(0, min(30, int(req.refine_steps or 0)))
    # 超分：开关要能显式关掉（False 也写）；模式只收 x2 / x4
    if "sr" in _fs:
        patch["sr"] = bool(req.sr)
    if req.sr_mode and str(req.sr_mode).strip().lower() in video_sr.SR_MODES:
        patch["sr_mode"] = str(req.sr_mode).strip().lower()
    if req.crf:
        patch["crf"] = int(req.crf)
    if req.mp:
        patch["mp"] = float(req.mp)
    cfg, err = tela_bridge._save_cfg(patch)
    if err:
        return {"ok": False, "msg": "保存失败：%s" % err}
    if req.backend in _BACKENDS:
        ok, e2 = _set_render_backend(req.backend)
        if not ok:
            return {"ok": False, "msg": "保存渲染后端失败：%s" % e2}
    return {"ok": True, "settings": cfg, "backend": _render_backend(),
            "msg": "已保存 tela 通道设置"}


@app.post("/api/engine/tela/test")
def api_tela_test():
    """跑 tela doctor 真检一遍，不只读配置。"""
    cfg = tela_bridge._load_cfg()
    if not tela_bridge.tela_exe(cfg):
        return {"ok": False, "msg": "找不到 tela.exe"}
    try:
        ok, info = tela_bridge.probe(cfg, timeout=120)
    except Exception as e:
        return {"ok": False, "msg": "doctor 执行异常：%s" % e}
    return {"ok": bool(ok), "gpu": info.get("gpu"), "supported": info.get("supported"),
            "ffmpeg": info.get("ffmpeg"), "checkpoints": info.get("checkpoints"),
            "raw": info.get("raw", ""), "msg": "环境正常" if ok else "环境不满足（见 raw）"}


def _strata_proc_mem():
    """本机 Strata 是否在跑：返回 (pid, 占用内存GB)；没在跑返回 None。"""
    try:
        out = subprocess.check_output(
            ["tasklist", "/fi", "imagename eq strata.exe", "/fo", "csv", "/nh"],
            stderr=subprocess.DEVNULL, timeout=4).decode("gbk", "ignore")
    except Exception:
        return None
    for ln in (out or "").splitlines():
        ln = ln.strip()
        if not ln.lower().startswith('"strata.exe"'):
            continue
        parts = [p.strip('"') for p in ln.split('","')]
        if len(parts) >= 5:
            mem = parts[4].replace(",", "").replace("K", "").strip()
            try:
                gb = round(int(mem) / 1024.0 / 1024.0, 1)
            except Exception:
                gb = 0.0
            return parts[1], gb
    return None


@app.post("/api/render/start")
def api_render_start(req: RenderReq):
    _be = _render_backend()
    # 本地渲染前：自动关闭本机模型（Strata 常驻 ~16GB 内存 + 自启的 ComfyUI 占显存），腾出资源
    if _be in ("tela", "local") and not getattr(req, "ignore_strata", False):
        try:
            from core import local_power as _lp
            if _lp.strata_inflight() > 0:
                return {"ok": False, "msg": "本机模型正在生成中（Strata 有请求在跑），等它结束/取消后再点渲染"}
            _ok, _pmsg = _lp.stop_for_render()
            if not _ok:
                return {"ok": False, "msg": "渲染前自动关闭本机模型失败：%s（可手动关掉后再渲染，或传 ignore_strata=true）" % _pmsg}
        except Exception as _e:
            print("[warn] 渲染前自动关本机模型失败：", _e)
    if _be == "tela":
        # tela 通道不依赖 ui.layout / ComfyUI，独立 worker
        if RENDER["running"]:
            return {"ok": False, "msg": "已有渲染任务在进行"}
        if RENDER.get("worker_alive"):
            return {"ok": False, "msg": "上一轮中断的线程还在回收（最多约 25 秒），请稍后再试"}
        if not STATE["data"]:
            data, name, path = load_storyboard(STATE["root"])
            if data:
                STATE["data"], STATE["name"], STATE["path"] = data, name, path
        if not STATE["data"]:
            return {"ok": False, "msg": "请先加载分镜"}
        t = threading.Thread(target=_render_worker_tela, args=(req,), daemon=True)
        t.start()
        return {"ok": True, "msg": "tela 渲染已启动"}
    if not HAS_UI:
        return {"ok": False, "msg": "渲染模块 ui.layout 不可用"}
    if RENDER["running"]:
        return {"ok": False, "msg": "已有渲染任务在进行"}
    if RENDER.get("worker_alive"):
        return {"ok": False, "msg": "上一轮中断的线程还在回收（最多约 25 秒），请稍后再试"}
    if not STATE["data"]:
        data, name, path = load_storyboard(STATE["root"])
        if data:
            STATE["data"], STATE["name"], STATE["path"] = data, name, path
    if not STATE["data"]:
        return {"ok": False, "msg": "请先加载分镜"}
    t = threading.Thread(target=_render_worker, args=(req,), daemon=True)
    t.start()
    return {"ok": True, "msg": "渲染已启动"}


@app.get("/api/lora/status")
def api_lora_status():
    """打斗 LoRA 的当前状态 + 整包武戏判定表。只读，不碰渲染。

    存在的理由：这套 LoRA 是纯后端钩子，前端原本完全看不见 —— 用户没法确认
    它到底有没有生效、哪些幕在吃。这里把判定结果全摊开，谁被判武戏、凭什么叫分。
    """
    cfg = _lora_cfg()
    try:
        _ensure_loaded()
    except Exception:
        pass
    mode = cfg.get("acts")
    auto = isinstance(mode, str) and mode.strip().lower() == "auto"
    acts = (STATE.get("data") or {}).get("acts") or []
    th = 15
    try:
        th = int(cfg.get("auto_min") or 15)
    except Exception:
        th = 15
    rows, hit = [], 0
    mp = None
    if auto:
        try:
            mp = _combat_acts_map()
        except Exception:
            mp = None
    for a in acts:
        try:
            no = int(a.get("no") or 0)
        except Exception:
            continue
        sc, why = _combat_score(a)
        if mp is not None:
            ok = bool((mp.get(no) or (False,))[0])
        elif auto:
            ok = sc >= th          # 判据失效 → 全幕
        else:
            try:
                want = [int(x) for x in (mode or [])]
            except Exception:
                want = []
            ok = (not want) or (no in want)
        if ok:
            hit += 1
        rows.append({"no": no, "title": a.get("title") or "",
                     "combat": ok, "score": sc if sc > -900 else -1,
                     "why": why})
    return {
        "enabled": bool(cfg.get("enabled")),
        "file": cfg.get("file") or "",
        "w1": cfg.get("w1"), "w2": cfg.get("w2"),
        "acts_mode": mode, "auto": auto, "auto_min": th,
        "detect_failed": bool(auto and mp is None and acts),
        "total": len(rows), "combat": hit,
        "acts": rows,
    }


@app.get("/api/render/status")
def api_render_status():
    import time as _t
    now = _t.time()
    elapsed = round(now - RENDER["started"], 1) if RENDER["started"] else 0
    cur_elapsed = round(now - RENDER["current_started"], 1) if RENDER.get("current_started") else 0
    return {
        "running": RENDER["running"], "done": RENDER["done"], "total": RENDER["total"],
        "elapsed": elapsed, "video": RENDER["video"], "error": RENDER["error"],
        "stopped": bool(RENDER.get("stop")), "ep": _ep_key(),
        # 中断后后台线程是否还在回收（true 时开不了下一轮，最多约 25 秒）
        "worker_alive": bool(RENDER.get("worker_alive")),
        # 当前正在渲的那一幕（前端靠它做流动光带）
        "current": RENDER.get("current"),
        "current_no": RENDER.get("current_no"),
        "current_elapsed": cur_elapsed,
        # 本幕打斗 LoRA 到底挂没挂、为什么 —— 光有日志还不够，状态里也得能读
        "lora": {"on": bool((RENDER.get("lora_last") or "").strip()),
                 "weights": RENDER.get("lora_last") or "",
                 "note": RENDER.get("lora_note") or ""},
        "plan": RENDER.get("plan") or [],
        "plan_done": RENDER.get("plan_done") or [],
        # 路线 / 参数 / 当前阶段（剧集结构页流光跑马灯用；老前端忽略即可）
        "route": RENDER.get("route") or "",
        "params": RENDER.get("params") or "",
        "stages": RENDER.get("stages") or [],
        "stageIdx": int(RENDER.get("stage_idx") or 0),
        "stageT0": RENDER.get("stage_t0"),
        "messages": RENDER["messages"][-30:],
        "progress": _read_progress(),
    }


def _progress_path():
    if HAS_UI:
        try:
            return UIL.render_progress_file()
        except Exception:
            pass
    return os.path.join(HERE, "modules", "render_progress.json")


# ---------------- 成片有效性：别把旧片当新片 ----------------
# 重导包 / 换方案后幕号还是 ACT-01..，光看文件名会把旧成片当成"这幕已经渲过"，
# 一路「已有成片，跳过」，跳过时又拿旧片末帧去填下一幕尾帧 —— 脏图就这么一路传下去。
# 这里给每幕记一份内容指纹，判「跳过」时同时看成片时间和指纹。
SIG_PATH = os.path.join(HERE, "config", "act_sigs.json")


def _act_sig(act):
    """一幕的内容指纹：只取 prompt + refs。
    改提示词/换参考图 → 指纹变；只改标题或时间码 → 指纹不变（不该逼着重渲）。"""
    try:
        raw = json.dumps([act.get("prompt") or "", act.get("refs") or []],
                         ensure_ascii=False, sort_keys=True)
        return hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]
    except Exception:
        return ""


def _sig_load():
    try:
        with open(SIG_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _sig_put(lb, act):
    """渲完一幕记指纹。独立 sidecar（config/act_sigs.json），不碰 pyc 的 render_progress。"""
    try:
        d = _sig_load()
        d["%s|%s" % (_ep_key(), lb)] = {"sig": _act_sig(act), "ts": time.time()}
        if len(d) > 3000:
            d = dict(sorted(d.items(), key=lambda kv: -((kv[1] or {}).get("ts") or 0))[:2000])
        os.makedirs(os.path.dirname(SIG_PATH), exist_ok=True)
        with open(SIG_PATH, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _act_fresh(no, act, video):
    """这幕现存成片还算不算「当前分镜的成片」。返回 (算不算, 理由)。

    指纹优先，mtime 兜底：
    1) 有指纹记录 → 必须与当前 prompt+refs 一致才算有效（指纹是渲完那幕时亲自记的，最权威）。
       不一致就等于「分镜改过」，哪怕成片文件时间更新也要重渲 ——
       7-Zip/资源管理器解压会保留包内原始时间戳，只比 mtime 会被这类包骗过去。
    2) 没有指纹记录（本功能上线前渲的老片、或画布产物）→ 才看 mtime：
       成片比分镜 JSON 新即认作真断点。
    都不满足 → 旧片作废，重渲。
    """
    lb = "ACT-%02d" % int(no)
    rec = _sig_load().get("%s|%s" % (_ep_key(), lb)) or {}
    if rec.get("sig"):
        if rec.get("sig") == _act_sig(act):
            return True, "内容未变"
        return False, ""
    try:
        jp = STATE.get("path") or ""
        if jp and os.path.isfile(jp) and video and os.path.isfile(video):
            if os.path.getmtime(video) >= os.path.getmtime(jp) - 1:
                return True, "成片比分镜新"
    except Exception:
        pass
    return False, ""


def _read_progress():
    """已渲染成功的幕（断点续传记录）"""
    try:
        with open(_progress_path(), encoding="utf-8") as f:
            d = json.load(f)
        done = d.get("done") or d.get("acts") or d
        if isinstance(done, dict):
            return sorted(done.keys())
        if isinstance(done, list):
            return [str(x) for x in done]
    except Exception:
        pass
    return []


def _archive_ep_clips():
    """把本集已渲的幕片移进 `_stale_<时间戳>/` 子目录（只移动不删除），返回 (数量, 目录)。

    只清 render_progress 是没用的：判「已有成片」看的是成片文件本身，
    不清走文件，点了重置照样一路跳过。
    """
    d = _out_dir()
    if not os.path.isdir(d):
        return 0, ""
    dst = os.path.join(d, "_stale_%s" % time.strftime("%Y%m%d_%H%M%S"))
    n = 0
    for f in os.listdir(d):
        p = os.path.join(d, f)
        if not (os.path.isfile(p) and f.lower().endswith(".mp4")):
            continue
        try:
            os.makedirs(dst, exist_ok=True)
            shutil.move(p, os.path.join(dst, f))
            n += 1
        except Exception:
            pass
    return n, (dst if n else "")


@app.post("/api/render/reset")
def api_render_reset(req: dict = None):
    """清空断点续传进度（让已渲染的幕重新渲）

    purge_clips=True 时连本集成片一起归档到 _stale_<ts>/，因为"已有成片"的判据是文件在不在。
    """
    if RENDER["running"]:
        return {"ok": False, "msg": "渲染进行中，无法重置"}
    p = _progress_path()
    acts = (req or {}).get("acts")
    if (req or {}).get("purge_clips"):
        n, d = _archive_ep_clips()
        try:
            sig = _sig_load()
            pre = _ep_key() + "|"
            sig = {k: v for k, v in sig.items() if not k.startswith(pre)}
            with open(SIG_PATH, "w", encoding="utf-8") as f:
                json.dump(sig, f, ensure_ascii=False, indent=1)
        except Exception:
            pass
        try:
            if os.path.isfile(p):
                os.remove(p)
        except Exception:
            pass
        RENDER["video"] = None
        RENDER["done"] = 0
        RENDER["messages"] = []
        return {"ok": True,
                "msg": ("已重置：%d 个成片移到 %s，下次全部重渲"
                        % (n, os.path.basename(d))) if n else "已重置：本集没有已渲成片，下次全部重渲",
                "progress": [], "archived": n}
    try:
        if acts:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            key = "done" if isinstance(d.get("done"), dict) else ("acts" if isinstance(d.get("acts"), dict) else None)
            if key:
                for a in acts:
                    d[key].pop(str(a), None)
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False, indent=1)
                return {"ok": True, "msg": "已重置 %d 幕" % len(acts), "progress": _read_progress()}
        if os.path.isfile(p):
            os.remove(p)
        return {"ok": True, "msg": "进度已清空", "progress": []}
    except Exception as e:
        return {"ok": False, "msg": "重置失败：%s" % e}


def _comfy_interrupt(port="8188"):
    """真的打断 ComfyUI 当前任务，并清掉排队

    只置 RENDER["stop"] 是不够的：逐幕循环卡在「等当前这一幕出片」上（5~15 分钟），
    标志要等这一幕结束才被看到 —— 用户体感就是「点了中断毫无反应」。
    """
    base = "http://127.0.0.1:%s" % (port or "8188")
    res = []
    try:
        import requests as _rq
    except Exception as e:
        return "requests 不可用：%s" % e
    try:
        r = _rq.post(base + "/interrupt", timeout=4)
        res.append("interrupt=%s" % r.status_code)
    except Exception as e:
        res.append("interrupt 失败(%s)" % str(e)[:40])
    try:
        r = _rq.post(base + "/queue", json={"clear": True}, timeout=4)
        res.append("清队列=%s" % r.status_code)
    except Exception as e:
        res.append("清队列失败(%s)" % str(e)[:40])
    return "，".join(res)


def _interrupt_patrol(port="8188", seconds=150):
    """打断后持续补刀：管线被打断后可能立刻又提交下一幕"""
    def run():
        import requests as _rq
        end = time.time() + seconds
        while time.time() < end and RENDER.get("stop"):
            try:
                _rq.post("http://127.0.0.1:%s/interrupt" % (port or "8188"), timeout=3)
            except Exception:
                pass
            time.sleep(1.5)
    threading.Thread(target=run, daemon=True).start()


@app.post("/api/render/stop")
def api_render_stop(port: str = "8188"):
    def _kill():
        be = _render_backend()
        if be == "runninghub":
            ids = rh_bridge.cancel_all()
            return "RunningHub 已取消 %d 个云端任务" % len(ids) if ids else "RunningHub 没有在跑的任务"
        if be == "rhtv":
            ids = rhtv_bridge.cancel_all()
            return "rhTV 已停止本地轮询 %d 个任务（画布上的任务可能仍在跑）" % len(ids)
        if be == "custom":
            custom_api.current_cancel()
            return "已请求自定义接口停止（接口侧能否立刻停取决于服务商）"
        if be == "autodl":
            ids = autodl_bridge.cancel_all()
            return "AutoDL 云端已发送中断（/interrupt）" if ids else "AutoDL 隧道未连接，无需中断"
        return _comfy_interrupt(port)

    if not RENDER["running"]:
        # 只有「后台线程还粘着」才去补刀 ComfyUI；纯空闲时绝不打断
        # （用户常同时开着 ComfyUI 手动跑对照，误点中断会把他的手动作业干掉）
        if RENDER.get("worker_alive"):
            return {"ok": False, "msg": "工作台没有进行中的渲染（后台线程仍在回收：%s）" % _kill()}
        return {"ok": False, "msg": "工作台没有进行中的渲染"}
    RENDER["stop"] = True
    RENDER["stop_at"] = time.time()
    RENDER["messages"].append("⏹ 已请求中断，正在打断当前任务…")
    # 【关键】状态立刻落定，不等后台线程解栈。
    # 旧实现只在逐幕 yield 之间查 stop 标志，管线卡在 /history 轮询里时永远读不到，
    # 实测卡了 41 分钟；这里先把界面从「渲染中」摘出来。
    RENDER["running"] = False
    RENDER["finished"] = time.time()
    RENDER["current"] = None
    RENDER["current_no"] = None
    RENDER["current_started"] = None
    msg = _kill()
    RENDER["messages"].append("⏹ 打断结果：%s" % msg)
    if _render_backend() in ("local", "autodl"):
        _interrupt_patrol(port)

    # 兜底：后台线程若 25 秒还没退出，强制释放渲染锁（否则永远不能开下一轮）
    def _watchdog():
        end = time.time() + 25
        while time.time() < end and RENDER.get("worker_alive"):
            time.sleep(1)
        if RENDER.get("worker_alive"):
            RENDER["worker_alive"] = False
            RENDER["messages"].append(
                "⚠️ 后台线程未在 25 秒内退出，已释放渲染锁（旧线程会在管线超时后自行回收，建议重启工作台更干净）")
    threading.Thread(target=_watchdog, daemon=True).start()
    return {"ok": True, "msg": "已中断（%s）" % msg}


@app.post("/api/render/force-reset")
def api_render_force_reset():
    """卡死逃生口：不管线程在干什么，强制把渲染状态清成空闲。"""
    alive = bool(RENDER.get("worker_alive"))
    RENDER["stop"] = True
    RENDER["stop_at"] = time.time()
    RENDER["running"] = False
    RENDER["worker_alive"] = False
    RENDER["finished"] = time.time()
    RENDER["current"] = None
    RENDER["current_no"] = None
    RENDER["current_started"] = None
    RENDER["messages"].append("🧹 已强制解除渲染锁（后台线程存活：%s）" % ("是" if alive else "否"))
    try:
        _seed_hook_remove()
    except Exception:
        pass
    return {"ok": True, "msg": "已强制解除卡住的渲染状态", "worker_alive": alive}


@app.get("/api/render/video")
def api_render_video():
    v = RENDER.get("output") or RENDER.get("video")
    if v and os.path.isfile(v):
        # no-cache：这个 URL 内容会随每批渲染改变，且 mp4 的 moov 在文件末尾，
        # 浏览器要发两次请求（先读尾部索引再读头部）。缓存住半截会表现成
        # 「播放器显示 0.05/0.05、只出一帧静止画面」。与 /api/review/video 保持一致。
        return FileResponse(v, media_type="video/mp4",
                            headers={"Cache-Control": "no-cache"})
    return JSONResponse({"error": "暂无视频"}, status_code=404)


def _ffmpeg_bin():
    """按「内置 → 本机 → PATH」的顺序找 ffmpeg，交付版与源码版都能命中。"""
    for c in (os.path.join(HERE, "runtime", "ffmpeg", "bin", "ffmpeg.exe"),
              r"D:\ffmpeg\bin\ffmpeg.exe",
              r"C:\ffmpeg\bin\ffmpeg.exe",
              shutil.which("ffmpeg") or ""):
        if c and os.path.isfile(c):
            return c
    return "ffmpeg"


def _is_faststart(path):
    """moov 是否已经在 mdat 之前。只看文件头 64KB，不做全文件扫描。

    faststart 后的布局是 ftyp → moov → mdat，moov 通常落在头几百字节；
    没做过的布局是 ftyp → [free] → mdat → … → moov，头 64KB 里只有 mdat。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(65536)
    except Exception:
        return True                     # 读不了就当它没问题，别去动它
    i_moov = head.find(b"moov")
    i_mdat = head.find(b"mdat")
    if i_moov < 0:
        return False
    return i_mdat < 0 or i_moov < i_mdat


def _faststart(path, quiet=True):
    """把 mp4 的 moov 从文件尾挪到文件头（`-movflags +faststart`，无损重封装）。

    为什么必须做：moov 在尾部的 mp4，浏览器要先跳到文件末尾读索引才能起播。
    这一步但凡被打断（换集、点了中断、缓存命中半截响应），就会表现成
    「播放器显示 0.05/0.05、只出一帧大静止画面」，刷新才恢复。
    根因在容器布局，不在文件内容，所以 ffprobe/Range 全都看着正常。

    `-c copy` 只重排索引、不重编码，7MB 的 5 秒片通常 1 秒内完成。
    任何失败都保留原文件 —— 绝不能因为这一步把成片弄坏。

    返回 True = 已是 faststart 或转换成功；False = 跳过/失败（原文件未动）。
    """
    try:
        if not path or not os.path.isfile(path) or os.path.getsize(path) < 1024:
            return False
        if _is_faststart(path):
            return True
        tmp = path + ".fs.tmp.mp4"
        try:
            os.remove(tmp)
        except Exception:
            pass
        r = subprocess.run([_ffmpeg_bin(), "-y", "-v", "error", "-i", path,
                            "-c", "copy", "-movflags", "+faststart", tmp],
                           capture_output=True, text=True, timeout=600)
        if r.returncode != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) < 1024:
            err = ((r.stderr or "").strip() or "转封装失败")[:120]
            try:
                os.remove(tmp)
            except Exception:
                pass
            if not quiet:
                RENDER["messages"].append("⚠️ faststart 跳过（%s）" % err)
            return False
        # 保险：转出来得是完整的 mp4（有 moov 且在头）
        if not _is_faststart(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass
            if not quiet:
                RENDER["messages"].append("⚠️ faststart 产物异常，保留原文件")
            return False
        os.replace(tmp, path)
        return True
    except Exception as e:
        if not quiet:
            RENDER["messages"].append("⚠️ faststart 异常：%s" % e)
        return False


def _make_poster(mp4_path):
    """生成首帧封面。OpenCV 的 imwrite 在 Windows 不支持中文路径，改用 imencode 写字节。"""
    try:
        import cv2
        pp = os.path.join(_out_dir(), ".posters", os.path.splitext(os.path.basename(mp4_path))[0] + ".jpg")
        os.makedirs(os.path.dirname(pp), exist_ok=True)
        cap = cv2.VideoCapture(mp4_path)
        ok, frame = cap.read()
        cap.release()
        if not ok:
            return None
        ok2, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
        if not ok2:
            return None
        with open(pp, "wb") as f:
            f.write(buf.tobytes())
        return pp
    except Exception:
        return None


def _poster_path(mp4_name):
    stem = os.path.splitext(os.path.basename(mp4_name))[0]
    return os.path.join(_out_dir(), ".posters", stem + ".jpg")


def _ensure_poster(mp4_name):
    """取封面；封面比 mp4 旧就重建。

    以前只看「jpg 在不在」，mp4 同名重渲（导出覆盖、同批次重跑）后
    封面还是上一次的 —— 前端缩略图显示的永远是上一轮画面。
    """
    pp = _poster_path(mp4_name)
    src = os.path.join(_out_dir(), os.path.basename(mp4_name))
    if not os.path.isfile(src):
        # 云端渲的片子躺在另一个根里：本机/云端两个目录都得找一遍
        for _r in _out_roots():
            _c = os.path.join(_r, os.path.basename(mp4_name))
            if os.path.isfile(_c):
                src = _c
                break
    if not os.path.isfile(src):
        return pp if os.path.isfile(pp) else None
    if os.path.isfile(pp):
        try:
            if os.path.getmtime(pp) >= os.path.getmtime(src) - 0.5:
                return pp
        except Exception:
            return pp
    return _make_poster(src) or (pp if os.path.isfile(pp) else None)


@app.get("/api/outputs")
def api_outputs():
    """成片库：当前剧集归档目录下的 mp4（本机根 + 云端根都算）"""
    items, seen = [], set()
    for _root in [_out_dir()] + [os.path.join(r, os.path.basename(_out_dir())) for r in _out_roots()]:
        if not os.path.isdir(_root):
            continue
        for f in os.listdir(_root):
            if not f.lower().endswith(".mp4") or f in seen:
                continue
            p = os.path.join(_root, f)
            try:
                mt, sz = int(os.path.getmtime(p)), os.path.getsize(p)
            except Exception:
                continue
            seen.add(f)
            items.append({"name": f, "size": sz, "mtime": mt,
                          "url": "/api/outputs/file?name=" + f,
                          "poster": "/api/outputs/poster?name=" + f + "&v=" + str(mt)})
    items.sort(key=lambda x: -x["mtime"])
    return {"dir": _out_dir(), "items": items[:60]}


@app.get("/api/outputs/poster")
def api_output_poster(name: str):
    pp = _ensure_poster(name)
    if pp and os.path.isfile(pp):
        return FileResponse(pp, media_type="image/jpeg",
                            headers={"Cache-Control": "no-store"})
    return JSONResponse({"error": "无封面"}, status_code=404)


@app.get("/api/outputs/file")
def api_output_file(name: str):
    base = os.path.basename(name)
    for _root in [_out_dir()] + [os.path.join(r, os.path.basename(_out_dir())) for r in _out_roots()]:
        p = os.path.join(_root, base)
        if os.path.isfile(p):
            return FileResponse(p, media_type="video/mp4", filename=base,
                                headers={"Cache-Control": "no-cache"})
    return JSONResponse({"error": "文件不存在"}, status_code=404)


# ---------------- 成片审查 ----------------
MARKS_DIR = os.path.join(HERE, "review_marks")


def _marks_path():
    """审核标记按剧集隔离（旧版是全局 review_marks.json，换分镜后标记会串到新剧集）"""
    stem = re.sub(r'[\\/:*?"<>|]+', "_", _ep_key())[:60] or "默认"
    return os.path.join(MARKS_DIR, stem + ".json")


def _load_marks():
    try:
        with open(_marks_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_marks(m):
    p = _marks_path()
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
    except Exception:
        pass
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def _progress_raw():
    try:
        with open(_progress_path(), encoding="utf-8") as f:
            d = json.load(f)
        node = d.get("done") if isinstance(d.get("done"), dict) else d
        return node if isinstance(node, dict) else {}
    except Exception:
        return {}


def _ep_key():
    """当前剧集标识（取目录名），用于成片/标记/会话产出的隔离"""
    try:
        return os.path.basename(os.path.abspath(STATE.get("root") or "")) or "默认"
    except Exception:
        return "默认"


# 本次服务运行期间渲染出的成片（剧集名, label）→ 路径。
# 只作归档失败时的兜底，不跨剧集复用。
SESSION_VIDEOS = {}


def _act_video(label):
    """当前剧集的成片：先查剧集输出目录，再查本次运行的会话产出。

    注意：绝不能回退到全局 ComfyUI 进度记录（render_progress.json 是所有剧集
    共用的一份），否则换分镜后旧片会被当成新分镜的成片，审查视图整排串台。
    """
    d = _out_dir()
    cands = []
    for _root in [d] + [os.path.join(r, os.path.basename(d)) for r in _out_roots()]:
        if not os.path.isdir(_root):
            continue
        for f in os.listdir(_root):
            # 本机渲的在本机根、云端渲的在云端根：审查视图两边都要能翻到
            if f.lower().endswith(".mp4") and ("_" + label + "_") in f:
                cands.append(os.path.join(_root, f))
    if cands:
        cands.sort(key=os.path.getmtime, reverse=True)
        return cands[0]
    p = SESSION_VIDEOS.get((_ep_key(), label))
    if p and os.path.isfile(p):
        return p
    return None


class MarkReq(BaseModel):
    act: str
    mark: str = "none"          # good / bad / none


@app.get("/api/review")
def api_review():
    _ensure_loaded()
    marks = _load_marks()
    acts = (STATE["data"] or {}).get("acts") or []
    raw = _progress_raw()
    out = []
    for a in acts:
        label = "ACT-%02d" % int(a.get("no") or 0)
        v = _act_video(label)
        ent = raw.get(label) or {}
        vid = ent.get("video") if isinstance(ent, dict) else None
        mt = None
        if v:
            try: mt = int(os.path.getmtime(v))
            except Exception: pass
        # 缩略图/播放地址都带 mp4 的 mtime 作版本号：
        # 重渲之后 URL 变了，浏览器不会再用上次缓存的旧封面（实测浏览器对
        # 图片会走启发式缓存，URL 不变就永远显示上一轮那一帧）。
        vt = ("&v=%d" % mt) if mt else ""
        out.append({
            "no": a.get("no"), "label": label, "title": a.get("title") or "",
            "group": a.get("group"), "dur": round(tc(a.get("end")) - tc(a.get("start")), 1),
            "has_video": bool(v),
            "url": ("/api/review/video?act=" + label + vt) if v else None,
            "poster": ("/api/review/poster?act=" + label + vt) if v else None,
            "size": os.path.getsize(v) if v else 0,
            "mtime": mt,
            "mark": marks.get(label, "none"),
            "prompt": (a.get("prompt") or "")[:160],
            "digest": prompt_digest(a.get("prompt") or "", 120),
        })
    summary = {
        "total": len(out),
        "rendered": sum(1 for x in out if x["has_video"]),
        "good": sum(1 for x in out if x["mark"] == "good"),
        "bad": sum(1 for x in out if x["mark"] == "bad"),
    }
    return {"ok": True, "acts": out, "marks": marks, "summary": summary}


@app.get("/api/review/video")
def api_review_video(act: str):
    v = _act_video(act)
    if v and os.path.isfile(v):
        return FileResponse(v, media_type="video/mp4",
                            headers={"Cache-Control": "no-cache"})
    return JSONResponse({"error": "该幕还没有成片"}, status_code=404)


@app.get("/api/review/poster")
def api_review_poster(act: str):
    v = _act_video(act)
    if v and os.path.isfile(v):
        pp = _ensure_poster(os.path.basename(v)) \
            if any(v.startswith(r) for r in _out_roots()) else _make_poster(v)
        if pp and os.path.isfile(pp):
            return FileResponse(pp, media_type="image/jpeg",
                                headers={"Cache-Control": "no-store"})
    return JSONResponse({"error": "无封面"}, status_code=404)


@app.post("/api/review/mark")
def api_review_mark(req: MarkReq):
    marks = _load_marks()
    if req.mark == "none":
        marks.pop(req.act, None)
    else:
        marks[req.act] = req.mark
    _save_marks(marks)
    return {"ok": True, "marks": marks}


# ---------------- Agent：提示词改写 ----------------
class AgentReq(BaseModel):
    act: str
    instruction: str
    model: str = "glm-4-flash"
    lang: str = "zh"          # zh=输出中文（默认）；en=保持英文；keep=跟随原文


class AgentBatchReq(BaseModel):
    acts: list = []           # 空 = 当前段
    instruction: str = ""
    model: str = "glm-4-flash"
    lang: str = "zh"
    only_english: bool = True  # 只处理英文幕，避免把已改好的中文再洗一遍


AGENT_SYSTEM = """你是短剧分镜提示词工程师。用户会给出一段英文分镜提示词和一句中文修改要求。
请输出改写后的完整提示词，规则：
1. 只输出提示词正文，不要任何解释、前言、代码块标记。
2. 保持原有结构与标记不变：subject_definitions、<Subject N>、<Picture N>、[Frame continuity]、
   【组xx·第x/x幕】、shot 时间戳段落等，顺序与数量都不变。
3. 只改与要求相关的部分（光线、天气、环境、情绪、动作、镜头语言、服装等），其余原样保留。
4. 仍是英文；长度与原文接近（±30%）；不要新增未引用的 <Picture N>。
5. 如果要求里提到的人物/场景在原文 <Subject N> 或 <Picture N> 中不存在，不要虚构引用，用文字描述补充。"""


AGENT_SYSTEM_ZH = """你是短剧分镜提示词工程师，服务 MiniMax H3 参考生视频模型（中文原生）。
输入可能是一段英文分镜，你要把它**整段重写成中文**，不是逐句翻译。

输出格式必须严格是下面六段，段名照抄，不要加别的字段：

【组xx·第x/x幕·起/承/转/合】事件名

一句话总述：谁 + 在哪 + 做了什么 + 结果。

场景：全程只发生在 @图片X 的<地点>——<可识别细节>。不许出现<禁止项>。画面里只有<人物A>与<人物B>。

参考图用法：@图片1 锁定<角色A>（<服装特征>）；@图片2 锁定<角色B>；@图片3 只作构图与站位参考，剪影不入镜。

保留范围：@图片1 完整保留<服装/发型/五官逐项>（fully_preserved）；@图片3 只保留<氛围/构图/色彩>，<原背景/布局/杂物>一律不带入（weak_reference）。每张图都要写，锁外形的逐项列，只借氛围的写清唯独不带走什么；禁止用「不要沿用背景」这类否定句代替。

连续性与空间关系：<A>在画面右/左、<B>在左/右，相距<距离>；<镜头>；物理要实：<可验证的物理细节>。

动作节拍：
0–1.5秒：……
1.5–3.2秒：……
3.2–5秒：……

台词（中文，<角色>，<语气>）：
<角色>：「……。」

声音：<环境音>、<物理声>；除上面台词外没有别的人声；配乐：<有/无>。

硬性禁止：
- 不要出现 subject_definitions / <Subject N> / <Picture N> / summary: / detailed_description: / [Shot N] / overall_soundscape 这些旧结构。
- 除角色名、专有名词外，不要写英文句子；不要中英混排。
- 参考图一律写「@图片N」，N 沿用原文 <Picture N> 的顺序，不新增、不跳号。
- 5 秒只写一个结果性事件；动作最多 3 拍，必须带秒数。
- 台词最多一句，写进正文；没有台词就写「本幕无台词」。
- 不输出 Markdown、代码块、解释。"""


def _agent_key():
    try:
        import core.provider_keys as pk
        return pk.get_key("zhipu", "ZHIPU_API_KEY") or ""
    except Exception:
        return ""


PLAN_SYSTEM = """你是短剧分镜的「长视频导演」。用户给你一个想法（可能带 @图片N 参考图）、总时长和每段时长，你输出**分段连续生成计划**。

硬规则：
1. 总时长 ÷ 每段时长 = 段数；每段 ÷ 5 秒 = 幕数（每幕 5 秒，一幕一个结果性事件）。
2. 跨段连续性：人物身份、服装、光线方向、运镜风格在段落边界保持连续；每段结尾保留一个仍在进行的动作，供下一段无缝承接。
3. 每幕提示词必须用中文六段结构，且必须逐字保留以下段标签（一个都不能少）：
   第 1 行：【组NN·第x/x幕·起/承/转/合】幕名
   第 2 段：一句话总述：……
   第 3 段：场景：……（先锁地点、锁人数、锁禁止项）
   第 4 段：参考图用法：@图片1 ……；@图片2 ……（N=该幕 refs 顺序）
   第 5 段：保留范围：@图片1 完整保留<服装/发型/五官逐项>（fully_preserved）；@图片3 只保留<氛围/构图/色彩>，<原背景/布局/杂物>不带入（weak_reference）——每张图都写；锁外形的逐项列，只借氛围的写清唯独不带走什么；不许用「不要沿用背景」这类否定句
   第 6 段：连续性与空间关系：……
   第 7 段：动作节拍：\n0–1.5秒：……\n1.5–3.2秒：……\n3.2–5秒：……
   第 8 段：台词与声音：……（无台词也要写环境声）
4. 动作幕每幕最多 1 句中文台词，文戏最多 2 句；台词用「角色：「台词」」写进正文。
5. 参考图编号 @图片N 必须严格按输入里「各段参考图顺序」对应，不得新增、跳号；占位/尾帧槽不写。
6. 场景先锁地点、锁人数、锁禁止项；不要把带人物的参考图背景写进场景。
7. 相邻幕的正文不得相同；组内相似度 ≤0.85。
8. 只输出 JSON，不要解释、不要 Markdown 代码块。

输出 JSON 格式：
{"segments":[{"g":段号,"title":"段名","acts":[{"no":幕号,"title":"幕名","prompt":"六段提示词全文","dialogue":[{"speaker":"角色","text":"台词"}]}]}]}"""


class PlanReq(BaseModel):
    idea: str = ""
    total_sec: int = 80
    seg_sec: int = 20
    refs: list = []          # 该批幕可用的参考图键（用于 @图片N 说明）
    refs_map: dict = {}      # 段号 → 该段参考图键顺序（@图片N 按这个顺序）
    asset_meta: dict = {}    # 参考图键 → {name, type}，让模型知道每张是谁
    model: str = "glm-4-plus"
    lang: str = "zh"


@app.post("/api/agent/key")
def api_agent_key(req: dict):
    pid = str((req or {}).get("provider") or "")
    if pid not in LLM_PROVIDERS:
        return {"ok": False, "msg": "未知提供商"}
    key = str((req or {}).get("key") or "").strip()
    if not key:
        return {"ok": False, "msg": "Key 不能为空"}
    ok, err = _save_agent_key(pid, key)
    if not ok:
        return {"ok": False, "msg": "保存失败：%s" % err}
    return {"ok": True, "msg": "%s Key 已保存" % LLM_PROVIDERS[pid]["name"]}


@app.post("/api/agent/key/test")
def api_agent_key_test(req: dict):
    """用这条 Key 真调一次最小请求（1 token），验证是否可用。"""
    pid = str((req or {}).get("provider") or "")
    model = str((req or {}).get("model") or "")
    if pid not in LLM_PROVIDERS:
        return {"ok": False, "msg": "未知提供商"}
    if model not in AGENT_MODELS:
        model = [k for k, v in AGENT_MODELS.items() if v["provider"] == pid][0]
    # 只测不存：无效 Key 一旦落盘会把原来的有效 Key 覆盖掉
    key = str((req or {}).get("key") or "").strip()
    try:
        data = _llm_chat(pid, model, [{"role": "user", "content": "回复：OK"}],
                         temperature=0.0, timeout=60, key_override=key)
        txt = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        used = (data.get("usage") or {}).get("total_tokens")
        return {"ok": True, "msg": "%s / %s 可用（%s tokens）%s"
                % (LLM_PROVIDERS[pid]["name"], model, used,
                   ("，回复：" + txt.strip()[:30]) if txt.strip() else "")}
    except Exception as e:
        return {"ok": False, "msg": str(e)}


@app.post("/api/agent/model")
def api_agent_model(req: dict):
    name = str((req or {}).get("model") or "")
    ok, err = _save_agent_model(name)
    if not ok:
        return {"ok": False, "msg": err}
    return {"ok": True, "model": name, "msg": "已切换到 " + AGENT_MODELS[name]["name"]}


@app.post("/api/agent/plan")
def api_agent_plan(req: PlanReq):
    """长视频导演：想法 → LLM 分段连续提示词计划（不写盘，供审核）"""
    import requests as _rq
    idea = (req.idea or "").strip()
    if not idea:
        return {"ok": False, "msg": "先写下你的想法（要拍什么）"}
    _mdl = req.model if req.model in AGENT_MODELS else _agent_model()
    _prov = AGENT_MODELS[_mdl]["provider"]
    if not _agent_key(_prov):
        return {"ok": False, "msg": "未配置 %s API Key（⚙ 设置 → 布欧 Agent）"
                % LLM_PROVIDERS[_prov]["name"]}
    total = max(20, min(600, int(req.total_sec or 80)))
    seg = int(req.seg_sec or 20)
    n_seg = max(1, round(total / float(seg)))
    acts_per = max(1, round(seg / 5.0))
    refs_txt = ""
    if req.refs_map:
        # 每段单独给清单，模型写 @图片N 时才有确定的对应关系
        lines = []
        ty_cn = {"character": "角色", "scene": "场景", "prop": "道具",
                 "block": "站位", "blocking": "站位", "other": "其他"}
        for g in sorted(req.refs_map.keys(), key=lambda x: int(str(x)) if str(x).isdigit() else 0):
            lst = [str(x) for x in (req.refs_map.get(g) or [])][:9]
            if not lst:
                continue
            parts = []
            for i, k in enumerate(lst):
                md = req.asset_meta.get(k) or {}
                nm = str(md.get("name") or "").strip()
                ty = ty_cn.get(str(md.get("type") or ""), "")
                tag = ("（%s%s）" % (nm, ("·" + ty) if ty else "")) if nm else ""
                parts.append("@图片%d = %s%s" % (i + 1, k, tag))
            lines.append("第 %s 段：%s" % (g, "、".join(parts)))
        if lines:
            refs_txt = ("\n\n各段参考图顺序（@图片N 必须严格按这个对应，不得跳号、不得新增）：\n"
                        + "\n".join(lines))
    if not refs_txt and req.refs:
        refs_txt = "\n\n可用参考图键（按此顺序对应 @图片N）：" + ", ".join(str(x) for x in req.refs[:12])
    user = ("【想法】\n" + idea +
            "\n\n【参数】总时长 %d 秒，每段 %d 秒 → %d 段，每段 %d 幕（每幕 5 秒）。" % (total, seg, n_seg, acts_per) +
            refs_txt +
            "\n\n请输出这 %d 段的完整计划 JSON。" % n_seg)
    try:
        _data = _llm_chat(AGENT_MODELS[_mdl]["provider"], _mdl,
                          [{"role": "system", "content": PLAN_SYSTEM},
                           {"role": "user", "content": user}],
                          temperature=0.45, timeout=300)
        txt = ((_data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        obj = _extract_json(txt)
        segs = obj.get("segments") if isinstance(obj, dict) else None
        if not segs:
            return {"ok": False, "msg": "模型没有返回分段计划（可能是限流，稍后重试）"}
        return {"ok": True, "segments": segs, "n_seg": n_seg, "acts_per": acts_per}
    except Exception as e:
        return {"ok": False, "msg": "调用失败：%s" % e}


class PlanApplyReq(BaseModel):
    segments: list = []


@app.post("/api/agent/plan/apply")
def api_agent_plan_apply(req: PlanApplyReq):
    """把审核后的分段计划写回分镜（按幕号更新 prompt/title/dialogue，保留 refs）"""
    _ensure_loaded()
    data = STATE["data"] or {}
    acts = data.get("acts") or []
    by = {int(a.get("no") or 0): a for a in acts}
    touched = 0
    for seg in (req.segments or []):
        for a in (seg.get("acts") or []):
            try:
                no = int(a.get("no"))
            except Exception:
                continue
            act = by.get(no)
            if not act:
                continue
            p = (a.get("prompt") or "").strip()
            if p:
                act["prompt"] = p
            ti = (a.get("title") or "").strip()
            if ti:
                act["title"] = ti
            dl = a.get("dialogue")
            if isinstance(dl, list):
                act["dialogue"] = [{"speaker": str(d.get("speaker") or ""),
                                    "text": str(d.get("text") or ""),
                                    "start": d.get("start") or ""}
                                   for d in dl if isinstance(d, dict) and (d.get("text") or "").strip()]
            touched += 1
    if not touched:
        return {"ok": False, "msg": "没有可写入的幕"}
    path = STATE.get("path") or ""
    try:
        if path.lower().endswith(".json"):
            _backup_json(path)
            _write_json(path, data)
    except Exception as e:
        return {"ok": False, "msg": "写盘失败：%s" % e}
    return {"ok": True, "msg": "已把计划写入 %d 幕（原分镜已备份）" % touched}


LLM_PROVIDERS = {
    "zhipu": {"name": "智谱 GLM", "base": "https://open.bigmodel.cn/api/paas/v4",
              "pid": "zhipu", "env": "ZHIPU_API_KEY"},
    "deepseek": {"name": "DeepSeek", "base": "https://api.deepseek.com",
                 "pid": "deepseek", "env": "DEEPSEEK_API_KEY"},
    # 本机 Strata（OpenAI 兼容 /v1/chat/completions）：端口 / Key / 模型名运行时从实例配置发现
    "strata": {"name": "本机 Strata", "base": "", "pid": "strata", "env": "STRATA_API_KEY",
               "local": True},
}

_STRATA_CACHE = {"ts": 0.0, "base": "", "key": "", "model": "", "err": ""}


def _strata_discover(force=False):
    """发现本机 Strata 推理服务（运行时默认 127.0.0.1:<动态端口>，带 api_key）。
    优先级：config/strata_llm.json 手动覆盖（base_url/api_key/model 可只写部分）
           → ~/.strata/data/native-instances/*.json（按 mtime 新→旧，逐个 /v1/models 探活）。"""
    import glob as _g
    now = time.time()
    if not force and _STRATA_CACHE["ts"] and now - _STRATA_CACHE["ts"] < 10:
        return _STRATA_CACHE
    base = key = model = ""
    err = ""
    try:
        cf = os.path.join(HERE, "config", "strata_llm.json")
        if os.path.isfile(cf):
            c = json.load(open(cf, encoding="utf-8")) or {}
            base = str(c.get("base_url") or "").strip()
            key = str(c.get("api_key") or "").strip()
            model = str(c.get("model") or "").strip()
    except Exception as e:
        err = str(e)
    found = None
    cand = None   # 即使接口没在跑，也记住最新实例配置里的 Key/模型名（停着也显示「已配置」）
    try:
        import requests as _rq
        inst_dir = os.path.expanduser(os.path.join("~", ".strata", "data", "native-instances"))
        files = []
        try:
            files = sorted(_g.glob(os.path.join(inst_dir, "*.json")),
                           key=lambda p: os.path.getmtime(p), reverse=True)
        except Exception:
            files = []
        for fp in files:
            try:
                c = json.load(open(fp, encoding="utf-8"))
            except Exception:
                continue
            port = c.get("port")
            ck = str(c.get("api_key") or "")
            if not port or not ck:
                continue
            cb = str(c.get("base_url") or "").strip() or ("http://127.0.0.1:%d/v1" % int(port))
            cm = str(c.get("model_name") or "")
            if not cand:
                cand = (cb, ck, cm)
            try:
                r = _rq.get(cb.rstrip("/") + "/models",
                            headers={"Authorization": "Bearer " + ck}, timeout=1.5)
                if r.status_code == 200:
                    found = (cb, ck, cm)
                    break
            except Exception:
                continue
    except Exception as e:
        err = err or str(e)
    if found:
        base = base or found[0]
        key = key or found[1]
        model = model or found[2]
    elif cand:
        key = key or cand[1]
        model = model or cand[2]
    _STRATA_CACHE.update(ts=now, base=base.rstrip("/"), key=key, model=model, err=err)
    return _STRATA_CACHE


def _strata_refresh():
    return _strata_discover(force=True)


AGENT_MODELS = {
    "glm-4-flash": {"name": "GLM-4-Flash", "tag": "快 · 便宜", "provider": "zhipu",
                    "desc": "默认档，改写速度最快，适合批量过稿"},
    "glm-4-air":   {"name": "GLM-4-Air", "tag": "均衡", "provider": "zhipu",
                    "desc": "速度与质量折中，长段落更稳"},
    "glm-4-plus":  {"name": "GLM-4-Plus", "tag": "质量最好", "provider": "zhipu",
                    "desc": "文戏细节和动作连贯性最好，慢一些也贵一些"},
    "deepseek-flash": {"name": "DeepSeek Flash", "tag": "最新 · 最便宜", "provider": "deepseek",
                       "desc": "即 DeepSeek-V4.1-Flash-1017（2026-10-17），1M 上下文，支持图像输入；改写任务首选"},
    "deepseek-v4-pro": {"name": "DeepSeek V4 Pro", "tag": "质量最高 · 贵", "provider": "deepseek",
                        "desc": "V4 Pro，能力比 Flash 强但不支持图像输入，价格约 7 倍"},
    "deepseek-reasoner": {"name": "DeepSeek Reasoner", "tag": "推理最强 · 慢", "provider": "deepseek",
                          "desc": "R1 系，先思考再答，复杂逻辑更好；不支持 temperature，慢一倍"},
    "qwen4-local": {"name": "本机 Qwen4-35B", "tag": "本地 · 离线 · 免Key", "provider": "strata",
                    "desc": "本机 Strata 上的 Qwen4-35B-A3B（IQ4_XS，131k 上下文，支持看图）；"
                            "不联网、不花钱，速度约 25–35 字/秒，比云端慢"},
}


def _agent_key(provider="zhipu"):
    """按 provider 取 Key：先 provider_keys 存储，再环境变量；本机 Strata 自动读实例 Key。"""
    p = LLM_PROVIDERS.get(provider) or LLM_PROVIDERS["zhipu"]
    k = ""
    try:
        import core.provider_keys as pk
        k = pk.get_key(p["pid"], p["env"]) or ""
    except Exception:
        k = ""
    if not k and provider == "strata":
        k = _strata_discover().get("key") or ""
    return k


def _agent_key_state(provider="zhipu"):
    p = LLM_PROVIDERS.get(provider) or LLM_PROVIDERS["zhipu"]
    k, src = "", ""
    try:
        import core.provider_keys as pk
        k = pk.get_key(p["pid"], p["env"]) or ""
        src = pk.key_source(p["pid"], p["env"]) if hasattr(pk, "key_source") else ""
    except Exception:
        k, src = "", ""
    if not k and provider == "strata":
        sc = _strata_discover()
        k = sc.get("key") or ""
        if k and not sc.get("base"):
            src = "已停止（用时自动启）"
        elif k:
            src = "本机 Strata 自动读取"
        else:
            src = "未连上本机 Strata" + (("：" + sc["err"]) if sc.get("err") else "")
    return k, (src or ("已配置" if k else ""))


def _save_agent_key(provider, key):
    p = LLM_PROVIDERS.get(provider) or LLM_PROVIDERS["zhipu"]
    try:
        import core.provider_keys as pk
        pk.set_key(p["pid"], key)
        return True, ""
    except Exception as e:
        return False, str(e)


def _llm_chat(provider, model, messages, temperature=0.3, timeout=150, key_override="", extra_body=None):
    """统一的 OpenAI 兼容 chat 调用。智谱 / DeepSeek / 本机 Strata 都是这个协议，只有 base 与 Key 不同。
    本机 Strata 走 local_power：没启动就自动拉起来，用完空闲 idle_sec 后自动关。"""
    import requests as _rq
    _lp = None
    if provider == "strata":
        from core import local_power as _lp
        ok, why = _lp.acquire_strata()
        if not ok:
            raise RuntimeError("本机 Strata 不可用：%s" % why)
    try:
        if provider == "strata":
            sc = _strata_discover(force=True)
            if not sc.get("base"):
                raise RuntimeError("本机 Strata 已启动但接口未就绪：" + (sc.get("err") or "探测不到 /v1/models"))
            p = {"name": "本机 Strata", "base": sc["base"]}
            key = (key_override or "").strip() or _agent_key("strata")
            body_model = sc.get("model") or model
            timeout = max(int(timeout or 0), 900)   # 本地模型慢，单次给足 15 分钟
        else:
            p = LLM_PROVIDERS.get(provider) or LLM_PROVIDERS["zhipu"]
            key = (key_override or "").strip() or _agent_key(provider)
            if not key:
                raise RuntimeError("未配置 %s API Key（⚙ 设置 → 布欧 Agent 里填）" % p["name"])
            body_model = model
        no_temp = (provider == "deepseek" and model.endswith("reasoner"))
        if no_temp:
            # R1 系不接收 temperature；system 也合并进 user，避免被拒
            sys_txt = ""
            merged = []
            for m in messages:
                if m.get("role") == "system":
                    sys_txt += (m.get("content") or "") + "\n\n"
                else:
                    merged.append(dict(m))
            if sys_txt:
                if merged and merged[0].get("role") == "user":
                    merged[0]["content"] = sys_txt + (merged[0].get("content") or "")
                else:
                    merged.insert(0, {"role": "user", "content": sys_txt.strip()})
            messages = merged
        body = {"model": body_model, "messages": messages}
        if not no_temp:
            body["temperature"] = temperature
        if isinstance(extra_body, dict):
            body.update(extra_body)
        hdrs = {"Content-Type": "application/json"}
        if key:
            hdrs["Authorization"] = "Bearer " + key
        r = _rq.post(p["base"].rstrip("/") + "/chat/completions",
                     headers=hdrs, json=body, timeout=timeout)
        if r.status_code != 200:
            raise RuntimeError("%s 返回 %s：%s" % (p["name"], r.status_code, (r.text or "")[:160]))
        return r.json()
    finally:
        if _lp is not None:
            try:
                _lp.release_strata()
            except Exception:
                pass

def _agent_model():
    try:
        m = (_gen_settings() or {}).get("agent_model") or ""
    except Exception:
        m = ""
    # 2026-10-17 起官方把 deepseek-chat / deepseek-v4-flash 都并到 deepseek-flash
    if m in ("deepseek-chat", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"):
        m = "deepseek-flash"
    return m if m in AGENT_MODELS else "glm-4-flash"


def _save_agent_model(name):
    if name not in AGENT_MODELS:
        return False, "未知模型档位"
    s = _gen_settings()
    s["agent_model"] = name
    try:
        os.makedirs(os.path.dirname(GEN_SETTINGS_PATH), exist_ok=True)
        with open(GEN_SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=1)
    except Exception as e:
        return False, str(e)
    return True, ""


@app.get("/api/agent/info")
def api_agent_info():
    cur = _agent_model()
    cur_prov = AGENT_MODELS[cur]["provider"]
    k, src = _agent_key_state(cur_prov)
    provs = {}
    for pid, pv in LLM_PROVIDERS.items():
        kk, ss = _agent_key_state(pid)
        provs[pid] = {"name": pv["name"], "has_key": bool(kk),
                      "masked": ("本机免Key，已连接" if pid == "strata" else
                                 ((kk[:4] + "****" + kk[-4:]) if len(kk) > 12 else ("" if not kk else "已填"))),
                      "source": ss}
    return {"ok": True, "configured": bool(k), "provider": LLM_PROVIDERS[cur_prov]["name"],
            "model": cur, "masked": provs[cur_prov]["masked"], "source": src,
            "providers": provs,
            "models": [{"id": key, "name": v["name"], "tag": v["tag"], "desc": v["desc"],
                        "provider": v["provider"]}
                       for key, v in AGENT_MODELS.items()]}


ZH_FIELDS_SYSTEM = """你是短剧分镜改写助手。输入是一段分镜提示词（可能英文），你要提取并改写它。
只输出一个 JSON 对象，不要 Markdown、不要解释、不要代码块围栏。JSON 的键固定为：
{
  "summary": "一句话：谁在哪做了什么，结果如何",
  "scene": "只写地点与可见环境细节，一句话",
  "blocking": "两人/物的左右站位、距离、镜头景别、可验证的物理细节，一句话",
  "beats": ["0-1.5 秒发生什么", "1.5-3.2 秒发生什么", "3.2-5 秒发生什么"],
  "sound": "环境音与物理声，一句话"
}
要求：全中文；不要中英混排（角色名与专有名词除外）；不要出现 <...> 占位符；不要写时间码前缀；
人物姓名必须与输入完全一致，不得改写成同音字或近义名；
beats 里不要写引号台词或对白，只写动作与画面；台词由程序另行拼接；
不要写台词（台词由程序另行拼接）；不要出现“禁止项”这类模板提示词。"""


def _extract_json(txt):
    t = (txt or "").strip().strip("`")
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        return json.loads(t[i:j + 1])
    except Exception:
        return None


def _zh_fields(prompt, model, ins="", names=None):
    import requests as _rq
    extra = ""
    if names:
        extra = "\n\n本幕人物名（必须逐字使用，不得改写）：" + "、".join(names)
    prov = (AGENT_MODELS.get(model) or {}).get("provider") or "zhipu"
    data = _llm_chat(prov, model,
                     [{"role": "system", "content": ZH_FIELDS_SYSTEM},
                      {"role": "user", "content": "分镜原文：\n" + prompt +
                       ("\n\n额外要求：" + ins if ins else "") + extra}],
                     temperature=0.3, timeout=150)
    txt = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    obj = _extract_json(txt)
    if not isinstance(obj, dict):
        raise RuntimeError("模型没有返回可解析的 JSON")
    return obj, (data.get("usage") or {}).get("total_tokens")


ROLE_CN = {"character": "人物", "scene": "场景", "prop": "道具", "blocking": "构图站位", "other": "参考"}


def _clean_note(note):
    s = str(note or "").strip()
    s = re.sub(r"[_＿].*$", "", s).strip()
    return s or str(note or "").strip()


def _char_names(act):
    out = []
    for m in (act.get("refs_meta") or []):
        if m.get("role") == "character":
            nm = _clean_note(m.get("note"))
            if nm and nm not in out:
                out.append(nm)
    return out


def _speaker_name(spk, act):
    s = str(spk or "").strip()
    m = re.match(r"^<Subject\s*(\d+)>$", s)
    if m:
        chars = _char_names(act)
        i = int(m.group(1)) - 1
        if 0 <= i < len(chars):
            return chars[i]
    return s or "角色"


def _strip_tc(s):
    return re.sub(r"^\s*\d+(?:\.\d+)?\s*[-–~至]\s*\d+(?:\.\d+)?\s*秒?\s*[：:]\s*", "", str(s or "")).strip()


def _fix_names(text, names):
    """模型常把同音字写错（苏挽清→苏晚晴），按姓氏把变体纠回来"""
    for nm in names:
        if not nm or len(nm) < 2 or nm in text:
            continue
        sur = nm[0]
        for bad in set(re.findall(sur + r"[\u4e00-\u9fff]{1,2}", text)):
            if bad != nm and len(bad) <= len(nm) + 1:
                text = text.replace(bad, nm)
    return text


def _char_glossary():
    """全片角色中文名（来自各幕 refs_meta 的 character 槽位），用于纠正同音错字"""
    out = []
    for a in ((STATE.get("data") or {}).get("acts") or []):
        for m in (a.get("refs_meta") or []):
            if m.get("role") != "character":
                continue
            nm = _clean_note(m.get("note"))
            if nm and re.search(r"[\u4e00-\u9fff]", nm) and nm not in out:
                out.append(nm)
    return out


def _refs_lines(act):
    meta = act.get("refs_meta") or []
    lines = []
    for i, m in enumerate(meta):
        k = str(m.get("key") or "")
        note = str(m.get("note") or k)
        if "需补" in k or "需补" in note or "尾帧" in note or "上段" in note:
            continue  # 占位/尾帧槽位不写进提示词
        role = ROLE_CN.get(m.get("role"), "参考")
        if m.get("role") == "blocking":
            lines.append("@图片%d 只作构图与站位参考，剪影与色块绝不入镜" % (i + 1))
        else:
            lines.append("@图片%d 锁定%s：%s" % (i + 1, role, _clean_note(note)))
    return "；".join(lines) + "。" if lines else "按参考图锁定人物与场景，剪影不作场景内容。"


def _retention_lines(act):
    """保留范围（对应官方 Ref2VA 的 retention_analysis）。

    官方六段里的第三段，治「参考图抢镜」：用正向声明「保留什么、唯独不带走什么」
    代替「不要沿用背景」这类否定句（否定句压不住，ACT-110 实测被抢）。
    四级标记：fully_preserved / partially_preserved / attribute_transfer / weak_reference
    """
    meta = act.get("refs_meta") or []
    lines = []
    for i, m in enumerate(meta):
        k = str(m.get("key") or "")
        note = str(m.get("note") or k)
        if "需补" in k or "需补" in note or "尾帧" in note or "上段" in note:
            continue
        role = str(m.get("role") or "")
        if role == "blocking":
            _bn = _clean_note(note) or "站位与动作"
            lines.append("@图片%d 只保留%s的站位/动作/机位关系，原背景、光线与画面细节一律不带入（weak_reference）" % (i + 1, _bn))
        else:
            lines.append("@图片%d 完整保留%s（fully_preserved）" % (i + 1, _clean_note(note)))
    return "；".join(lines) + "。" if lines else ""


def _compose_zh(act, f):
    g = _gint(act.get("group"), 1)
    idx = (int(act.get("no") or 1) - 1) % 4
    label = ["起", "承", "转", "合"][idx]
    title = (act.get("title") or "").strip() or "未命名"
    beats = [_strip_tc(x) for x in (f.get("beats") or []) if str(x).strip()][:3]
    while len(beats) < 3:
        beats.append("延续上一拍的动作，保持同一空间关系。")
    dl = [d for d in (act.get("dialogue") or []) if (d.get("text") if isinstance(d, dict) else d)]
    if dl:
        d = dl[0]
        spk = _speaker_name((d.get("speaker") if isinstance(d, dict) else ""), act)
        txt = (d.get("text") if isinstance(d, dict) else str(d)).strip()
        dlg = "台词（中文，%s）：\n%s：「%s」" % (spk, spk, txt)
    else:
        dlg = "台词：本幕无台词，只有环境声。"
    out = (
        "【组%02d·第%d/4幕·%s】%s\n\n"
        "一句话总述：%s\n\n"
        "场景：%s\n\n"
        "参考图用法：%s\n\n"
        "保留范围：%s\n\n"
        "连续性与空间关系：%s\n\n"
        "动作节拍：\n0–1.5秒：%s\n1.5–3.2秒：%s\n3.2–5秒：%s\n\n"
        "%s\n\n"
        "声音：%s"
    ) % (g, idx + 1, label, title,
         str(f.get("summary") or "").strip()[:90],
         str(f.get("scene") or "").strip(),
         _refs_lines(act),
         _retention_lines(act),
         str(f.get("blocking") or "").strip(),
         beats[0], beats[1], beats[2],
         dlg,
         str(f.get("sound") or "环境音与物理声，除台词外无人说话").strip())
    return _fix_names(out, _char_names(act) + [n for n in _char_glossary() if n not in _char_names(act)])


def _zh_rewrite_act(act, model, ins=""):
    f, tok = _zh_fields(act.get("prompt") or "", model, ins, _char_names(act))
    return _compose_zh(act, f), tok


def _agent_rewrite_text(prompt, ins, model="glm-4-flash", lang="zh"):
    """调一次 GLM，返回 (改写后正文, tokens)；失败抛 RuntimeError"""
    import requests as _rq
    if lang == "keep":
        lang = "zh" if zh_ratio(prompt) >= 0.15 else "en"
    system = AGENT_SYSTEM_ZH if lang == "zh" else AGENT_SYSTEM
    if lang == "zh":
        user = ("把下面这段分镜改写成中文六段，只输出改写后的提示词，不要回显原文、不要加说明：\n\n"
                + prompt + ("\n\n额外要求：" + ins if ins else ""))
    else:
        user = "【当前提示词】\n" + prompt + "\n\n【改写要求】\n" + ins
    prov = (AGENT_MODELS.get(model) or {}).get("provider") or "zhipu"
    data = _llm_chat(prov, model,
                     [{"role": "system", "content": system},
                      {"role": "user", "content": user}],
                     temperature=0.25, timeout=150)
    after = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    after = after.strip().strip("`").strip()
    # 有些模型会把输入原样回显一遍，截断到第一个分节标记之前
    for marker in ("【改写要求】", "【当前提示词】"):
        if marker in after:
            after = after.split(marker)[0].strip()
    if not after:
        raise RuntimeError("模型没有返回内容")
    return after, (data.get("usage") or {}).get("total_tokens")


@app.post("/api/agent/rewrite")
def api_agent_rewrite(req: AgentReq):
    try:
        no = int(str(req.act).split("-")[-1])
    except Exception:
        return {"ok": False, "msg": "幕标签不合法"}
    act = _find_act(no)
    if not act:
        return {"ok": False, "msg": "找不到这一幕"}
    prompt = (act.get("prompt") or "").strip()
    if not prompt:
        return {"ok": False, "msg": "这一幕没有提示词，先在编辑抽屉里补全"}
    ins = (req.instruction or "").strip()
    if not ins:
        if (req.lang or "zh") != "zh":
            return {"ok": False, "msg": "请先写一句修改要求"}
        ins = "保持信息不变，整段改写成中文六段"
    model = req.model if req.model in AGENT_MODELS else _agent_model()
    try:
        if (req.lang or "zh") == "zh":
            after, tokens = _zh_rewrite_act(act, model, ins)
        else:
            after, tokens = _agent_rewrite_text(prompt, ins, model, req.lang or "keep")
        return {"ok": True, "act": "ACT-%02d" % no, "before": prompt, "after": after,
                "model": model, "tokens": tokens}
    except Exception as e:
        return {"ok": False, "msg": str(e)}


# ---- 批量改写（后台跑，前端轮询） ----
AGENT_BATCH = {"running": False, "done": 0, "total": 0, "log": [], "errors": [], "started": 0}


def _batch_worker(labels, ins, model, lang, only_english):
    if lang == "keep":
        lang = "zh"
    AGENT_BATCH.update({"running": True, "done": 0, "total": len(labels),
                        "log": [], "errors": [], "started": time.time()})
    data = STATE["data"] or {}
    acts = data.get("acts") or []
    by = {("ACT-%02d" % int(a.get("no") or 0)): a for a in acts}
    changed = 0
    for lb in labels:
        a = by.get(lb)
        if not a:
            AGENT_BATCH["errors"].append("%s 不存在" % lb)
            AGENT_BATCH["done"] += 1
            continue
        p = (a.get("prompt") or "").strip()
        if not p:
            AGENT_BATCH["errors"].append("%s 提示词为空" % lb)
            AGENT_BATCH["done"] += 1
            continue
        if only_english and lang == "zh" and zh_ratio(p) >= 0.15:
            AGENT_BATCH["log"].append("%s 已是中文，跳过" % lb)
            AGENT_BATCH["done"] += 1
            continue
        try:
            if lang == "zh":
                after, _tok = _zh_rewrite_act(a, model, ins)
            else:
                after, _tok = _agent_rewrite_text(p, ins, model, lang)
            a["prompt"] = after
            changed += 1
            AGENT_BATCH["log"].append("%s ✅ %d→%d 字" % (lb, len(p), len(after)))
        except Exception as e:
            AGENT_BATCH["errors"].append("%s %s" % (lb, str(e)[:120]))
        AGENT_BATCH["done"] += 1

    if changed:
        path = STATE.get("path") or ""
        try:
            if path.lower().endswith(".json"):
                _backup_json(path)
                _write_json(path, data)
                AGENT_BATCH["log"].append("💾 已写回（%d 幕）" % changed)
        except Exception as e:
            AGENT_BATCH["errors"].append("写回失败：%s" % e)
    AGENT_BATCH["running"] = False


@app.post("/api/agent/rewrite_batch")
def api_agent_rewrite_batch(req: AgentBatchReq):
    if AGENT_BATCH.get("running"):
        return {"ok": False, "msg": "上一批还没跑完"}
    _ensure_loaded()
    data = STATE["data"] or {}
    acts = data.get("acts") or []
    if not acts:
        return {"ok": False, "msg": "没有已加载的分镜"}
    if req.acts:
        labels = [str(x) for x in req.acts]
    else:
        cur = acts[0].get("group")
        labels = ["ACT-%02d" % int(a["no"]) for a in acts if a.get("group") == cur]
    if len(labels) > 40:
        return {"ok": False, "msg": "一批最多 40 幕，当前 %d" % len(labels)}
    ins = (req.instruction or "").strip() or \
        ("保持全部信息不变，改写成中文提示词：六段结构（一句话总述/场景/参考图用法/保留范围/连续性与空间关系/动作节拍/台词与声音），3 拍带秒数，台词保留中文原文并写进正文。"
         "保留范围对应官方 retention_analysis：每张参考图写清保留什么、唯独不带走什么（fully_preserved 逐项列服装/发型/五官；weak_reference 写清不带入的原背景/布局/杂物），不许用否定句代替。")
    model = req.model if req.model in AGENT_MODELS else _agent_model()
    import threading as _th
    _th.Thread(target=_batch_worker, args=(labels, ins, model, req.lang or "zh", req.only_english),
               daemon=True).start()
    return {"ok": True, "msg": "已开始，共 %d 幕" % len(labels), "acts": labels}


@app.get("/api/agent/batch/status")
def api_agent_batch_status():
    return dict(AGENT_BATCH)


class StoryboardGenReq(BaseModel):
    novel: str = ""
    ep: str = "99"
    acts: int = 4
    style: str = "真人写实"
    out_dir: str = ""
    max_tokens: int = 16000


_LOCAL_GEN_LOCK = threading.Lock()


@app.post("/api/agent/storyboard_gen")
def api_agent_storyboard_gen(req: StoryboardGenReq):
    """本机 LLM 试生成分镜包（草稿）：小说片段 → 分镜圣经 JSON + 占位图 → 自动跑校验。"""
    if not (req.novel or "").strip():
        return {"ok": False, "msg": "先粘贴一段小说原文"}
    if not _LOCAL_GEN_LOCK.acquire(blocking=False):
        return {"ok": False, "msg": "已有本机试生成任务在跑（本机模型同一时间只处理一个请求）"}
    try:
        from core import local_storyboard as _ls
        rep = _ls.generate(req.novel, ep=str(req.ep or "99"), n_acts=req.acts,
                           style=(req.style or "真人写实"),
                           out_dir=(req.out_dir or "").strip() or None,
                           max_tokens=int(req.max_tokens or 16000))
        return rep
    except Exception as e:
        return {"ok": False, "msg": "生成失败：%s" % e}
    finally:
        _LOCAL_GEN_LOCK.release()


# ---------------- 小说 → 分镜包（五层管线，任务模式） ----------------
class NovelGenReq(BaseModel):
    novel: str = ""
    ep: str = "99"
    acts: int = 4
    style: str = "真人写实"
    llm: str = "qwen4-local"
    out_dir: str = ""
    resume: bool = False
    prev_dir: str = ""


class NovelCancelReq(BaseModel):
    job_id: str = ""


def _novel_chat_adapter(model_alias):
    """把工作台 _llm_chat 包装成管线要的 chat_fn(messages, temperature, max_tokens, reasoning_budget)。"""
    def _chat(messages, temperature=0.4, max_tokens=16000, reasoning_budget=1200, **kw):
        mdl = model_alias if model_alias in AGENT_MODELS else "qwen4-local"
        prov = AGENT_MODELS[mdl]["provider"]
        extra = {"reasoning_budget_tokens": int(reasoning_budget)} if prov == "strata" else None
        data = _llm_chat(prov, mdl, messages, temperature=temperature, timeout=1800, extra_body=extra)
        ch = (data.get("choices") or [{}])[0]
        msg = ch.get("message") or {}
        return {"content": msg.get("content") or "", "usage": data.get("usage") or {},
                "finish_reason": ch.get("finish_reason") or ""}
    return _chat


@app.post("/api/novel/gen")
def api_novel_gen(req: NovelGenReq):
    """启动「小说 → 分镜包」生成任务（后台线程，进度看 /api/novel/gen/status）。"""
    from core import novel_pipeline as nvp
    if not (req.novel or "").strip():
        return {"ok": False, "msg": "先粘贴或导入小说原文"}
    ep = str(req.ep or "99").strip() or "99"
    try:
        acts = max(1, min(int(req.acts or 4), 200))
    except Exception:
        acts = 4
    llm = req.llm if req.llm in AGENT_MODELS else "qwen4-local"
    if llm == "qwen4-local":
        sc = _strata_discover()
        if not sc.get("base"):
            try:
                from core import local_power as _lp
                _ok, _why = _lp.ensure_strata()
                if not _ok:
                    return {"ok": False, "msg": "连不上本机 Strata：%s（或改用云端档位）" % _why}
            except Exception as e:
                return {"ok": False, "msg": "自动启动本机 Strata 失败：%s" % e}
            sc = _strata_discover(force=True)
        if not sc.get("base"):
            return {"ok": False, "msg": "本机 Strata 已启动但接口未就绪，稍后重试"}
    out_dir = (req.out_dir or "").strip()
    if not out_dir:
        base = os.path.join(WORKSPACE, "_gen")
        cand = os.path.join(base, "EP%s_%d幕%d秒" % (ep, acts, acts * 5))
        if os.path.isdir(cand) and not req.resume:
            k = 2
            while os.path.isdir(cand + "_%02d" % k):
                k += 1
            cand = cand + "_%02d" % k
        out_dir = cand
    try:
        os.makedirs(out_dir, exist_ok=True)
    except Exception as e:
        return {"ok": False, "msg": "创建输出目录失败：%s" % e}
    prev_dir = (req.prev_dir or "").strip()
    if prev_dir and not os.path.isdir(prev_dir):
        return {"ok": False, "msg": "上一集目录不存在：%s" % prev_dir}
    if prev_dir and os.path.abspath(prev_dir) == os.path.abspath(out_dir):
        return {"ok": False, "msg": "上一集目录不能和本集输出目录相同"}
    params = {"novel": req.novel, "ep": ep, "n_acts": acts, "style": (req.style or "真人写实"),
              "llm": llm, "resume": bool(req.resume), "prev_dir": prev_dir}
    job, err = nvp.start_job(params, out_dir, _novel_chat_adapter(llm))
    if not job:
        return {"ok": False, "msg": err}
    return {"ok": True, "job": job, "msg": "已开始：%s" % out_dir}


def _last_novel_state():
    """重启后内存任务丢失时，从 _gen/ 里找最近一次任务的落盘状态，界面仍能显示结果并载入。"""
    base = os.path.join(WORKSPACE, "_gen")
    if not os.path.isdir(base):
        return None
    best = None
    for n in os.listdir(base):
        fp = os.path.join(base, n, "_gen_state.json")
        if os.path.isfile(fp):
            try:
                mt = os.path.getmtime(fp)
            except Exception:
                continue
            if not best or mt > best[0]:
                best = (mt, fp)
    if not best:
        return None
    try:
        return json.load(open(best[1], encoding="utf-8"))
    except Exception:
        return None


@app.get("/api/novel/gen/status")
def api_novel_gen_status(job: str = ""):
    from core import novel_pipeline as nvp
    j = nvp.get_job(job)
    if not j:
        j = None if job else _last_novel_state()
        if j and j.get("status") == "running":
            j["status"] = "done"   # 进程重启过：旧 running 已无效，按上次落盘结果展示
            j["stage_label"] = "上次结果（进程已重启）"
    if not j:
        return {"ok": False, "msg": "没有生成任务", "job": None}
    return {"ok": True, "job": j, "from_disk": job == ""}


@app.post("/api/novel/gen/cancel")
def api_novel_gen_cancel(req: NovelCancelReq):
    from core import novel_pipeline as nvp
    ok, msg = nvp.cancel_job(req.job_id)
    return {"ok": ok, "msg": msg}


# ---------------- 本机模型自动启停（Strata / ComfyUI） ----------------
class PowerStopReq(BaseModel):
    target: str = "strata"   # strata | comfy | all


@app.get("/api/power/status")
def api_power_status():
    from core import local_power as _lp
    st = {"ok": True, "strata": _lp.strata_status(), "comfy": _lp.comfy_status(), "log": _lp.log_tail(16)}
    return st


@app.get("/api/power/speed")
def api_power_speed():
    """轻量接口：只读 Strata runtime 日志末尾的实时 tok/s，供工坊状态条每 2.5s 轮询。"""
    from core import local_power as _lp
    return {"ok": True, "speed": _lp.strata_speed(), "inflight": _lp.strata_inflight()}


@app.post("/api/power/settings")
def api_power_settings(req: dict):
    from core import local_power as _lp
    cfg = _lp.save_cfg(req if isinstance(req, dict) else {})
    return {"ok": True, "config": cfg, "msg": "已保存本机模型启停设置"}


@app.post("/api/power/stop")
def api_power_stop(req: PowerStopReq):
    from core import local_power as _lp
    t = str(req.target or "strata").lower()
    msgs = []
    ok_all = True
    if t in ("strata", "all"):
        ok, msg = _lp.stop_strata("手动停止")
        msgs.append("Strata：" + msg)
        ok_all = ok_all and ok
    if t in ("comfy", "all"):
        ok, msg = _lp.stop_comfy("手动停止")
        msgs.append("ComfyUI：" + msg)
        ok_all = ok_all and ok
    return {"ok": ok_all, "msg": "；".join(msgs)}


@app.post("/api/power/start")
def api_power_start(req: PowerStopReq):
    from core import local_power as _lp
    t = str(req.target or "strata").lower()
    msgs = []
    ok_all = True
    if t in ("strata", "all"):
        ok, msg = _lp.ensure_strata()
        msgs.append("Strata：" + msg)
        ok_all = ok_all and ok
    if t in ("comfy", "all"):
        ok, msg = _lp.ensure_comfy()
        msgs.append("ComfyUI：" + msg)
        ok_all = ok_all and ok
    return {"ok": ok_all, "msg": "；".join(msgs)}


# ---------------- 文件上传（不依赖 multipart） ----------------
UPLOAD_ROOT = os.path.join(HERE, "uploads")


def _safe_rel(name):
    """把浏览器给的文件名/相对路径清洗成安全的相对路径"""
    parts = []
    for seg in str(name).replace("\\", "/").split("/"):
        seg = seg.strip()
        if not seg or seg in (".", ".."):
            continue
        seg = re.sub(r'[<>:"|?*]', "_", seg)
        parts.append(seg)
    return "/".join(parts[-8:]) or "unnamed.bin"


@app.post("/api/upload")
async def api_upload(request: Request, name: str = "", batch: str = ""):
    raw = await request.body()
    if not raw:
        return {"ok": False, "msg": "空文件"}
    if len(raw) > 800 * 1024 * 1024:
        return {"ok": False, "msg": "单文件超过 800MB"}
    rel = _safe_rel(name or "unnamed.bin")
    b = re.sub(r'[^0-9A-Za-z_\-]', "", batch or "") or time.strftime("%Y%m%d_%H%M%S")
    root = os.path.join(UPLOAD_ROOT, b)
    dst = os.path.join(root, rel.replace("/", os.sep))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "wb") as f:
        f.write(raw)
    return {"ok": True, "path": dst, "root": root, "name": rel, "size": len(raw)}


@app.get("/api/uploads")
def api_uploads(batch: str = ""):
    root = os.path.join(UPLOAD_ROOT, batch) if batch else UPLOAD_ROOT
    items = []
    if os.path.isdir(root):
        for dp, _, names in os.walk(root):
            for n in names:
                fp = os.path.join(dp, n)
                items.append({"name": os.path.relpath(fp, root).replace("\\", "/"),
                              "size": os.path.getsize(fp)})
    return {"root": root, "items": items[:2000], "count": len(items)}


# ---------------- 干跑自检（不渲染） ----------------
class DryReq(BaseModel):
    acts: list = []


DRYRUN = os.path.join(HERE, "dryrun.py")


@app.post("/api/dryrun")
def api_dryrun(req: DryReq):
    acts = [str(x).upper() for x in (req.acts or []) if str(x).strip()]
    if not acts:
        _ensure_loaded()
        acts = ["ACT-%02d" % (i + 1) for i in
                range(min(4, len((STATE.get("data") or {}).get("acts") or [])))]
    try:
        r = subprocess.run([sys.executable, DRYRUN, "--acts", ",".join(acts)],
                           capture_output=True, text=True, timeout=300, cwd=HERE)
        out = (r.stdout or "").strip()
        i, j = out.find("{"), out.rfind("}")
        if i < 0 or j <= i:
            return {"ok": False, "msg": "自检无输出", "stderr": (r.stderr or "")[-800:]}
        rep = json.loads(out[i:j + 1])
        return rep
    except subprocess.TimeoutExpired:
        return {"ok": False, "msg": "自检超时（>300s）"}
    except Exception as e:
        return {"ok": False, "msg": "自检失败：%s" % e}


# ---------------- 批量生产队列 ----------------
class QueueReq(BaseModel):
    acts: list = []            # 要渲的幕标签（按顺序）
    force: bool = False        # 强制重渲（清断点）
    auto_export: bool = False  # 渲完自动拼接合集


@app.post("/api/queue/start")
def api_queue_start(req: QueueReq):
    if RENDER["running"]:
        return {"ok": False, "msg": "已有渲染任务在进行"}
    if not HAS_UI:
        return {"ok": False, "msg": "渲染模块不可用"}
    _ensure_loaded()
    labels = []
    for x in req.acts:
        s2 = str(x).upper().strip()
        if not s2.startswith("ACT-"):
            try:
                s2 = "ACT-%02d" % int(s2)
            except Exception:
                continue
        if s2 not in labels:
            labels.append(s2)
    if not labels:
        return {"ok": False, "msg": "队列为空，没有可渲染的幕"}
    QUEUE["auto_export"] = bool(req.auto_export)
    QUEUE["labels"] = labels
    QUEUE["started_at"] = time.time()
    t = threading.Thread(target=_render_worker,
                         args=(RenderReq(acts=labels, force=req.force),), daemon=True)
    t.start()
    return {"ok": True, "msg": "批量任务已启动：%d 幕%s" % (len(labels), "（含强制重渲）" if req.force else ""),
            "total": len(labels), "auto_export": QUEUE["auto_export"]}


# ---------------- 整集导出 ----------------
EXPORT = {"running": False, "output": None, "error": None, "messages": [], "started": 0,
          "total": 0, "done": 0}


class ExportReq(BaseModel):
    acts: list = []          # 指定幕标签；空=全部有片的幕
    only_good: bool = False  # 只导出标记为合格的


def _export_worker(req: ExportReq, pairs):
    EXPORT["running"] = True
    EXPORT["error"] = None
    EXPORT["output"] = None
    EXPORT["messages"] = []
    EXPORT["started"] = time.time()
    EXPORT["total"] = len(pairs)
    EXPORT["done"] = 0
    try:
        paths = [pth for _, pth in pairs]
        names = [lb for lb, _ in pairs]
        EXPORT["messages"].append("📦 开始拼接 %d 幕…" % len(paths))
        ok, out, msg = vm.merge_videos_clips(
            paths, act_names=names, timeout=1800,
            log=lambda m: EXPORT["messages"].append(str(m)[:300]),
            output_dir=_out_dir())
        if not ok:
            raise RuntimeError(msg or "拼接失败")
        # 以剧集名命名合集，便于分发
        try:
            base = os.path.splitext(STATE.get("name") or "成片")[0]
            nice = os.path.join(_out_dir(), "%s_合集_%s.mp4" % (base, time.strftime("%Y%m%d_%H%M%S")))
            if os.path.abspath(out) != os.path.abspath(nice):
                os.replace(out, nice)
                out = nice
        except Exception:
            pass
        EXPORT["output"] = out
        EXPORT["done"] = len(paths)
        EXPORT["messages"].append("✅ " + str(msg))
        # 合集也要 faststart：拼接出来的容器同样把 moov 放在尾部
        if _faststart(out):
            EXPORT["messages"].append("🎬 合集已优化起播（moov 前置）")
        try:
            _make_poster(out)
        except Exception:
            pass
    except Exception as e:
        EXPORT["error"] = "%s: %s" % (type(e).__name__, e)
        EXPORT["messages"].append("❌ " + EXPORT["error"])
    finally:
        EXPORT["running"] = False


@app.post("/api/export")
def api_export(req: ExportReq):
    if EXPORT["running"]:
        return {"ok": False, "msg": "已有导出任务在进行"}
    _ensure_loaded()
    marks = _load_marks()
    want = {str(x).upper() for x in (req.acts or [])}
    pairs = []
    for a in sorted((STATE["data"] or {}).get("acts") or [], key=lambda x: int(x.get("no") or 0)):
        lb = "ACT-%02d" % int(a.get("no") or 0)
        if want and lb not in want:
            continue
        if req.only_good and marks.get(lb) != "good":
            continue
        v = _act_video(lb)
        if v and os.path.isfile(v):
            pairs.append((lb, v))
    if not pairs:
        return {"ok": False, "msg": "没有可导出的成片"}
    threading.Thread(target=_export_worker, args=(req, pairs), daemon=True).start()
    return {"ok": True, "msg": "开始导出 %d 幕" % len(pairs), "total": len(pairs)}


@app.get("/api/export/status")
def api_export_status():
    out = EXPORT.get("output")
    return {
        "running": EXPORT["running"], "total": EXPORT["total"], "done": EXPORT["done"],
        "error": EXPORT["error"], "output": out,
        "name": os.path.basename(out) if out else None,
        "url": ("/api/outputs/file?name=" + os.path.basename(out)) if out else None,
        "poster": ("/api/outputs/poster?name=" + os.path.basename(out)) if out else None,
        "elapsed": round(time.time() - EXPORT["started"], 1) if EXPORT["started"] else 0,
        "started": EXPORT["started"],
        "messages": EXPORT["messages"][-12:],
    }


# ---------------- 静态 ----------------
THUMB_DIR = os.path.join(HERE, "thumb_cache")
def _spec_md_path():
    """规格文档：优先 v2，文件名带版本号（旧名 _v1 里装的其实就是 v2 内容）。"""
    d = os.path.join(HERE, "docs")
    for name in ("豆包出包规格_v2.md", "豆包出包规格_v1.md"):
        p = os.path.join(d, name)
        if os.path.isfile(p):
            return p
    return os.path.join(d, "豆包出包规格_v2.md")


SPEC_MD = _spec_md_path()

_PF_MOD = [None, 0.0]


def _simple_import_mod():
    """按路径加载 tools/simple_import.py（改完即生效，不用重启）。"""
    fp = os.path.join(HERE, "tools", "simple_import.py")
    if not os.path.isfile(fp):
        raise RuntimeError("找不到 tools/simple_import.py")
    mt = os.path.getmtime(fp)
    if _SI_MOD[0] is not None and _SI_MOD[1] == mt:
        return _SI_MOD[0]
    import importlib.util
    spec = importlib.util.spec_from_file_location("_oubu_simple_import", fp)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    _SI_MOD[0], _SI_MOD[1] = m, mt
    return m


_SI_MOD = [None, 0.0]


def _preflight_mod():
    """按路径加载 tools/preflight_pkg.py（不作为包 import，mtime 变了自动重载）。"""
    fp = os.path.join(HERE, "tools", "preflight_pkg.py")
    if not os.path.isfile(fp):
        raise RuntimeError("找不到 tools/preflight_pkg.py")
    mt = os.path.getmtime(fp)
    if _PF_MOD[0] is not None and _PF_MOD[1] == mt:
        return _PF_MOD[0]
    import importlib.util
    spec = importlib.util.spec_from_file_location("_oubu_preflight", fp)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    _PF_MOD[0], _PF_MOD[1] = m, mt
    return m


@app.get("/api/preflight/pkg")
def api_preflight_pkg(act: int = 0, path: str = ""):
    """🩺 包体检（**只读**，不改包）。

    存在理由：JSON 是渲染的唯一事实源，写法一变（时间码写成 `00:07`、
    `0—1.33`、`[Shot N]`、`【起-止s】`、`@图片N`……）软件就得跟着解释。
    与其让用户猜「这次哪里读歪了」，不如直接把**软件实际读到了什么**摊开。

    返回：{ok, issues[{level,act,tag,msg,hint}], summary{...}}
    前端按 level 上色；有 ERROR 时渲染按钮可以主动提示。
    """
    p = (path or "").strip() or (STATE.get("path") or "")
    if not p or not os.path.exists(p):
        return {"ok": False, "msg": "当前没有已加载的分镜 JSON", "issues": [], "summary": {}}
    try:
        r = _preflight_mod().check(p, act or None)
        r["json"] = p
        # 渲染链路实际解析失败过的写法（tc() 里记的），一并带出去
        if _TC_BAD:
            r.setdefault("issues", []).append({
                "level": "ERROR", "act": 0, "tag": "时间码",
                "msg": "渲染时读不懂的时间码写法：%s" % "、".join(sorted(_TC_BAD)[:6]),
                "hint": "这些值在计算时长时被当成了 0 秒，成片长度会错",
            })
        return r
    except Exception as e:
        return {"ok": False, "msg": "体检器执行失败：%s" % e, "issues": [], "summary": {}}


@app.get("/api/spec/package")
def api_spec_package():
    """豆包出包规格（带可直接粘贴的指令），前端弹窗展示 + 一键复制"""
    try:
        with open(SPEC_MD, encoding="utf-8") as f:
            return {"ok": True, "markdown": f.read()}
    except Exception as e:
        return JSONResponse({"ok": False, "msg": "规格文档读不到：%s" % e}, status_code=404)


# ---------------- 启动指令 / 技能包导出（给豆包上传用） ----------------
# 技能源目录：优先项目内副本（跟着工作台一起走），其次用户级技能目录
SKILL_SRC_DIRS = [
    # 分发版：build_dist 会把技能包拷到 exe 同级，优先用它，客户机上才点得通导出按钮
    os.path.join(HERE, "豆包技能包", "oubu-novel2video"),
    os.path.normpath(os.path.join(HERE, "..", "..", "豆包技能包", "oubu-novel2video")),
    os.path.join(os.path.expanduser("~"), ".workbuddy", "skills", "oubu-novel2video"),
]

# 参数用 {{X}} 占位，前端替换；模板只在后端维护一份
KICKOFF_TPL = """用技能 oubu-novel2video 做{{EP}}分镜包，小说原文见附件。

参数：
- 剧集号：{{EP}}
- 目标总时长：{{DUR}} 秒
- 幕长：{{ACT}} 秒（全剧统一，写进每幕 end-start）
- 画风：{{STYLE}}
- 打斗：{{FIGHT}}
- 出图方式：{{IMG}}

要求：
1. 严格按技能 S1→S7 顺序，一步一个产出物，我说「继续」再往下。不要一次把七步全吐出来。
2. 本技能与 donghua-short-drama-pipeline 冲突时，以 oubu-novel2video 为准，不要混用。
3. 图片文件名必须是 图片1.png … 图片N.png，与资产清单编号严格一一对应；JSON 里 refs 的 key 用同一套编号。
4. 写正文（S5）按幕长选**一套版式，全包不许混写**：
   幕长 ≤ 8 秒 → 中文 `【主体-X】` 版式（读 references/05-提示词正文硬性规则.md，默认主力）；
   幕长 10–15 秒 → 英文 `<Subject N>` + `[Shot N]` 版式（读 references/01、02，高配机）。
   中文版式一条都不许省：
   ① 七个技术头：光源 / 光线 / 时间段 / 景别 / 构图 / 镜头焦段 / 镜头角度，缺一个模型就自己猜；
   ② `【主体-X】：<带动作的状态词>的<名字>（对应角色参考图：@图片N 资产名）。` + `【主体描述】：本幕在干什么`，成对出现；
      有第二人就加 `【次要主体-X】`+`【次要主体描述】`，有独立道具图就加 `【道具-X】`+`【道具描述】`，最后 `【场景】`+`【场景描述】`；
   ③ 动作轴写成 `【0-1.4s 四字标签】景别，机位。内容`，从 0 起、首尾相接不留缝、**最后一段终点等于幕长**，精度 0.1 秒；
      5 秒幕给 4 个时间片（武戏 5 个），只能多不能少；
   ④ 尾部必须有 `风格化：…` + `配乐：无。`，武戏另加 `暴闪帧特征：` `冲击帧特征：`；中文版式不写【禁止项】，
      所以「文字」「字幕」「水印」全幕合计 ≤2 次，最好一次都别写（H3 只认权重不认否定）。
5. 说话人必须写成 `【主体-X】` 那一位 —— H3 把声音优先给主体，写成「次要主体」会变成主体动嘴；
   台词字数按 4.2 字/秒 卡：5 秒幕一句 ≤12 字，装不下就拆到下一幕独占，别硬塞；
   注意 4.2 只够演「平述」—— 怒斥/下令/急报真人说到 5.0–7.2 字/秒，所以重话先按 5.0 倒算再砍回 12 字，
   5 秒幕实际只够 10 个字的重话；急戏台词砍一半，不是砍三成；
   台词镜的后一镜不给另一个人正脸。每个说话角色写一行「固定音色（角色名）：年龄性别，音域，音色质感，口音；语速，音量，句尾习惯；动怒时怎么变」，同角色全包同一串字。
6. 末镜必须与第一镜换构图 —— 换景别 / 换主体 / 换机位，优先换主体或机位；
   同构图收尾会被工作台首帧锚定拽回开场画面（实测片尾 1.8~2.0 秒整段回落）。
   不写「末帧保持」，不写「需补：上段尾帧」—— 尾帧槽机制已整体废弃，跨幕衔接由工作台自动完成。
7. 下面这几样一个字都不许写进正文（实测代价最高，不是效果差一点，是那一格直接废）：
   ① 不写「嘶吼 / 大喊 / 咆哮 / 怒吼」—— 脸会崩（五官挤在一起、脸型横向压扁、鼻梁消失）；
      改写成「双唇紧闭，下颌绷起，太阳穴与脖颈青筋凸出」，声音走画外；
   ② 不写「转身」「回头」—— H3 转身必糊；要转就两个机位硬切（侧脸镜 → 正脸镜），两边场景全同；
   ③ 不写血花爆炸、不写「快速切换」—— 命中给一枚直径约画宽 2% 的暗红圆点 + 身体后仰 + 手松开；
      快靠「一镜内三段动作」（起手 / 发力 / 收势），不靠切碎；
   ④ 禁项与尾部绝不写「台词」「对话」—— H3 只认权重不认否定，写了等于给它加权；
   ⑤ 构图按 references/05 第九节的「过肩单人五参数」：
      前景一人肩背虚化占 1/5–1/4、主体占画高 60–75%、头顶留 8–12%、下缘留出空白、机位全程不动。
      下缘那块是给字幕留的，**正文里别写「字幕」二字**，写「下缘三分之一留空，脚部不入画」。
8. 写每一幕之前先过 references/11-空间调度与机位几何.md 第一节的三问（轴在谁和谁之间／摄影机在哪一侧／这一镜谁的位置变了），并守住八条：
   ① 站位三件必写：画面左右 + 朝谁 + 距离（几步／半个身位）；禁用「在旁边」「在前面」「距离不远」；
   ② 幕内没有走位就不许换位置，走位必须给路径（从哪绕过什么）；末镜写「位置 + 朝向 + 手中物」；
   ③ 180° 轴线：整幕摄影机不许换侧；正反打时两人的画面左右位置不许互换；
   ④ 整幕只有一个「镜头角度」字段，取主镜；别的镜要换角度就写进描述（「镜头切到…」），整幕不超过两种，且不许和「机位不动」打架；
   ⑤ 写了「过肩」，六件补齐：在谁的哪侧肩后／前景露多少／焦点在哪／看向谁／挡不挡眼／机位动不动；
   ⑥ 三个以上有名角色，首镜给 0.6–0.8 秒关系全景（谁坐哪、门在哪）；说话镜后一镜只给听者的手／侧脸／后背，不给正脸；
   ⑦ 每一击走完六步（起势／发力／路径／接触／受力／结果），收势时两人的空间关系必须和出手前不一样；
   ⑧ 特效写七问（谁触发／从哪出／什么形态／往哪动／打中什么／有无形变／怎么消散）；道具换手走五拍（伸手／接触／握住／对方松手／保持持有）。
   东旭原件的 24–27 秒段长、尾帧锚点、Mixed n 资产号、真人写实口径一律不用，对照表在 11 第九节。
9. 最后按技能 8.2 的 ERROR 表逐条自查，逐条回答，不许只写「已检查」。"""


def _tc_s(v):
    """时间码 → 秒；解析不了返回 0。统一走 parse_tc_strict（别再各写一套）。"""
    r = parse_tc_strict(v)
    return 0.0 if r is None else r


@app.get("/api/spec/kickoff")
def api_spec_kickoff():
    """启动指令模板 + 按当前剧集推断的默认参数（前端可改再复制）"""
    ep, total, act_dur, style = "", 0, 0.0, ""
    try:
        _ensure_loaded()
        d = STATE.get("data") or {}
        meta = d.get("meta") or {}
        acts = d.get("acts") or []
        style = str(meta.get("style") or "").strip()
        # 剧集号优先取目录名（比 meta.episode 完整：示例剧第九集_v2_2 → 示例剧第九集）
        nm = _ep_key()
        m = re.match(r"^(.*?第\s*[0-9零一二三四五六七八九十百]+\s*集)", nm)
        if m:
            ep = m.group(1).replace(" ", "")
        else:
            ep = str(meta.get("episode") or "").strip()
            if not ep:
                mm = re.search(r"第\s*[0-9零一二三四五六七八九十百]+\s*集", nm)
                ep = mm.group(0).replace(" ", "") if mm else ""
        durs = []
        for a in acts:
            v = _tc_s(a.get("end")) - _tc_s(a.get("start"))
            if v > 0:
                durs.append(round(v, 3))
        if durs:
            act_dur = max(set(durs), key=durs.count)
            total = int(round(_tc_s(acts[-1].get("end")) - _tc_s(acts[0].get("start"))))
    except Exception:
        pass
    try:
        act_out = int(act_dur) if float(act_dur).is_integer() else round(float(act_dur), 1)
    except Exception:
        act_out = 5
    return {
        "ok": True,
        "tpl": KICKOFF_TPL,
        "params": {
            "ep": ep or "第N集",
            "dur": total or 180,
            "act": act_out or 5,
            "style": style or "真人写实",
            "fight": "有；用落法 B（拆成短幕）",
            "img": "你直接出图",
        },
        "src": ("取自当前剧集 " + ep) if ep else "当前没打开剧集，参数是默认值",
    }


@app.get("/api/spec/skillpack")
def api_spec_skillpack():
    """把 oubu-novel2video 技能实时打包成 zip（直接拖进豆包上传）

    导出的包必须同时带齐两份东西，缺一不可：
      ① 技能本体：SKILL.md + references/01~04 + scripts/*
      ② 正文版式依据：references/05-提示词正文硬性规则.md（豆包写 acts[].prompt 全靠它）
    05 若源目录里没有（旧副本），从母本或其他候选目录补进去，绝不静默漏掉。
    """
    src = _first_dir(*SKILL_SRC_DIRS)
    if not src:
        return JSONResponse({"ok": False,
                             "msg": "找不到技能源目录：%s" % " / ".join(SKILL_SRC_DIRS)},
                            status_code=404)
    REQ_05 = "references/05-提示词正文硬性规则.md"
    buf = io.BytesIO()
    n = 0
    names = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, files in os.walk(src):
            dirs[:] = [x for x in dirs if x not in ("__pycache__", ".git")]
            for fn in sorted(files):
                if fn.endswith(".pyc") or fn.startswith("."):
                    continue
                p = os.path.join(root, fn)
                rel = os.path.relpath(p, src).replace(os.sep, "/")
                z.write(p, rel)
                names.append(rel)
                n += 1
        if REQ_05 not in names:
            for cand in SKILL_SRC_DIRS:
                p = os.path.join(cand, "references", "05-提示词正文硬性规则.md")
                if os.path.normcase(cand) != os.path.normcase(src) and os.path.isfile(p):
                    z.write(p, REQ_05)
                    names.append(REQ_05)
                    n += 1
                    break
    missing = [x for x in ("SKILL.md", REQ_05) if x not in names]
    if missing:
        return JSONResponse({"ok": False,
                             "msg": "技能包里缺必需文件：%s。05 是正文版式依据，缺了豆包会按老格式写"
                                    % "、".join(missing)},
                            status_code=500)
    if not n:
        return JSONResponse({"ok": False, "msg": "技能目录是空的：%s" % src}, status_code=404)
    blob = buf.getvalue()
    from urllib.parse import quote
    return Response(
        content=blob,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="oubu-novel2video.zip"',
            "Content-Length": str(len(blob)),
            # HTTP 头只能是 latin-1，中文路径必须 percent-encode，否则 Response 构造直接抛错
            "X-Skill-Src": quote(src, safe=""),
            "X-Skill-Files": str(n),
            "X-Skill-With-Spec05": "1" if REQ_05 in names else "0",
        },
    )


# ==========================================================================
# 音乐工坊（自由创作 BGM / 人声歌曲）—— 与视频生成彻底隔离
# --------------------------------------------------------------------------
# 双引擎，都跑本机 ComfyUI，都不经过视频那条链路：
#   ace      = GJJ_AudioAceMusicGenerator（ACE-Step 1.5 turbo 整包 checkpoint）
#              tags 风格 + lyrics 歌词 + duration + **bpm + 调性 + 语言** + steps + seed
#              单节点全包（自带模型加载/裁剪到目标时长/淡出收尾），更快、可控性最强
#              【默认引擎】实测 30 秒中文人声 24 秒出片
#   minimax  = MiniMax Music3（config/workflows/sound/minimax_music3_api.json，9 节点）
#              caption + lyrics + max_duration，音色另一路；时长不可控（会提前收尾）
#
# 与视频生成不共用：
#   1. HTTP 通道：走 urllib，**不经 requests**。视频的 /prompt 钩子
#      （_seed_hook_install 里的 _rewrite：注种子 / 盖工作流模板 / 插 AddGuide）
#      挂在 requests.post 上，用 urllib 天然绕开；ACE 节点若被视频模板按同号
#      节点 ID 覆盖会直接废掉（音乐节点也是 1~9 号）。
#   2. 状态：独立 MUSIC 字典，不碰 RENDER / render_progress.json / act_sigs.json
#   3. 产物：<程序目录>/音乐库/ —— **不绑剧集**。音乐是独立创作物，可随意试听、
#      下载、复用参数；要拿去配某集，复制进 <剧集>/_music/ 即可。
# 唯一共享的是 ComfyUI 队列（同一个 8188）：视频在渲时音乐任务排队，
# /api/music/stop 只在队首正是音乐自己的 pid 时才 interrupt，不会误杀视频。
# ==========================================================================

MUSIC_WF = os.path.join(HERE, "config", "workflows", "sound", "minimax_music3_api.json")
MUSIC_SUB = "音乐库"
MUSIC_ENGINES = {
    "ace": {"label": "ACE-Step 1.5", "max_seconds": 600.0, "min_seconds": 4.0,
            "bpm": True, "keyscale": True, "language": True, "srt": True,
            "note": "本机整包 checkpoint，能唱人声，可控 BPM/调性/语言，时长精确"},
    "minimax": {"label": "MiniMax Music3", "max_seconds": 360.0, "min_seconds": 4.0,
                "bpm": False, "keyscale": False, "language": False, "srt": False,
                "note": "音色另一路；max_duration 只是上限，模型常提前收尾"},
}
MUSIC_LANGS = [["zh", "中文"], ["en", "英语"], ["ja", "日语"], ["ko", "韩语"],
               ["es", "西班牙语"], ["fr", "法语"], ["de", "德语"], ["ru", "俄语"],
               ["it", "意大利语"], ["pt", "葡萄牙语"]]
MUSIC_KEYS = ["C major", "G major", "D major", "A major", "E major", "B major",
              "F major", "Bb major", "Eb major", "Ab major", "Db major", "Gb major",
              "A minor", "E minor", "B minor", "F# minor", "C# minor", "G# minor",
              "D minor", "G minor", "C minor", "F minor", "Bb minor", "Eb minor"]
MUSIC = {
    "running": False, "stop": False, "worker_alive": False, "gen": 0, "pid": None,
    "step": "", "msgs": [], "out": None, "error": None,
    "started": None, "finished": None, "elapsed": 0,
    "engine": "ace", "mode": "bgm", "title": "",
    "caption": "", "lyrics": "", "seconds": 0, "seed": 0, "queued": False,
    "bpm": 90, "keyscale": "C major", "language": "zh", "steps": 8,
    "pad": True, "orig_secs": 0, "full": None, "srt": "",
}


def _music_port():
    try:
        s = json.load(open(os.path.join(HERE, "config", "gen_settings.json"), encoding="utf-8"))
        return str(((s.get("comfy") or {}).get("port")) or "8188")
    except Exception:
        return "8188"


def _music_dir():
    """音乐库目录：独立于剧集，跟着程序目录走（交付版即 dist 下）。"""
    d = os.path.join(HERE, MUSIC_SUB)
    os.makedirs(d, exist_ok=True)
    return d


def _music_mark(msg):
    MUSIC["step"] = msg
    msgs = list(MUSIC.get("msgs") or [])
    msgs.append("%s  %s" % (time.strftime("%H:%M:%S"), msg))
    MUSIC["msgs"] = msgs[-40:]
    _log("[配乐] " + msg)


def _mhttp(url, data=None, timeout=60):
    """urllib 版 ComfyUI 请求：绕开 requests 上的视频专用钩子，且不走系统代理。"""
    import urllib.request
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    hdr = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=hdr)
    with op.open(req, timeout=timeout) as r:
        return r.read()


def _music_queue_busy(base):
    """ComfyUI 队列里已有几个任务（视频在渲时 >0），只做提示不阻断。"""
    try:
        q = json.loads(_mhttp(base + "/queue", timeout=10).decode("utf-8", "replace"))
        return len(q.get("queue_running") or []) + len(q.get("queue_pending") or [])
    except Exception:
        return 0


def _audio_secs(p):
    """音频时长（秒），拿不到返回 0 —— 只给列表显示用。"""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", p],
                           capture_output=True, text=True, timeout=20)
        return round(float((r.stdout or "0").strip() or 0), 2)
    except Exception:
        return 0


class _MusicStop(Exception):
    pass


def _music_slug(s, n=40):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(s or "")).strip(" ._")
    return s[:n]


def _ace_workflow(caption, lyrics, seconds, seed, bpm, lang, key, steps, prefix):
    """ACE-Step 单节点工作流（模型自带加载/裁剪/淡出，不需要 UNET/CLIP/VAE 节点）。"""
    return {
        "1": {"class_type": "GJJ_AudioAceMusicGenerator", "inputs": {
            "model_name": "ace_step_1.5_turbo_aio.safetensors",
            "tags": caption or "cinematic instrumental",
            "lyrics": lyrics or "",
            "duration": round(float(seconds), 2),
            "bpm": int(bpm or 90),
            "timesignature": "4",
            "language": str(lang or "zh"),
            "keyscale": str(key or "C major"),
            "seed": int(seed),
            "steps": int(steps or 8),
            "cfg": 1.0,
            "lyrics_strength": 1.0,
            "shift": 3.0,
            "denoise": 1.0,
            "sampler_name": "euler",
            "scheduler": "simple",
        }},
        "2": {"class_type": "SaveAudio", "inputs": {"audio": ["1", 0],
                                                    "filename_prefix": prefix}},
    }


def _music_worker(opt, gen):
    base = "http://127.0.0.1:%s" % _music_port()
    engine = str(opt.get("engine") or "ace").lower()
    mode = str(opt.get("mode") or "bgm").lower()
    sec = max(4.0, min(600.0 if engine == "ace" else 360.0,
                       float(opt.get("seconds") or 60)))
    seed = int(opt.get("seed") or 1)
    tag = time.strftime("%Y%m%d_%H%M%S")
    try:
        if engine == "ace":
            wf = _ace_workflow(opt.get("caption") or "", opt.get("lyrics") or "",
                               sec, seed, opt.get("bpm") or 90,
                               opt.get("language") or "zh", opt.get("keyscale") or "C major",
                               opt.get("steps") or 8, "oubu_music/" + tag)
            label = "ACE-Step 1.5"
        else:
            if not os.path.isfile(MUSIC_WF):
                raise RuntimeError("找不到音乐工作流：%s" % MUSIC_WF)
            wf = json.load(open(MUSIC_WF, encoding="utf-8"))
            n4 = ((wf.get("4") or {}).get("inputs") or {})
            if not n4:
                raise RuntimeError("工作流缺少节点 4（MiniMaxMusic3TextEncode）")
            n4["caption"] = opt.get("caption") or "cinematic ambient underscore, instrumental, no vocals"
            n4["lyrics"] = opt.get("lyrics") or ""
            n4["max_duration"] = sec
            n4["seed"] = seed
            for node in wf.values():          # 采样器种子跟文本编码对齐 → 同种子可复现
                if (node or {}).get("class_type") == "KSampler":
                    (node.get("inputs") or {})["seed"] = seed
            for node in wf.values():
                if (node or {}).get("class_type") == "SaveAudio":
                    (node.get("inputs") or {})["filename_prefix"] = "oubu_music/" + tag
            label = "MiniMax Music3"
        busy = _music_queue_busy(base)
        _music_mark("引擎 %s · 提交任务%s"
                    % (label, ("（ComfyUI 队列有 %d 个任务，会排队等）" % busy) if busy else ""))
        raw = _mhttp(base + "/prompt", data=json.dumps({"prompt": wf}).encode("utf-8"), timeout=60)
        j = json.loads(raw.decode("utf-8", "replace"))
        if j.get("node_errors"):
            raise RuntimeError("工作流校验失败：%s"
                               % json.dumps(j["node_errors"], ensure_ascii=False)[:300])
        pid = j.get("prompt_id") or ""
        if not pid:
            raise RuntimeError("ComfyUI 没返回任务号")
        if gen != MUSIC["gen"] or MUSIC.get("stop"):
            raise _MusicStop()
        MUSIC["pid"] = pid
        MUSIC["queued"] = bool(busy)
        _music_mark("生成中：目标 %.0f 秒 / %s BPM / %s%s"
                    % (sec, opt.get("bpm") or 90,
                       ("人声 · " + str(opt.get("language") or "zh")) if mode == "vocal" else "纯器乐",
                       "（ACE 实测约 0.8× 时长，MiniMax 约 1/6~1/3）"))
        t0 = time.time()
        aud, srt = None, ""
        while time.time() - t0 < 3600:
            if gen != MUSIC["gen"] or MUSIC.get("stop"):
                raise _MusicStop()
            MUSIC["elapsed"] = round(time.time() - t0, 1)
            try:
                h = json.loads(_mhttp(base + "/history/" + pid, timeout=20).decode("utf-8", "replace"))
            except Exception:
                h = {}
            node = h.get(pid) or {}
            outs = node.get("outputs") or {}
            # 优先取 SaveAudio 节点（无损 flac）；ACE 节点自己那份是 mp3 预览
            for ono, o in outs.items():
                if not isinstance(o, dict):
                    continue
                for s in (o.get("srt_text") or []):
                    s = str(s or "")
                    if s and not s.startswith("SRT 对齐失败"):
                        srt = s
                if (wf.get(ono) or {}).get("class_type") == "SaveAudio":
                    for a in (o.get("audio") or []):
                        aud = a
            if not aud:
                for o in outs.values():
                    for a in ((o or {}).get("audio") or []):
                        aud = a
            if aud:
                break
            if (node.get("status") or {}).get("status_str") == "error":
                raise RuntimeError("ComfyUI 执行失败，去 ComfyUI 控制台看报错")
            time.sleep(2)
        if not aud:
            raise RuntimeError("等待音乐超时（60 分钟）")
        _music_mark("下载成品")
        import urllib.parse as _up
        qs = _up.urlencode({"filename": aud.get("filename", ""),
                            "subfolder": aud.get("subfolder", ""),
                            "type": aud.get("type", "output")})
        blob = _mhttp(base + "/view?" + qs, timeout=300)
        if not blob:
            raise RuntimeError("下载音频失败（内容为空）")
        ext = (os.path.splitext(aud.get("filename") or "")[1] or ".flac").lower()
        if ext not in (".flac", ".wav", ".mp3", ".m4a", ".ogg"):
            ext = ".flac"
        stem = "%s_%s" % (_music_slug(opt.get("title")) or ("BGM" if mode == "bgm" else "人声"), tag)
        dst = os.path.join(_music_dir(), stem + ext)
        with open(dst, "wb") as f:
            f.write(blob)
        got = _audio_secs(dst)
        meta = {"title": opt.get("title") or "", "engine": engine, "mode": mode,
                "caption": opt.get("caption") or "", "lyrics": opt.get("lyrics") or "",
                "seconds": round(sec, 2), "bpm": int(opt.get("bpm") or 90),
                "keyscale": opt.get("keyscale") or "C major",
                "language": opt.get("language") or "zh",
                "steps": int(opt.get("steps") or 8), "seed": seed,
                "created": time.strftime("%Y-%m-%d %H:%M:%S"), "secs": got,
                "srt": bool(srt)}
        _music_write_meta(dst, meta)
        if srt:
            open(os.path.join(_music_dir(), stem + ".srt"), "w", encoding="utf-8").write(srt)
            _music_mark("歌词时间轴已保存 %s.srt" % stem)
        MUSIC.update(out=os.path.basename(dst), error=None, step="完成",
                     orig_secs=got, full=None, srt=srt)
        _music_mark("✅ 已生成 %s（%.1f MB，%.1f 秒）"
                    % (os.path.basename(dst), len(blob) / 1024.0 / 1024.0, got))
        # 仅 MiniMax 需要：它按「一首歌」自己收尾 → 循环铺满（原曲保留）
        pad = bool(opt.get("pad"))
        if engine != "ace" and pad and 0 < got < sec - 0.6 and gen == MUSIC["gen"]:
            _music_mark("循环铺满到 %.0f 秒（接缝 0.35 秒淡入淡出）" % sec)
            full = _music_pad(dst, sec)
            if full:
                MUSIC["full"] = os.path.basename(full)
                m2 = dict(meta, secs=_audio_secs(full), full=True,
                          src=os.path.basename(dst))
                _music_write_meta(full, m2)
                _music_mark("✅ 补齐版 %s（%.1f 秒）"
                            % (os.path.basename(full), _audio_secs(full)))
            else:
                _music_mark("⚠️ 循环补齐失败，只保留原曲（%.1f 秒）" % got)
        MUSIC.update(running=False, worker_alive=False, finished=time.time(),
                     step="完成", queued=False)
    except _MusicStop:
        MUSIC.update(running=False, worker_alive=False, step="已停止", error=None, queued=False)
        _music_mark("⏹ 已停止")
    except Exception as e:
        MUSIC.update(running=False, worker_alive=False, step="失败", error=str(e), queued=False)
        _music_mark("❌ " + str(e))


def _music_write_meta(audio_path, meta):
    """同名 .json 存生成参数 —— 列表里可以「回填」再生成，同种子可复现。"""
    try:
        p = os.path.splitext(audio_path)[0] + ".json"
        with open(p, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _music_read_meta(audio_path):
    try:
        p = os.path.splitext(audio_path)[0] + ".json"
        if os.path.isfile(p):
            return json.load(open(p, encoding="utf-8")) or {}
    except Exception:
        pass
    return {}


def _music_pad(src, target):
    """把短于目标时长的曲子**循环铺满**到目标长度。

    为什么需要：MiniMax Music3 本质是「歌曲」模型，max_duration 只是上限，
    它会按一首歌的结构自己收尾——实测请求 125 秒，简短 caption 只给 28 秒，
    强调「完整 125 秒三段式」也只到 63 秒。整集配乐要铺满 125 秒，只能循环。
    接缝处每遍 0.35 秒淡出/淡入（用 volume 的时间表达式做周期性包络），
    整条再各加一次 1.2s 淡入、1.5s 淡出，避免咔哒声。
    产物 = <原名>_full.flac，原曲保留不动。
    """
    try:
        seg = _audio_secs(src)
        if seg <= 0 or seg >= target - 0.6:
            return None
        dst = os.path.splitext(src)[0] + "_full.flac"
        fade = 0.35
        head = seg - fade
        tail = max(0.0, target - 1.5)
        expr = ("volume='if(lt(mod(t,%.3f),%.2f),mod(t,%.3f)/%.2f,"
                "if(gt(mod(t,%.3f),%.3f),(%.3f-mod(t,%.3f))/%.2f,1))':eval=frame,"
                "afade=t=in:st=0:d=1.2,afade=t=out:st=%.2f:d=1.5"
                % (seg, fade, seg, fade, seg, head, seg, seg, fade, tail))
        r = subprocess.run([_ffmpeg_bin(), "-y", "-v", "error",
                            "-stream_loop", "-1", "-i", src,
                            "-t", "%.2f" % target, "-af", expr,
                            "-c:a", "flac", dst],
                           capture_output=True, timeout=600)
        if r.returncode != 0 or not os.path.isfile(dst):
            return None
        got = _audio_secs(dst)
        if abs(got - target) > 0.6:
            return None
        return dst
    except Exception:
        return None


@app.get("/api/music/defaults")
def api_music_defaults():
    """音乐工坊打开时的默认值：引擎能力表、语言/调性枚举、音乐库位置。"""
    return {"ok": True, "engines": MUSIC_ENGINES, "langs": MUSIC_LANGS,
            "keys": MUSIC_KEYS, "lib": _music_dir(), "port": _music_port(),
            "default_engine": "ace", "max_seconds": 600.0}


@app.post("/api/music/gen")
def api_music_gen(req: dict):
    if MUSIC.get("running"):
        return {"ok": False, "msg": "音乐正在生成中，先等它跑完或点停止"}
    engine = str(req.get("engine") or "ace").lower()
    if engine not in MUSIC_ENGINES:
        engine = "ace"
    cap_ = MUSIC_ENGINES[engine]
    mode = "vocal" if str(req.get("mode") or "").lower() == "vocal" else "bgm"
    caption = (req.get("caption") or "").strip()
    lyrics = (req.get("lyrics") or "").strip()
    if mode == "bgm":
        lyrics = ""                       # 纯器乐：歌词一律清空，避免模型自己加人声
    if not caption:
        return {"ok": False, "msg": "先写风格描述（乐器、情绪、速度、混音质感）"}
    if mode == "vocal" and not lyrics:
        return {"ok": False, "msg": "人声模式要写歌词；只想要器乐就把模式切到「纯音乐」"}
    try:
        seconds = float(req.get("seconds") or 0) or 60.0
    except Exception:
        seconds = 60.0
    seconds = max(cap_["min_seconds"], min(cap_["max_seconds"], seconds))
    try:
        seed = int(req.get("seed") or 0)
    except Exception:
        seed = 0
    if not seed:
        seed = secrets.randbelow(2 ** 31 - 1) + 1
    try:
        bpm = int(req.get("bpm") or 90)
    except Exception:
        bpm = 90
    bpm = max(20, min(300, bpm))
    try:
        steps = int(req.get("steps") or 8)
    except Exception:
        steps = 8
    steps = max(4, min(60, steps))
    key = str(req.get("keyscale") or "C major")
    if key not in MUSIC_KEYS:
        key = "C major"
    lang = str(req.get("language") or "zh")
    if lang not in [x[0] for x in MUSIC_LANGS]:
        lang = "zh"
    opt = {"engine": engine, "mode": mode, "title": (req.get("title") or "").strip()[:40],
           "caption": caption, "lyrics": lyrics, "seconds": seconds, "seed": seed,
           "bpm": bpm, "keyscale": key, "language": lang, "steps": steps,
           "pad": bool(req.get("pad", True))}
    MUSIC["gen"] += 1
    gen = MUSIC["gen"]
    MUSIC.update(running=True, stop=False, worker_alive=True, gen=gen, pid=None,
                 step="准备", msgs=[], out=None, error=None, queued=False,
                 pad=opt["pad"], started=time.time(), finished=None, elapsed=0,
                 orig_secs=0, full=None, srt="", engine=engine, mode=mode,
                 title=opt["title"], caption=caption, lyrics=lyrics,
                 seconds=seconds, seed=seed, bpm=bpm, keyscale=key,
                 language=lang, steps=steps)
    threading.Thread(target=_music_worker, args=(opt, gen), daemon=True).start()
    return {"ok": True, "msg": "已提交", "seed": seed, "seconds": seconds,
            "engine": engine, "mode": mode}


@app.get("/api/music/status")
def api_music_status():
    d = dict(MUSIC)
    d.pop("gen", None)
    if d.get("running") and d.get("started"):
        d["elapsed"] = round(time.time() - d["started"], 1)
    return JSONResponse(d, headers={"Cache-Control": "no-store"})


@app.post("/api/music/stop")
def api_music_stop():
    if not MUSIC.get("running") and not MUSIC.get("worker_alive"):
        return {"ok": False, "msg": "当前没有在生成"}
    pid = MUSIC.get("pid")
    MUSIC["stop"] = True
    MUSIC["gen"] += 1          # 让在跑的 worker 立刻失效
    base = "http://127.0.0.1:%s" % _music_port()
    killed = False
    try:
        # 只有「队列里正在跑的就是音乐这个 pid」才 interrupt ——
        # /interrupt 是 ComfyUI 全局的，乱发会打断正在渲的视频
        if pid:
            q = json.loads(_mhttp(base + "/queue", timeout=10).decode("utf-8", "replace"))
            for it in (q.get("queue_running") or []):
                if len(it) > 1 and it[1] == pid:
                    _mhttp(base + "/interrupt", data=b"{}", timeout=10)
                    killed = True
            _mhttp(base + "/queue", data=json.dumps({"delete": [pid]}).encode("utf-8"), timeout=10)
    except Exception:
        pass
    return {"ok": True, "msg": "已停止" + ("（已打断 ComfyUI 采样）" if killed else "")}


AUDIO_EXT = (".flac", ".wav", ".mp3", ".m4a", ".ogg")


@app.get("/api/music/list")
def api_music_list():
    """音乐库列表：音频 + 同名 .json 参数 + 是否带 .srt 歌词时间轴。"""
    d = _music_dir()
    items = []
    try:
        names = sorted(os.listdir(d), reverse=True)
    except Exception:
        names = []
    for fn in names:
        p = os.path.join(d, fn)
        if not os.path.isfile(p):
            continue
        if os.path.splitext(fn)[1].lower() not in AUDIO_EXT:
            continue
        try:
            st = os.stat(p)
        except Exception:
            continue
        meta = _music_read_meta(p)
        stem = os.path.splitext(fn)[0]
        items.append({"name": fn, "size": st.st_size, "mtime": int(st.st_mtime),
                      "v": int(st.st_mtime),
                      "secs": meta.get("secs") or _audio_secs(p),
                      "engine": meta.get("engine") or "",
                      "mode": meta.get("mode") or "",
                      "title": meta.get("title") or "",
                      "caption": meta.get("caption") or "",
                      "bpm": meta.get("bpm") or 0,
                      "keyscale": meta.get("keyscale") or "",
                      "language": meta.get("language") or "",
                      "seed": meta.get("seed") or 0,
                      "steps": meta.get("steps") or 0,
                      "target": meta.get("seconds") or 0,
                      "lyrics": meta.get("lyrics") or "",
                      "full": bool(meta.get("full")),
                      "has_srt": os.path.isfile(os.path.join(d, stem + ".srt")),
                      "has_meta": bool(meta)})
    return JSONResponse({"ok": True, "dir": d, "sub": MUSIC_SUB, "items": items},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/music/file")
def api_music_file(name: str = ""):
    d = _music_dir()
    fn = os.path.basename(name or "")
    p = os.path.join(d, fn)
    if not (fn and os.path.isfile(p)):
        raise HTTPException(404, "没有这个音频")
    ext = os.path.splitext(p)[1].lower()
    if ext == ".srt":
        return FileResponse(p, media_type="text/plain; charset=utf-8",
                            filename=fn, headers={"Cache-Control": "no-cache"})
    mt = {".flac": "audio/flac", ".wav": "audio/wav", ".mp3": "audio/mpeg",
          ".m4a": "audio/mp4", ".ogg": "audio/ogg"}.get(ext, "application/octet-stream")
    return FileResponse(p, media_type=mt, headers={"Cache-Control": "no-cache"})


@app.post("/api/music/del")
def api_music_del(req: dict):
    """删除一条音乐（连带同名 .json / .srt）。删前必须前端二次确认。"""
    fn = os.path.basename(str(req.get("name") or ""))
    if not fn or os.path.splitext(fn)[1].lower() not in AUDIO_EXT:
        return {"ok": False, "msg": "文件名不对"}
    d = _music_dir()
    p = os.path.join(d, fn)
    if not os.path.isfile(p):
        return {"ok": False, "msg": "文件不存在"}
    stem = os.path.splitext(fn)[0]
    gone = []
    for x in (p, os.path.join(d, stem + ".json"), os.path.join(d, stem + ".srt")):
        try:
            if os.path.isfile(x):
                os.remove(x)
                gone.append(os.path.basename(x))
        except Exception as e:
            return {"ok": False, "msg": "删除失败：%s" % e}
    return {"ok": True, "msg": "已删除 %d 个文件" % len(gone)}


@app.post("/api/music/reveal")
def api_music_reveal():
    """在资源管理器里打开音乐库文件夹。"""
    d = _music_dir()
    try:
        if os.name == "nt":
            os.startfile(d)      # noqa: S606
        else:
            subprocess.Popen(["xdg-open", d])
        return {"ok": True, "dir": d}
    except Exception as e:
        return {"ok": False, "dir": d, "msg": str(e)}


# ============================================================================
# 配音台（TTS）：分镜台词 → 逐句合成 → 按时间轴拼整集音轨 → 反推镜头时长
#
# 为什么要有这一层（2026-11-18 用户拍板 B 档）：
#   H3 念台词的真实速度是 2.8~3.0 字/秒，7 秒幕里塞 25 字必吞字；
#   而 TTS 出来的音频长度是**确定的** —— 反过来用它定镜头时长，
#   「说不完」这个问题就从根上消失了（不用再猜 4.3 还是 5.5 字/秒）。
#
# 依赖：edge-tts（微软在线接口，免费、无需模型）。装在程序用的 Python 里：
#   python -m pip install edge-tts
# 没装也不影响别的功能，只是这个页签会提示缺依赖。
# ============================================================================
DUB_SUB = "assets_dub"
DUB_CFG = os.path.join(HERE, "config", "dub_settings.json")
DUB = {"running": False, "step": "", "done": 0, "total": 0, "log": [], "error": None,
       "out": None, "started": 0.0}
DUB_VOICES = [
    ("zh-CN-XiaoxiaoNeural", "晓晓 · 女 · 温柔", "女"),
    ("zh-CN-XiaoyiNeural", "晓伊 · 女 · 活泼", "女"),
    ("zh-CN-YunjianNeural", "云健 · 男 · 浑厚", "男"),
    ("zh-CN-YunxiNeural", "云希 · 男 · 年轻", "男"),
    ("zh-CN-YunyangNeural", "云扬 · 男 · 新闻播报", "男"),
    ("zh-CN-YunxiaNeural", "云夏 · 男 · 童声", "男"),
    ("zh-CN-liaoning-XiaobeiNeural", "晓北 · 女 · 东北", "女"),
    ("zh-CN-shaanxi-XiaoniNeural", "晓妮 · 女 · 陕西", "女"),
    ("zh-HK-HiuMaanNeural", "曉曼 · 女 · 粤语", "女"),
    ("zh-TW-HsiaoChenNeural", "曉臻 · 女 · 台湾", "女"),
]
DUB_DEFAULT_MAP = {
    "旁白": {"voice": "zh-CN-XiaoxiaoNeural", "rate": "+12%"},
    "旁白二": {"voice": "zh-CN-YunxiNeural", "rate": "+12%"},
    "广播": {"voice": "zh-CN-YunyangNeural", "rate": "+8%"},
    "_default": {"voice": "zh-CN-XiaoxiaoNeural", "rate": "+10%"},
}
# 自动分配用：同一集里尽量每个说话人一个不同音色，且性别对得上
DUB_POOL_F = ["zh-CN-XiaoxiaoNeural", "zh-CN-XiaoyiNeural",
              "zh-CN-liaoning-XiaobeiNeural", "zh-CN-shaanxi-XiaoniNeural",
              "zh-TW-HsiaoChenNeural", "zh-HK-HiuMaanNeural"]
DUB_POOL_M = ["zh-CN-YunxiNeural", "zh-CN-YunjianNeural",
              "zh-CN-YunyangNeural", "zh-CN-YunxiaNeural"]
DUB_CHAR_RATE = "+8%"


def _dub_gender(desc):
    """从台词括号里的音色描述判性别（「三十岁女性，中低音域…」）。"""
    s = str(desc or "")
    if re.search(r"女|姑娘|少女|婆婆|妈|姐|妹", s):
        return "女"
    if re.search(r"男|少年|孩童|老爹|叔|哥|弟", s):
        return "男"
    return ""


DUB_PRESET_CFG = os.path.join(HERE, "config", "dub_presets.json")
_PRESET_CACHE = {"mtime": -1.0, "data": {}}


def _dub_presets():
    """读声型预设表；文件改过就重载，不用重启。"""
    try:
        mt = os.path.getmtime(DUB_PRESET_CFG)
    except OSError:
        return {}
    if _PRESET_CACHE["mtime"] != mt:
        try:
            d = json.load(open(DUB_PRESET_CFG, encoding="utf-8")) or {}
            _PRESET_CACHE["data"] = d.get("presets") or {}
            _PRESET_CACHE["mtime"] = mt
        except Exception:
            pass
    return _PRESET_CACHE["data"]


_CN_D = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_num(t):
    """「十一」「四十」「八十九」→ int。只处理 1-99，够配音用。"""
    t = str(t or "")
    if t.isdigit():
        return int(t)
    if "十" in t:
        a, _, b = t.partition("十")
        return (_CN_D.get(a, 1) if a else 1) * 10 + (_CN_D.get(b, 0) if b else 0)
    return _CN_D.get(t, 0)


def _dub_preset_of(name, desc):
    """把「角色名 + 音色描述」归到一个声型。

    先解析实际年龄，没有年龄词才退回关键词。「三十岁」里含「十岁」，
    纯关键词匹配会把它判成儿童 —— 所以不能只靠正则找「十岁」。
    """
    s = "%s %s" % (name or "", desc or "")
    if re.search(r"女|少女|姑娘|婆婆|妈|姐|妹|姑|妃|姬|娘|嫂|婶", s):
        g = "女"
    elif re.search(r"男|少年|孩童|老爹|叔|哥|弟|翁|僧|道|真人", s):
        g = "男"
    else:
        g = ""

    if re.search(r"旁白|解说|说书|朗读者", name or ""):
        return "旁白女" if g == "女" else "旁白男"

    # 「十一二岁」「二十七八岁」是范围，取小的那个：否则「十一二」会被解析成十二或二
    t = re.sub(r"十([一二三四五六七八九])([一二三四五六七八九])岁", r"十\1岁", s)
    m = re.search(r"(\d{1,3}|[一二三四五六七八九十]{1,3})\s*(?:岁|上下|左右|来岁|出头|开外)", t)
    age = _cn_num(m.group(1)) if m else 0
    if not age:
        if re.search(r"儿童|孩童|稚|幼童|垂髫|小娃", s):
            age = 8
        elif re.search(r"老者|老翁|老人|白发|苍老|暮年|妪|翁", s):
            age = 70
        elif re.search(r"少年", s):
            age = 14
        elif re.search(r"少女", s):
            age = 15
        elif re.search(r"青年|年轻", s):
            age = 24
        elif re.search(r"中年", s):
            age = 42

    female = (g == "女")
    if age:
        if age <= 9:
            return "儿童女" if female else "儿童男"
        if age <= 12:
            return "少女" if female else "少年男"
        if age <= 19:
            return "少女" if female else "少年男B"
        if age <= 29:
            return "青年女" if female else "青年男"
        if age <= 55:
            return "中年女" if female else "中年男"
        return "老年女" if female else "老年男"
    return "青年女" if female else "青年男"


def _dub_speakers(acts):
    """按首次出现顺序列出说话人，带性别提示。"""
    out, seen = [], set()
    for a in acts:
        for s in a["shots"]:
            sp = (s.get("speaker") or "").strip()
            if not sp or sp in seen:
                continue
            seen.add(sp)
            out.append({"name": sp, "gender": _dub_gender(s.get("desc")),
                        "desc": (s.get("desc") or "").strip()})
    return out


def _dub_ref_pool(key):
    """同一份预设素材里、同声型且是普通话的候选参考（用于第二个角色不撞音）。"""
    try:
        p = os.path.join(DUB_REF, "预设", "_清单.json")
        man = json.load(open(p, encoding="utf-8"))
        items = man.get("items") or []
    except Exception:
        return []
    pool = [x for x in items if x.get("preset") == key and x.get("dialect") == "普通话"]
    return [x.get("name") for x in pool if x.get("name")]


def _dub_seed(acts, jp=None):
    """给还没登记的说话人按「声型预设」分配音色，并落盘记住。

    声型从音色定义里读（十一二岁少年 → 少年男），比原来按性别随机抓一个稳：
    同一角色在整集/全集里音色不变，不同角色也不会共用一个嗓子。
    engine=vox 的声型会把参考音频、参考原文、cfg/steps/seed、音高基准一起写进去，
    这样配音台拿到的是一整套固定的克隆条件，而不是只有一个音色名。
    """
    mp = _dub_map(jp)
    sps = _dub_speakers(acts)
    presets = _dub_presets()
    used = set()
    for v in mp.values():
        if isinstance(v, dict):
            if v.get("ref"):
                used.add(os.path.basename(str(v["ref"])))
            if v.get("voice"):
                used.add(v["voice"])
    changed = False
    for sp in sps:
        name = sp["name"]
        key = _dub_preset_of(name, sp.get("desc"))
        pre = presets.get(key) or presets.get("青年男") or {}
        vox = (pre.get("engine") == "vox") and pre.get("ref")
        cur = mp.get(name)
        if isinstance(cur, dict) and cur.get("voice"):
            # 预设升级（换成参考音频了）时跟预设走，其余保留人工设定
            upgraded = (cur.get("preset") == key) and vox and not cur.get("ref")
            if not upgraded:
                continue
        if vox:
            ref = pre["ref"]
            stem = pre.get("voice") or os.path.splitext(os.path.basename(ref))[0]
            # 同声型第二个人：从素材池里换一条，别让两个角色共用一个嗓子
            if stem in used:
                pool = _dub_ref_pool(key)
                alt = next((x for x in pool if x not in used and x != stem), None)
                if alt:
                    stem = alt
                    ref = "预设/%s.wav" % alt
                else:
                    pool2 = [x for k2, v2 in presets.items() if v2.get("engine") == "vox"
                             for x in [v2.get("voice")] if x and x not in used]
                    if pool2:
                        stem = pool2[0]
                        ref = "预设/%s.wav" % stem
            mp[name] = dict(cur or {}, engine="vox", voice=stem, ref=ref,
                            ref_text=pre.get("ref_text") or "",
                            cfg=float(pre.get("cfg") or 3.0),
                            steps=int(pre.get("steps") or 16),
                            seed=pre.get("seed"), f0=float(pre.get("f0") or 0),
                            rate=pre.get("rate") or "+0%", preset=key)
            used.add(stem)
        else:
            voice = pre.get("voice")
            if voice and voice in used:
                g = sp["gender"] or ("女" if key.endswith("女") else "男")
                pool = DUB_POOL_F if g == "女" else DUB_POOL_M
                alt = next((v for v in pool if v not in used), None)
                if alt:
                    voice = alt
            if not voice:
                voice = DUB_DEFAULT_MAP["_default"]["voice"]
            mp[name] = dict(cur or {}, engine=pre.get("engine") or "edge",
                            voice=voice,
                            rate=pre.get("rate") or DUB_CHAR_RATE,
                            preset=key)
            used.add(voice)
        changed = True
    if changed:
        _dub_save_map(mp, jp)
    return mp


# 拼轨采样率必须与 VoxCPM2 的输出对齐（worker 报 sr=48000）。
# 原来写 24000：单句试听放的是 48k 原文件，整集却被 ffmpeg 重采样到 24k 再拼，
# 两条链路听感不一致，用户 11-24 直接听出来了。24k 对当前模型的内容带宽几乎无损
# （实测 >10kHz 能量只占 0.0x%），但没必要留这个变量 —— 换模型/换素材就吃亏。
DUB_SR = 48000
DUB_LEAD = 0.20      # 句首留白
DUB_TAIL = 0.20      # 句尾留白
DUB_MIN_SHOT = 0.9   # 纯画面镜最短
# 严格模式下允许的最大加速倍率。1.3 是 ffmpeg atempo 的重灾区：
# 尾音碎、气声金属化、齿音发散，用户 11-24 判定「批量出来的音色比单条差很多」。
# 实测 1.08 以内基本听不出，所以默认压到 1.08；装不下的句子宁可报溢出，不要硬压。
DUB_CAP = 1.08
# 参考音频一律原样克隆，禁止任何移调/拉伸（用户 11-24 明确要求，已写进代码硬约束）。
# 之前用 rubberband 把参考整条挪到「设计音高」，等于改了人家录的音色：
# 共振峰一挪就发毛发闷，20 条清晰素材全糊了，而且声纹也跟着漂。
# 移调实现已物理删除（见 _dub_ref_at / _dub_pitch_to 的空壳说明）。
# 正确做法是「一条素材 = 一个角色」，要年龄感就换素材，不调音高。
DUB_REF_RAW = True   # 仅作标记保留，无任何分支读取它


def _dub_dir():
    d = os.path.join(HERE, DUB_SUB)
    os.makedirs(d, exist_ok=True)
    return d


try:
    app.mount("/assets_dub", StaticFiles(directory=_dub_dir()), name="assets_dub")
except Exception as _e:
    print("[warn] assets_dub 挂载失败：", _e)


def _dub_tts():
    """延迟导入 edge-tts；没装返回 None，接口给可读提示而不是 500。"""
    try:
        import edge_tts
        return edge_tts
    except Exception:
        return None


def _dub_map_path(jp=None):
    """音色表按剧集隔离：不同 IP 的「旁白」不该共用一个嗓子。

    以前只有全局 config/dub_settings.json，某部剧的「旁白」设定会把
    断玉钩的旁白直接顶掉 —— 配音台上看着对，出来是另一个剧的音色。
    """
    if jp:
        try:
            return os.path.join(os.path.dirname(os.path.abspath(jp)), "_配音音色表.json")
        except Exception:
            pass
    return DUB_CFG


def _dub_map(jp=None):
    if jp:
        p = _dub_map_path(jp)
        try:
            if os.path.isfile(p):
                d = json.load(open(p, encoding="utf-8")) or {}
                if isinstance(d.get("map"), dict) and d["map"]:
                    return dict(d["map"])
        except Exception:
            pass
        # 这个包还没有自己的音色表：只带一个默认值，具体角色交给 _dub_seed 按声型分。
        # 不能回落到全局表 —— 那边的「旁白」是别的 IP 的设定，会直接顶掉本集旁白。
        return {"_default": dict(DUB_DEFAULT_MAP["_default"])}
    try:
        if os.path.isfile(DUB_CFG):
            d = json.load(open(DUB_CFG, encoding="utf-8")) or {}
            if isinstance(d.get("map"), dict) and d["map"]:
                return dict(d["map"])
    except Exception:
        pass
    return dict(DUB_DEFAULT_MAP)


def _dub_save_map(m, jp=None):
    try:
        p = _dub_map_path(jp)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        json.dump({"map": m}, open(p, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        return True
    except Exception:
        return False


def _dub_rate(x, dflt="+10%"):
    s = str(x or "").strip()
    return s if re.match(r"^[+-]\d{1,3}%$", s) else dflt


def _dub_pick_json(root):
    """剧集目录里挑一份「最像整集」的分镜 JSON（复用主流程的 _pick_json）。"""
    p, _d = _pick_json(root)
    return p or ""


def _ep_root():
    return STATE.get("root") or DEFAULT_ROOT


# 配音台要读的两套时间片头：
#   ① 05 老版式（英文/短版）：`镜头1[0.0-1.4秒]`
#   ② 06 中文六段版式：`【1.0-4.0s 标签】`
_DUB_HEAD = re.compile(
    r"^(?:镜头(\d+)\[([\d.]+)-([\d.]+)秒\]"
    r"|【([\d.]+)-([\d.]+)s\s*([^】]*)】)", re.M)
# 06 版式说话人：`画外音，角色甲（音色一）道：` / `笑着，角色乙（音色二）道：`
# 名字里要排掉逗号冒号，否则会把「画外音，」一起吞进去
_DUB_WHO_CN = re.compile(r"([^\s，,。：:]{1,10})（音色([一二三四五六七八九十]+)）道")
# 06 中文版式的时间片头（单独一条，回写时间时要用到标签原文）
_CN_HEAD = re.compile(r"【([\d.]+)-([\d.]+)s\s*([^】]*)】")


def _dub_set_time(p, idx, t0, t1):
    """把第 idx 个时间片的时间改掉，05/06 两套版式都认。

    `_dub_worker` 重排镜头后要把新时间写回去，原来只认 `镜头N[a-b秒]`，
    中文版式的包改完等于没改 —— 音轨按新时间排，画面还按老时间切。
    """
    def fp(x):
        return "0" if abs(x) < 1e-9 else "%.1f" % x

    pat = re.compile(r"(?m)^镜头%d\[[\d.]+-[\d.]+秒\]" % idx)
    if pat.search(p):
        return pat.sub("镜头%d[%s-%s秒]" % (idx, fp(t0), fp(t1)), p, count=1)

    n = [0]

    def rep(m):
        n[0] += 1
        if n[0] != idx:
            return m.group(0)
        # 中文版式全文都写「0.0-1.4s」，这里也保持一位小数，别冒出个「0-」
        return "【%.1f-%.1fs %s】" % (t0, t1, m.group(3).strip())

    return _CN_HEAD.sub(rep, p)


def _dub_parse(json_path):
    """把「幕 → 镜头 → 台词」还原出来：时间戳只存在于 prompt 文本里。

    两套版式都要认，否则中文版式的包在配音台上是 0 句。
    """
    data = json.load(open(json_path, encoding="utf-8"))
    acts = []
    for a in data.get("acts", []):
        p = a.get("prompt") or ""
        heads = list(_DUB_HEAD.finditer(p))
        shots = []
        for i, h in enumerate(heads):
            blk = p[h.end():heads[i + 1].start() if i + 1 < len(heads) else len(p)]
            if h.group(1) is not None:
                idx, t0, t1 = int(h.group(1)), float(h.group(2)), float(h.group(3))
            else:
                # 中文版式没有镜头号，按出现顺序编
                idx, t0, t1 = i + 1, float(h.group(4)), float(h.group(5))
            m = re.search(r"<d>\[Chinese\](.*?)</d>", blk, re.S)
            sp = ""
            desc = ""
            if m:
                # 形如「台词：画外，S10 旁白（三十岁女性，中低音域…）说道：」
                ms = re.search(r"台词：(?:画外，)?S\d+\s+(\S+?)（([^）]*)）", blk)
                if ms:
                    sp, desc = ms.group(1), ms.group(2)
                else:
                    # 06 版式：说话人在 <d> 之前那一句里
                    mc = _DUB_WHO_CN.search(blk[:m.start()])
                    if mc:
                        sp, tone = mc.group(1), mc.group(2)
                        # 「音色一」三个字判不出男女，把这一幕的音色定义全文当描述取回去，
                        # 自动分配才会把「十一二岁少年」分到男声而不是女声
                        md = re.search(r"(?:画外)?音色定义（音色%s）：([^\n]+)" % tone, p)
                        desc = md.group(1).strip() if md else ("音色" + tone)
                    else:
                        sp = "旁白"
            shots.append({"idx": idx, "t0": t0,
                          "t1": t1, "speaker": sp,
                          "desc": desc,
                          "text": m.group(1) if m else ""})
        acts.append({"no": a.get("no"), "title": a.get("title") or "",
                     "dur": max([s["t1"] for s in shots] or [0]), "shots": shots})
    return data, acts


def _dub_sync_tags(a):
    """按顺序把 dialogue 的 text 灌回 prompt 里的 <d>（个数相同才动，不等就不碰）。
       编辑抽屉按数组存台词，配音台按 <d> 读台词，两边必须一致。"""
    p = a.get("prompt") or ""
    tags = list(re.finditer(r"<d>\[([^\]]*)\]((?:(?!</d>).)*)</d>", p, re.S))
    dlg = a.get("dialogue") or []
    if not tags or len(tags) != len(dlg):
        return 0
    out, last, n = [], 0, 0
    for m, d in zip(tags, dlg):
        tx = str((d or {}).get("text") if isinstance(d, dict) else d or "")
        if not tx:
            continue
        out.append(p[last:m.start(2)])
        out.append(tx)
        last = m.end(2)
        n += 1
    out.append(p[last:])
    a["prompt"] = "".join(out)
    return n


def _dub_set_act(a, lines):
    """把 {镜头号: 新台词} 写进这一幕：
       ① prompt 里该镜头块内的 <d>[语言]…</d> 换掉 ② dialogue 数组同步。
       两处必须同时改 —— 配音台读 <d>，编辑抽屉读 dialogue，只改一处就会分叉。"""
    p = a.get("prompt") or ""
    heads = list(re.finditer(r"^镜头(\d+)\[([\d.]+)-([\d.]+)秒\]", p, re.M))
    if not heads:
        return 0
    # 切成 [标题行, 正文, 镜头号]，改完再拼回去 —— 原地替换会因长度变化把后面的偏移搞乱
    segs = []
    for i, h in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(p)
        segs.append([p[h.start():h.end()], p[h.end():end], int(h.group(1))])
    pre = p[:heads[0].start()]
    hit, seq = 0, []
    for seg in segs:
        no, blk = seg[2], seg[1]
        m = re.search(r"(<d>\[[^\]]*\])(.*?)(</d>)", blk, re.S)
        if not m:
            continue
        seq.append(no)
        if no in lines:
            seg[1] = blk[:m.start(2)] + str(lines[no]) + blk[m.end(2):]
            hit += 1
    a["prompt"] = pre + "".join(hd + bd for hd, bd, _ in segs)
    # dialogue 数组按 <d> 出现顺序对齐（个数相同才动，不等就只改 prompt 不动数组）
    dlg = a.get("dialogue") or []
    if len(dlg) == len(seq):
        for k, no in enumerate(seq):
            if no in lines and isinstance(dlg[k], dict):
                dlg[k]["text"] = str(lines[no])
    return hit


def _dub_pcm(path):
    """任何音频 → DUB_SR 单声道 float32（ffmpeg 解码，避免给 TTS 引音频库）。"""
    import numpy as np
    r = subprocess.run([_ffmpeg_bin(), "-v", "error", "-i", path, "-f", "s16le",
                        "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(DUB_SR), "-"],
                       capture_output=True)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or b"").decode("utf-8", "ignore")[:200])
    return np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def _dub_say(text, voice, rate, mp3):
    """合成一句到 mp3（同文本+音色+语速命中缓存）。"""
    key = hashlib.md5(("%s|%s|%s" % (text, voice, rate)).encode("utf-8")).hexdigest()[:20]
    dst = os.path.join(_dub_dir(), key + ".mp3")
    if os.path.isfile(dst) and os.path.getsize(dst) > 1024:
        return dst, True
    et = _dub_tts()
    if not et:
        raise RuntimeError("缺依赖 edge-tts。用程序里的 Python 装：python -m pip install edge-tts")
    tmp = dst + ".part"
    try:
        asyncio.run(et.Communicate(text, voice, rate=rate).save(tmp))
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass
    return dst, False


@app.get("/api/dub/status")
def api_dub_status():
    return {"ok": True, "tts": bool(_dub_tts()), "voices": DUB_VOICES,
            "map": _dub_map(), "state": DUB, "dir": _dub_dir()}


@app.get("/api/dub/voices")
def api_dub_voices():
    return {"ok": True, "voices": DUB_VOICES, "map": _dub_map()}


@app.get("/api/dub/presets")
def api_dub_presets():
    """声型预设表：分镜导入后按音色描述自动归到这里的一档。"""
    return {"ok": True, "presets": _dub_presets(), "path": DUB_PRESET_CFG}


@app.get("/api/dub/vox")
def api_dub_vox(warm: int = 0):
    """本地 VoxCPM2 状态；warm=1 时顺手把模型加载进显存。"""
    installed = _vox_ok()
    if warm and installed:
        _vox_warm()
    return {"ok": True, "installed": installed, "ready": bool(VOX["ready"]),
            "sr": VOX["sr"], "err": VOX["err"], "model": VOX_MODEL}


@app.get("/api/dub/refs")
def api_dub_refs():
    """参考音色音频。预设库在 config/dub_refs/预设/，一并列出来。"""
    d = _vox_ref_dir()
    out = []
    try:
        man = json.load(open(os.path.join(d, "预设", "_清单.json"), encoding="utf-8"))
        meta = {x["name"]: x for x in (man.get("items") or [])}
    except Exception:
        meta = {}
    for f in sorted(os.listdir(d)):
        p = os.path.join(d, f)
        if os.path.isdir(p):
            for g in sorted(os.listdir(p)):
                if os.path.splitext(g)[1].lower() not in (".wav", ".mp3", ".m4a", ".flac", ".ogg"):
                    continue
                q = os.path.join(p, g)
                stem = os.path.splitext(g)[0]
                m = meta.get(stem) or {}
                out.append({"name": f + "/" + g, "size": os.path.getsize(q),
                            "secs": m.get("secs") or round(_dub_pcm_secs(q), 2),
                            "preset": m.get("preset"), "dialect": m.get("dialect"),
                            "f0": m.get("f0")})
            continue
        if os.path.splitext(f)[1].lower() not in (".wav", ".mp3", ".m4a", ".flac", ".ogg"):
            continue
        try:
            secs = round(_dub_pcm_secs(p), 2)
        except Exception:
            secs = 0.0
        out.append({"name": f, "size": os.path.getsize(p), "secs": secs})
    return {"ok": True, "dir": d, "files": out}


@app.post("/api/dub/ref_upload")
def api_dub_ref_upload(req: dict):
    """收一段参考音频（base64），存进 config/dub_refs。"""
    import base64
    raw = str(req.get("data") or "")
    if not raw:
        return {"ok": False, "msg": "没有音频数据"}
    if raw.startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]
    try:
        blob = base64.b64decode(raw)
    except Exception:
        return {"ok": False, "msg": "音频解码失败"}
    if len(blob) > 60 * 1024 * 1024:
        return {"ok": False, "msg": "音频超过 60MB，换短一点的"}
    name = re.sub(r'[\\/:*?"<>|\s]+', "_", os.path.basename(str(req.get("name") or "参考音色.wav")))
    ext = os.path.splitext(name)[1].lower()
    if ext not in (".wav", ".mp3", ".m4a", ".flac", ".ogg"):
        name += ".wav"
    d = _vox_ref_dir()
    p = os.path.join(d, name)
    with open(p, "wb") as f:
        f.write(blob)
    try:
        secs = round(_dub_pcm_secs(p), 2)
    except Exception:
        try:
            os.remove(p)
        except Exception:
            pass
        return {"ok": False, "msg": "这段音频解不开，换 wav/mp3 试试"}
    if secs < 2.0:
        return {"ok": True, "name": name, "secs": secs,
                "msg": "参考音频只有 %.1f 秒，建议 5–20 秒，太短音色不稳" % secs}
    return {"ok": True, "name": name, "secs": secs, "msg": ""}


@app.post("/api/dub/ref_delete")
def api_dub_ref_delete(req: dict):
    name = os.path.basename(str(req.get("name") or ""))
    p = os.path.join(_vox_ref_dir(), name)
    if name and os.path.isfile(p):
        try:
            os.remove(p)
        except Exception as e:
            return {"ok": False, "msg": str(e)[:120]}
    return {"ok": True}


@app.post("/api/dub/plan")
def api_dub_plan(req: dict):
    """扫一遍剧集：每句台词 + 说话人 + 现有镜头时长（不合成）。"""
    root = str(req.get("root") or "").strip() or _ep_root()
    jp = str(req.get("json") or "").strip()
    if jp and os.path.isfile(jp):
        pass
    else:
        jp = _dub_pick_json(root) if root and os.path.isdir(root) else ""
    if not jp or not os.path.isfile(jp):
        return {"ok": False, "msg": "这个目录里没找到带 acts 的分镜 JSON"}
    try:
        data, acts = _dub_parse(jp)
    except Exception as e:
        return {"ok": False, "msg": "解析失败：%s" % e}
    mp = _dub_seed(acts, jp)
    rows = []
    for a in acts:
        for s in a["shots"]:
            if not s["text"]:
                continue
            v = _dub_view(mp.get(s["speaker"]) or mp.get("_default"))
            rows.append({"act": a["no"], "title": a["title"], "shot": s["idx"],
                         "t0": s["t0"], "t1": s["t1"], "speaker": s["speaker"],
                         "text": s["text"], "voice": v["voice"], "rate": v["rate"],
                         "engine": v["engine"], "desc": v["desc"], "ref": v["ref"],
                         "target": round(max(0.0, (s["t1"] - s["t0"]) - DUB_LEAD - DUB_TAIL), 2)})
    sps = []
    for sp in _dub_speakers(acts):
        v = _dub_view(mp.get(sp["name"]))
        sps.append({"name": sp["name"], "gender": sp["gender"],
                    "voice": v["voice"], "rate": v["rate"], "engine": v["engine"],
                    "desc": v["desc"] or sp.get("desc") or "",
                    "desc_auto": sp.get("desc") or "",
                    "ref": v["ref"], "ref_text": v["ref_text"],
                    "f0": v["f0"], "cfg": v["cfg"], "steps": v["steps"],
                    "preset": (mp.get(sp["name"]) or {}).get("preset"),
                    "lines": sum(1 for r in rows if r["speaker"] == sp["name"])})
    return {"ok": True, "json": jp, "root": os.path.dirname(jp),
            "acts": len(acts), "total": round(sum(a["dur"] for a in acts), 2),
            "speakers": sps, "vox": _vox_ok(),
            "sentences": rows, "tts": bool(_dub_tts())}


@app.post("/api/dub/lines")
def api_dub_lines(req: dict):
    """配音台上直接改台词：写回分镜 JSON。
       <d> 与 dialogue 一起改，否则配音台和编辑抽屉会看到两套台词。"""
    if RENDER["running"]:
        return {"ok": False, "msg": "渲染进行中，暂不能改分镜"}
    jp = str(req.get("json") or "").strip()
    items = req.get("lines") or []
    if not jp or not os.path.isfile(jp):
        return {"ok": False, "msg": "分镜 JSON 不见了，重新扫描一下"}
    if not items:
        return {"ok": False, "msg": "没有要改的台词"}
    try:
        data = json.load(open(jp, encoding="utf-8"))
    except Exception as e:
        return {"ok": False, "msg": "读取失败：%s" % e}
    by_act = {}
    for it in items:
        try:
            no = int(it.get("act"))
            shot = int(it.get("shot"))
        except Exception:
            continue
        tx = str(it.get("text") or "").strip()
        if tx:
            by_act.setdefault(no, {})[shot] = tx
    hit, miss = 0, []
    for a in data.get("acts", []):
        no = a.get("no")
        if no not in by_act:
            continue
        n = _dub_set_act(a, by_act[no])
        hit += n
        if n < len(by_act[no]):
            miss.append(no)
    try:
        bk = _backup_json(jp)
        _write_json(jp, data)
    except Exception as e:
        return {"ok": False, "msg": "写盘失败：%s" % e}
    # 正在编辑的这份就是当前分镜 → 顺手把内存态换掉，别让画布读到旧台词
    if os.path.normpath(jp) == os.path.normpath(STATE.get("path") or ""):
        STATE["data"] = data
    return {"ok": True, "changed": hit, "total": sum(len(v) for v in by_act.values()),
            "miss": miss, "backup": os.path.basename(bk or ""),
            "msg": "已写回 %d 句%s" % (hit, ("（备份 " + os.path.basename(bk) + "）") if bk else "")}


@app.post("/api/dub/say")
def api_dub_say(req: dict):
    """单句试听：engine=edge 走内置音色，engine=vox 走本地克隆/描述音色。"""
    text = (req.get("text") or "").strip()
    if not text:
        return {"ok": False, "msg": "没有文本"}
    spec = {"engine": req.get("engine") or "edge",
            "voice": req.get("voice"), "rate": req.get("rate"),
            "desc": req.get("desc"), "ref": req.get("ref"),
            "ref_text": req.get("ref_text"), "cfg": req.get("cfg"),
            "steps": req.get("steps"), "seed": req.get("seed"),
            "speed": req.get("speed")}
    target = float(req.get("target") or 0)
    cap = float(req.get("max_speedup") or 1.0)
    try:
        r = _dub_line(text, spec, target, cap)
        url = "/assets_dub/%s?v=%d" % (os.path.basename(r["file"]),
                                       int(os.path.getmtime(r["file"])))
        sec = r["secs"] or _dub_pcm_secs(r["file"])
        out = {"ok": True, "url": url, "seconds": round(sec, 2), "cached": r["hit"],
               "engine": spec["engine"], "path": os.path.abspath(r["file"])}
        if r.get("vox"):
            out.update({"raw": r["vox"].get("raw"), "speed": r["vox"].get("speed"),
                        "overflow": r["vox"].get("overflow")})
        return out
    except Exception as e:
        return {"ok": False, "msg": str(e)[:300]}


# ---- VoxCPM2 本地配音：参考音频克隆 / 文字描述音色（常驻 worker，跑在 ComfyUI 的 venv 里）----
# 通过环境变量指定：VOX_PY = 带 VoxCPM2 依赖的 python，VOX_MODEL = VoxCPM2 权重目录
VOX_PY = os.environ.get("VOX_PY", "")
VOX_WORKER = os.path.join(HERE, "tools", "tts_voxcpm_worker.py")
VOX_MODEL = os.environ.get("VOX_MODEL", "")
DUB_REF = os.path.join(HERE, "config", "dub_refs")
VOX = {"proc": None, "ready": False, "sr": 0, "err": "", "q": None,
       "lock": threading.RLock(), "logf": None}


def _vox_ref_dir():
    os.makedirs(DUB_REF, exist_ok=True)
    return DUB_REF


def _vox_ok():
    return (os.path.isfile(VOX_PY) and os.path.isfile(VOX_WORKER)
            and os.path.isdir(VOX_MODEL))


def _vox_start():
    """起常驻进程；stderr 落日志文件，stdout 由读线程塞队列（避免管道写满卡死）。"""
    import queue
    if not _vox_ok():
        raise RuntimeError("VoxCPM2 未就绪（缺 %s / %s / %s）"
                           % (VOX_PY, VOX_WORKER, VOX_MODEL))
    logp = os.path.join(_dub_dir(), "_vox_worker.log")
    f = open(logp, "a", encoding="utf-8", errors="ignore")
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    # 并发请求可能同时走到这里，先收掉上一个，否则会留下两个 worker 抢同一块显存
    old = VOX.get("proc")
    if old is not None and old.poll() is None:
        try:
            old.terminate()
            old.wait(timeout=5)
        except Exception:
            pass
    p = subprocess.Popen([VOX_PY, "-u", VOX_WORKER],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=f, cwd=os.path.dirname(VOX_WORKER), env=env,
                         text=True, encoding="utf-8", bufsize=1)
    q = queue.Queue()
    VOX.update(proc=p, q=q, err="", logf=f, ready=False, sr=0)

    def _reader():
        for line in p.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                q.put(json.loads(line))
            except Exception:
                continue
    threading.Thread(target=_reader, daemon=True).start()
    print("[vox] worker 已启动 pid=%d" % p.pid)
    return p


def _vox_call(req, timeout=1800):
    """发一条请求，等对应 id 的回包。"""
    import queue
    with VOX["lock"]:
        p = VOX["proc"]
        if p is None or p.poll() is not None:
            p = _vox_start()
        req = dict(req)
        rid = req.get("id") or ("%d" % time.time_ns())
        req["id"] = rid
        try:
            p.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            p.stdin.flush()
        except Exception as e:
            VOX["proc"] = None
            raise RuntimeError("worker 写管道失败：%s" % e)
        t0 = time.time()
        while True:
            left = timeout - (time.time() - t0)
            if left <= 0:
                raise RuntimeError("VoxCPM2 超时（%d 秒）" % timeout)
            try:
                msg = VOX["q"].get(timeout=min(left, 5))
            except queue.Empty:
                if p.poll() is not None:
                    VOX["proc"] = None
                    raise RuntimeError("VoxCPM2 进程退出了，看 _vox_worker.log")
                continue
            if msg.get("id") != rid:
                continue
            if msg.get("loaded") is not None:
                VOX["ready"] = bool(msg.get("loaded"))
                VOX["sr"] = msg.get("sr") or 0
            if not msg.get("ok"):
                VOX["err"] = msg.get("error") or ""
                raise RuntimeError(msg.get("error") or "VoxCPM2 出错")
            return msg


def _vox_warm():
    """预加载模型（第一次合成要等十几秒，先热起来）。"""
    try:
        _vox_call({"cmd": "load", "model": VOX_MODEL}, timeout=900)
        VOX["ready"] = True
        return True, ""
    except Exception as e:
        VOX["err"] = str(e)
        return False, str(e)


def _dub_view(spec):
    """把音色设定归一成可比较的字典。"""
    spec = spec or {}
    return {
        "engine": "vox" if (spec.get("engine") == "vox") else "edge",
        "voice": spec.get("voice") or DUB_DEFAULT_MAP["_default"]["voice"],
        "rate": _dub_rate(spec.get("rate"), DUB_DEFAULT_MAP["_default"]["rate"]),
        "desc": str(spec.get("desc") or "").strip(),
        "ref": str(spec.get("ref") or "").strip(),
        "ref_text": str(spec.get("ref_text") or "").strip(),
        "cfg": float(spec.get("cfg") or 2.0),
        "steps": int(spec.get("steps") or 10),
        "speed": max(0.5, min(2.0, float(spec.get("speed") or 1.0))),
        "seed": spec.get("seed"),
        # 角色音高基准（Hz）：只记录「这条参考本身多高」，用于挑 take 时判跑偏。
        # 不再把句子拉到这里 —— 移调会改音色（DUB_REF_RAW）。
        "f0": float(spec.get("f0") or 0) or 0.0,
    }


VOX_CACHE_VER = "v2-48k"


def _vox_meta_path(wav):
    return os.path.splitext(wav)[0] + ".meta"


def _vox_meta_read(wav):
    try:
        p = _vox_meta_path(wav)
        if os.path.isfile(p):
            return json.load(open(p, encoding="utf-8")) or {}
    except Exception:
        pass
    return {}


def _vox_meta_write(wav, d):
    try:
        json.dump(d, open(_vox_meta_path(wav), "w", encoding="utf-8"),
                  ensure_ascii=False)
    except Exception:
        pass


def _vox_say(text, spec, target=0.0, cap=1.0):
    """合成一句到 wav。同文本+音色设定+目标时长命中缓存。

    注意：缓存命中时必须报「文件真实的变速倍率」，不能拿配置里的 speed 顶替。
    原来命中分支返回 v["speed"]（恒为 1.0），报告里一整列 speed 都是假的，
    「到底压没压过」根本看不出来 —— 用户 11-24 就是被这一列误导的。
    现在生成时把真实 speed/raw 写进同名 .meta 边车，命中时读回来。
    """
    v = _dub_view(spec)
    ref = v["ref"]
    if ref and not os.path.isabs(ref):
        ref = os.path.join(_vox_ref_dir(), ref)
    ref_ok = ref if (ref and os.path.isfile(ref)) else ""
    # desc 不进缓存键：它只当备注，不参与合成，改备注不该触发重新合成
    # v2：旧缓存在磁盘上没有 .meta，真实的 atempo 倍率无从得知（报告里 speed 列是假的）。
    # 与其带着一列猜的数字继续用，不如让它们整体失效重出一次 —— 一次性代价，之后都可查。
    key = hashlib.md5(("%s|%s|%s|%s|%.2f|%d|%s|%.2f|%.2f|%.2f"
                       % (VOX_CACHE_VER, text, ref_ok, v["ref_text"], v["cfg"],
                          v["steps"], v["seed"], target, cap, v["speed"])).encode("utf-8")).hexdigest()[:20]
    dst = os.path.join(_dub_dir(), "vox_" + key + ".wav")
    if os.path.isfile(dst) and os.path.getsize(dst) > 2048:
        secs = round(_dub_pcm_secs(dst), 3)
        m = _vox_meta_read(dst)
        spd = m.get("speed")
        return {"wav": dst, "secs": secs, "hit": True,
                "speed": spd if spd is not None else None,
                "speed_known": spd is not None,
                "raw": float(m.get("raw") or secs), "overflow": 0.0}
    r = _vox_call({"cmd": "say", "text": text, "desc": v["desc"], "ref": ref_ok,
                   "ref_text": v["ref_text"], "cfg": v["cfg"], "steps": v["steps"],
                   "seed": v["seed"], "out": dst, "target": float(target or 0),
                   "max_speedup": float(cap or 1.0), "min_speed": float(v["speed"])})
    r["hit"] = False
    r["speed_known"] = True
    _vox_meta_write(dst, {"speed": r.get("speed"), "raw": r.get("raw"),
                          "secs": r.get("secs"), "cap": float(cap or 0),
                          "target": float(target or 0), "sr": r.get("sr")})
    return r


def _rate_mul(rate):
    """把 '+12%' 转成 1.12。"""
    m = re.match(r"^([+-]?)(\d{1,3})%$", str(rate or "").strip())
    if not m:
        return 1.0
    v = int(m.group(2)) / 100.0
    return 1.0 - v if m.group(1) == "-" else 1.0 + v


def _mul_rate(mul):
    pct = int(round((mul - 1.0) * 100))
    return "%+d%%" % max(-50, min(100, pct))


def _dub_say_fit(text, voice, rate, target, cap=DUB_CAP):
    """内置音色也按时长适配：先按表里的语速合成，超了就按目标抬语速重来（最多两轮）。"""
    mp3, hit = _dub_say(text, voice, rate, None)
    if target <= 0:
        return mp3, hit, rate
    try:
        dur = _dub_pcm_secs(mp3)
    except Exception:
        return mp3, hit, rate
    if dur <= target * 1.02:
        return mp3, hit, rate
    best = (mp3, hit, rate, dur)
    mul = _rate_mul(rate)
    for _ in range(2):
        if dur <= target * 1.02 or mul >= cap - 0.005:
            break
        x = min(dur / target, cap / mul)
        if x <= 1.02:
            break
        mul = min(cap, mul * x)
        rt = _mul_rate(mul)
        cur, h = _dub_say(text, voice, rt, None)
        try:
            d = _dub_pcm_secs(cur)
        except Exception:
            break
        if d < best[3]:
            best = (cur, h, rt, d)
        if d >= dur:
            break
        dur = d
    return best[0], best[1], best[2]


def _dub_line(text, spec, target=0.0, cap=1.0):
    """按说话人的引擎设置合成一句，返回统一结构。"""
    v = _dub_view(spec)
    if v["engine"] == "vox":
        r = _vox_say(text, v, target, cap)
        return {"file": r["wav"], "secs": float(r.get("secs") or 0), "hit": bool(r.get("hit")),
                "vox": r, "voice": "VoxCPM2", "rate": "%+d%%" % int(round((float(r.get("speed") or 1) - 1) * 100))}
    mp3, hit, rate = _dub_say_fit(text, v["voice"], v["rate"], target, cap)
    return {"file": mp3, "secs": 0.0, "hit": hit, "vox": None,
            "voice": v["voice"], "rate": rate}


def _dub_vox_best(text, spec, target, cap, f0t=0.0, tries=3, tol=1.5):
    """同一句换 seed 重生，挑音高最贴角色基准的那一条。

    克隆的飘移来自采样，不是参考本身 —— 硬用整句移调压回去会带金属感。
    先换 seed 选 take，大多数句子能在 1.5 半音内，剩下的再小幅修。
    """
    import math
    seed0 = _dub_view(spec).get("seed")
    try:
        seed0 = int(seed0)
    except (TypeError, ValueError):
        seed0 = 12345
    best = None
    for i in range(max(1, tries)):
        sp = spec if i == 0 else dict(spec, seed=seed0 + 7919 * i)
        r = _dub_line(text, sp, target, cap)
        dev = 0.0
        if f0t:
            cur = _dub_fix_octave(_dub_median_f0(r["file"]), f0t)
            if cur:
                dev = abs(12.0 * math.log(f0t / cur, 2))
        if best is None or dev < best[1]:
            best = (r, dev)
            r["take"] = i
            r["dev"] = round(dev, 2)

        if not f0t or dev <= tol:
            break
    return best[0]


def _dub_pcm_secs(path):
    """精确时长：解码成 16bit 单声道数一遍字节（ffmpeg 的 time= 行在静音段会缺）。"""
    r = subprocess.run([_ffmpeg_bin(), "-v", "error", "-i", path, "-f", "s16le",
                        "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(DUB_SR), "-"],
                       capture_output=True)
    return len(r.stdout) / float(DUB_SR * 2)


def _dub_ref_at(ref, target=0.0, max_semi=8.0):
    """已废弃：返回参考音频原路径，一个字符都不改。

    历史（别再走回头路）：这里曾经用 rubberband 把参考整条移调到「设计音高」，
    再拿派生文件去克隆。用户 11-24 的判定是「完全是噪音、全听不清楚了」——
    参考一被移调，共振峰移位、瞬态被抹平，音色就废了。移调代码已物理删除，
    只留这个空壳挡旧调用点。要换音高只能换素材（库里有五档原始音高）。
    """
    return ref


def _dub_median_f0(path):
    """自相关测中位基频（浊音帧）。测不出返回 0。

    用 16k 解码：克隆结果的飘移集中在 100-500Hz，16k 足够，且比 24k 快一倍。
    """
    import numpy as np
    r = subprocess.run([_ffmpeg_bin(), "-v", "error", "-i", path, "-f", "s16le",
                        "-acodec", "pcm_s16le", "-ac", "1", "-ar", "16000", "-"],
                       capture_output=True)
    a = np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    if len(a) < 2000:
        return 0.0
    sr, win, hop, out = 16000, 800, 400, []
    for i in range(0, len(a) - win, hop):
        f = a[i:i + win]
        if np.sqrt(np.mean(f ** 2)) < 0.010:
            continue
        f = f - f.mean()
        ac = np.correlate(f, f, "full")[win - 1:]
        lo, hi = int(sr / 500), int(sr / 70)
        if hi >= len(ac):
            continue
        pk = int(np.argmax(ac[lo:hi])) + lo
        if ac[pk] > 0.3 * ac[0]:
            out.append(sr / pk)
    return round(float(np.median(out)), 1) if out else 0.0


def _dub_fix_octave(cur, target):
    """自相关测音高常把「两个周期」当成一个基音，结果正好低一个八度。

    已知目标音高时可以直接判：测出来只有目标的一半左右 → 乘 2；
    测出来是目标的两倍左右 → 除 2。不做这步，「选最贴基准的 take」
    会专门挑到误判成低八度的那条，越选越错。
    """
    if not cur or not target:
        return cur
    if cur < target * 0.62:
        return cur * 2.0
    if cur > target * 1.9:
        return cur / 2.0
    return cur


def _dub_pitch_to(path, target=0.0, max_semi=6.0):
    """已废弃：原样返回 (路径, 0.0)，绝不整句移调。

    历史：这里曾对合成结果逐句 rubberband 移调，把跑偏的句子「掰」回基准音高。
    用户 11-24 判定「完全是噪音」。音高一致改用「换 seed 选 take」保证 ——
    只挑本来就在音区里的那条，而不是把不在的那条硬拽回来。
    """
    return path, 0.0


def _dub_worker(jp, out_prefix, rate_force, mapping, strict=True, cap=DUB_CAP, targets=None):
    import numpy as np
    targets = targets or {}
    try:
        data, acts = _dub_parse(jp)
        total_dur = sum(a["dur"] for a in acts)
        track = np.zeros(int(total_dur * DUB_SR) + DUB_SR, dtype=np.float32)
        report, warn = [], []
        # 「全部合成并重排」会把压短后的镜头写回 JSON。再拿它当输入就是第二遍压，
        # 镜头越点越短、atempo 越来越狠（用户 11-24 连点三次，A1 从 1.60s 压到 1.00s，
        # 目标秒从 1.20 掉到 0.60，9 句被压到 1.3 倍）。这里只警告不阻断，方向盘留给人。
        if os.path.basename(jp).startswith("_配音"):
            warn.append("这次的输入 %s 是上一轮的重排产物：在它上面再压一轮，"
                        "镜头会越点越短、变速越来越狠。要重跑请回到原始分镜 JSON。"
                        % os.path.basename(jp))
        # 每幕在全片里的起始偏移，必须先算好。
        # 原来是「循环里 cursor += 每幕时长」，缩进落在 for 之后只加了一次，
        # 结果 36 句台词全堆在第 1-2 秒，后面 150 秒一片静音。
        _off, _acc = {}, 0.0
        for a in acts:
            _off[a["no"]] = _acc
            _acc += a["dur"]
        todo = [(a, s) for a in acts for s in a["shots"] if s["text"]]
        DUB.update(total=len(todo), done=0, step="开始合成")
        for a, s in todo:
            spec = mapping.get(s["speaker"]) or mapping.get("_default") or {}
            if rate_force:
                spec = dict(spec, rate=rate_force)
                if _dub_view(spec)["engine"] == "vox":
                    spec["speed"] = _rate_mul(rate_force)
            shot_span = s["t1"] - s["t0"]
            # 优先用界面上手填的「目标时长」，其次按镜头时长自动算
            t_key = "%s|%s" % (a["no"], s["idx"])
            custom = targets.get(t_key)
            if custom not in (None, ""):
                try:
                    target = max(0.0, float(custom))
                except Exception:
                    target = 0.0
            else:
                target = max(0.0, shot_span - DUB_LEAD - DUB_TAIL) if strict else 0.0
            _v0 = _dub_view(spec)
            if _v0["engine"] == "vox" and _v0["ref"] and _v0["f0"]:
                _sref = _dub_ref_at(_v0["ref"], _v0["f0"])
                if _sref != _v0["ref"]:
                    spec = dict(spec, ref=_sref)
            if _v0["engine"] == "vox" and _v0["f0"]:
                r = _dub_vox_best(s["text"], spec, target, cap, f0t=_v0["f0"])
            else:
                r = _dub_line(s["text"], spec, target, cap)
            semi = 0.0
            if r.get("vox"):
                semi_apply = _dub_view(spec)["f0"]
                if semi_apply:
                    r["file"], semi = _dub_pitch_to(r["file"], semi_apply)
            pcm = _dub_pcm(r["file"])
            dur = len(pcm) / DUB_SR
            start = _off[a["no"]] + s["t0"] + DUB_LEAD
            i0 = int(start * DUB_SR)
            i1 = min(i0 + len(pcm), len(track))
            if i1 > i0:
                # 这里原来是 np.maximum(track, pcm)：音轨是零矩阵，等于对每一句做
                # **半波整流**——负半周被整段切掉。听感是「杂音多、发毛、有嗡嗡的底噪」，
                # 实测：整集 DC 偏移 +0.007、0-20Hz 占全片能量 32%、rms 比源低 26%，
                # 而峰值不变（所以音量听着没小、却明显变脏）。正确做法是叠加。
                track[i0:i1] += pcm[:i1 - i0]
            need = dur + DUB_LEAD + DUB_TAIL
            nch = len(re.sub(r"[\s，。、；：！？…—「」『』（）()\"'.,!?;:]", "", s["text"])) or len(s["text"])
            row = {"act": a["no"], "shot": s["idx"], "speaker": s["speaker"],
                   "text": s["text"], "voice": r["voice"], "rate": r["rate"],
                   "engine": _dub_view(spec)["engine"],
                   "tts": round(dur, 2), "shot_span": round(shot_span, 2),
                   "target": round(target, 2), "chars": nch,
                   "cps": round(nch / dur, 2) if dur > 0 else 0,
                   "need": round(need, 2), "start": round(start, 2)}
            if r.get("vox"):
                row["speed"] = r["vox"].get("speed")
                row["speed_known"] = bool(r["vox"].get("speed_known"))
                row["raw"] = round(float(r["vox"].get("raw") or 0.0), 2)
                row["overflow"] = round(max(0.0, need - shot_span), 2)
                row["pitch"] = semi
                row["f0"] = _dub_view(spec)["f0"]
                row["take"] = r.get("take", 0)
                row["dev"] = r.get("dev", 0.0)
            if strict and need > shot_span + 0.02:
                # 报清楚是哪句、原速多长、压到上限还差多少 —— 光报「压到 1.3x 还差」看不出该改谁
                warn.append("ACT%s 镜%s「%s」原速 %.2fs／镜头 %.2fs：压到 %.2fx 仍差 %.2fs，"
                            "要么删字，要么把这一镜放长"
                            % (a["no"], s["idx"], (s["text"] or "")[:10], dur,
                               shot_span, cap, need - shot_span))
            report.append(row)
            DUB.update(done=DUB["done"] + 1,
                       step="合成 ACT%s 镜%s（%s）" % (a["no"], s["idx"], "缓存" if r["hit"] else "新合成"))

        DUB.update(step="拼整集音轨")
        import wave as _wv
        wav = out_prefix + ".wav"
        os.makedirs(os.path.dirname(wav), exist_ok=True)
        with _wv.open(wav, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(DUB_SR)
            seg = track[:int(total_dur * DUB_SR)]
            # 叠加后如果有两句话撞在一起，峰值可能过 1。宁可整条按比例降，也不要削波
            # ——削波同样是「杂音」，而且比降 0.5dB 难听得多。
            pk = float(np.abs(seg).max()) if seg.size else 0.0
            if pk > 1.0:
                seg = seg * (0.999 / pk)
                warn.append("有两句抢在同一个镜头上，峰值 %.2f 超了，整条按 %.2f 倍等比降幅（不削波）"
                            % (pk, 0.999 / pk))
            w.writeframes((np.clip(seg, -1, 1) * 32767).astype(np.int16).tobytes())

        DUB.update(step="按配音长度重排镜头")
        for a in acts:
            need = []
            for s in a["shots"]:
                r = [x for x in report if x["act"] == a["no"] and x["shot"] == s["idx"]]
                need.append(r[0]["need"] if r else 0.0)
            talk = [i for i, x in enumerate(need) if x > 0]
            quiet = [i for i, x in enumerate(need) if x <= 0]
            spare = a["dur"] - sum(need[i] for i in talk)
            if quiet:
                if spare < DUB_MIN_SHOT * len(quiet):
                    warn.append("ACT%s 画面镜只剩 %.2fs（%d 个），建议拆幕"
                                % (a["no"], spare, len(quiet)))
                base = sum(a["shots"][i]["t1"] - a["shots"][i]["t0"] for i in quiet) or 1.0
                for i in quiet:
                    sp = a["shots"][i]["t1"] - a["shots"][i]["t0"]
                    need[i] = max(DUB_MIN_SHOT, spare * sp / base)
            tot = sum(need) or 1.0
            need = [x * a["dur"] / tot for x in need]
            t = 0.0
            for i, (s, nd) in enumerate(zip(a["shots"], need)):
                s["t0"] = round(t, 2)
                s["t1"] = a["dur"] if i == len(a["shots"]) - 1 else round(t + nd, 2)
                t = s["t1"]
        for a, a2 in zip(data["acts"], acts):
            for s in a2["shots"]:
                a["prompt"] = _dub_set_time(a["prompt"], s["idx"], s["t0"], s["t1"])

        DUB.update(step="写文件")
        json.dump({"total": round(total_dur, 2), "sentences": report, "warnings": warn},
                  open(out_prefix + "_report.json", "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        newj = out_prefix + "_分镜.json"
        json.dump(data, open(newj, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        DUB.update(running=False, step="完成", out={
            "wav": wav, "json": newj,
            "report": out_prefix + "_report.json", "sentences": len(report),
            "warnings": warn, "seconds": round(total_dur, 2)})
    except Exception as e:
        DUB.update(running=False, error=str(e)[:500], step="出错")


@app.post("/api/dub/render")
def api_dub_render(req: dict):
    if DUB.get("running"):
        return {"ok": False, "msg": "上一轮还在跑，等它完成"}
    jp = str(req.get("json") or "").strip()
    if not jp or not os.path.isfile(jp):
        root = str(req.get("root") or "").strip() or _ep_root()
        jp = _dub_pick_json(root) if os.path.isdir(root) else ""
    if not jp or not os.path.isfile(jp):
        return {"ok": False, "msg": "找不到分镜 JSON"}
    if not _dub_tts():
        return {"ok": False, "msg": "缺依赖 edge-tts：用程序里的 Python 执行 "
                                    "python -m pip install edge-tts"}
    out_prefix = str(req.get("out") or "").strip()
    if not out_prefix:
        # 拿上一轮产物当输入时，名字会滚成 _配音__配音__配音_…_分镜_分镜_…（连点三次就是这样来的）。
        # 先把已有的 _配音_ 前缀和尾部的 _分镜 尾缀一起剥干净，再统一加一层。
        _base = os.path.splitext(os.path.basename(jp))[0]
        while _base.startswith("_配音_"):
            _base = _base[len("_配音_"):]
        while _base.endswith("_分镜"):
            _base = _base[:-len("_分镜")]
        out_prefix = os.path.join(os.path.dirname(jp), "_配音_" + _base)
    else:
        # 传绝对路径就照着写；传裸文件名才落到 json 同目录（并把非法字符换掉）
        if os.path.isabs(out_prefix):
            out_prefix = os.path.abspath(out_prefix)
        else:
            out_prefix = os.path.join(os.path.dirname(jp),
                                      re.sub(r'[\\/:*?"<>|]+', "_", out_prefix))
    if isinstance(req.get("map"), dict):
        mapping = req["map"]
    else:
        # 没带映射就按说话人自动配（每个角色一个嗓），并落盘，保证同一角色下次还是这个音
        try:
            _data, _acts = _dub_parse(jp)
            mapping = _dub_seed(_acts, jp)
        except Exception:
            mapping = _dub_map()
    rate_force = str(req.get("rate") or "").strip() or None
    if rate_force and not re.match(r"^[+-]\d{1,3}%$", rate_force):
        rate_force = None
    if bool(req.get("save_map")):
        _dub_save_map(mapping, jp)
    strict = req.get("strict")
    strict = True if strict is None else bool(strict)
    try:
        cap = max(1.0, min(2.0, float(req.get("max_speedup") or DUB_CAP)))
    except Exception:
        cap = DUB_CAP
    need_vox = any(_dub_view(v)["engine"] == "vox" for v in mapping.values()
                   if isinstance(v, dict))
    if need_vox and not _vox_ok():
        return {"ok": False, "msg": "VoxCPM2 没装好，先把内置音色切回来"}
    tg = req.get("targets")
    targets = tg if isinstance(tg, dict) else {}
    DUB.update(running=True, error=None, out=None, done=0, total=0,
               step="准备" + ("（预热本地模型）" if need_vox else ""), log=[], started=time.time())
    threading.Thread(target=_dub_worker,
                     args=(jp, out_prefix, rate_force, mapping, strict, cap, targets),
                     daemon=True).start()
    return {"ok": True, "step": "已开始", "out_prefix": out_prefix, "json": jp,
            "strict": strict, "max_speedup": cap}


@app.post("/api/dub/save_map")
def api_dub_save_map(req: dict):
    """保存「说话人 → 音色」表，下次打开自动带出。"""
    m = req.get("map")
    if not isinstance(m, dict):
        return {"ok": False, "msg": "map 不是对象"}
    ok = _dub_save_map(m, req.get("json"))
    return {"ok": ok, "msg": "" if ok else "写盘失败", "map": m}


@app.get("/api/dub/file")
def api_dub_file(path: str, dl: int = 0, name: str = ""):
    """播放/下载配音音频（只允许读音频文件）；dl=1 时按 name 触发另存为。"""
    p = str(path or "").strip()
    if not p or not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    ext = os.path.splitext(p)[1].lower()
    if ext not in (".wav", ".mp3", ".flac", ".m4a"):
        raise HTTPException(400, "只允许音频文件")
    hdr = {"Cache-Control": "no-store"}
    if dl:
        from urllib.parse import quote
        fn = "".join(c for c in str(name or "").strip() if c not in '\\/:*?"<>|').strip()
        if not fn:
            fn = os.path.splitext(os.path.basename(p))[0]
        if not fn.lower().endswith(ext):
            fn += ext
        hdr["Content-Disposition"] = "attachment; filename*=UTF-8''%s" % quote(fn)
    mt = {".mp3": "audio/mpeg", ".flac": "audio/flac", ".m4a": "audio/mp4"}.get(ext, "audio/wav")
    return FileResponse(p, media_type=mt, headers=hdr)


@app.post("/api/dub/reveal")
def api_dub_reveal(req: dict):
    p = str(req.get("path") or "").strip() or _dub_dir()
    d = p if os.path.isdir(p) else os.path.dirname(p)
    try:
        if os.name == "nt":
            os.startfile(d)      # noqa: S606
        else:
            subprocess.Popen(["xdg-open", d])
        return {"ok": True, "dir": d}
    except Exception as e:
        return {"ok": False, "dir": d, "msg": str(e)}


@app.get("/thumb/{key}")
def api_thumb(key: str):
    """缩略图按「当前剧集 + 当前资产映射」实时出图。

    以前前端直接取 static/assets/<key>.jpg，而 key 在豆包包里永远是「图片1…」,
    换剧集后同名 key 会命中上一集的缩略图 —— 参考图整排显示错的画面。
    现在每次都从当前剧集的 JSON 映射找源文件，按剧集分目录缓存。
    """
    k = re.sub(r"\.(jpg|jpeg|png|webp)$", "", str(key or ""), flags=re.I)
    _ensure_loaded()
    src = _asset_map().get(k)
    if not src or not os.path.isfile(src):
        return JSONResponse({"ok": False, "msg": "找不到资产 %s" % k}, status_code=404)
    ep = re.sub(r'[\\/:*?"<>|]+', "_", _ep_key())[:60] or "默认"
    safe = re.sub(r'[\\/:*?"<>|]+', "_", k)[:80] or "img"
    dst = os.path.join(THUMB_DIR, ep, safe + ".jpg")
    try:
        stale = (not os.path.isfile(dst)) or os.path.getmtime(dst) < os.path.getmtime(src)
    except Exception:
        stale = True
    if stale:
        _thumb_file(src, dst)
    if os.path.isfile(dst):
        return FileResponse(dst, media_type="image/jpeg",
                            headers={"Cache-Control": "no-store"})
    return FileResponse(src, headers={"Cache-Control": "no-store"})


@app.get("/")
def index():
    # 禁缓存：前端改动即时生效，避免浏览器拿旧 HTML
    return FileResponse(os.path.join(STATIC, "index.html"),
                        headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/m", include_in_schema=False)
@app.get("/m.html", include_in_schema=False)
def mobile_page():
    """手机端·遥控器（状态 / 审片 / 分镜 / 更多）。

    独立单页，只调已有的 10 个接口，不碰桌面端 index.html。
    两个路径都留：手机上直接在地址栏打 /m 最省事，扫码进来的链接可能带 .html。
    """
    return FileResponse(os.path.join(STATIC, "m.html"),
                        headers={"Cache-Control": "no-store, must-revalidate"})


# static/assets 缺目录会直接 RuntimeError 崩在服务启动阶段。
# 打包时这一目录通常是空的（里面原先堆的是某部剧的测试参考图，不属于 UI 资源），
# 所以这里先兜底建出来，保证任何部署形态都能起。
_ASSETS_DIR = os.path.join(STATIC, "assets")
try:
    os.makedirs(_ASSETS_DIR, exist_ok=True)
except Exception as _e:
    print("[warn] static/assets 建立失败：", _e)
app.mount("/assets", StaticFiles(directory=_ASSETS_DIR), name="assets")


# ============================================================================
# 虚拟主播（大肥鱼）—— 本地 TTS 代理 + 立绘层
# ----------------------------------------------------------------------------
# 1. TTS 跑在**独立进程**（tools/live_tts_server.py + <工作空间>/live_venv）：
#    qwen-tts 硬钉 transformers 4.57，ComfyUI 是 5.x，装一起会静默毁掉 H3 视频链路。
# 2. 同句复用：按 text+speaker+instruct+pitch 的 md5 缓存 wav。合成只有 0.3~0.6 倍实时，
#    直播间反复念同一句"点关注"必须命中缓存，否则一句话等 20 秒。
# 3. 音色定案（10-27 用户拍板）：ono_anna + 「八岁小女孩，声音软糯奶气，带一点鼻音」，pitch=0（F0≈306Hz）。
#    **不要换成 VoiceDesign**：同一描述每次生成的是不同的人（实测 F0 350/276/407）。
# 4. 这一层是"软件内模拟器"：真实抖音接入以后走独立适配器，随时能关，不动这里。
# ============================================================================

LIVE_SUB = "assets_live"
LIVE_TTS_SUB = os.path.join(LIVE_SUB, "_tts")
LIVE = {"msgs": [], "last": None, "calls": 0, "hits": 0}
LIVE_QUOTES = [
    ("点关注", "谢谢关注呀～喜欢我的话就点个关注，我天天都在这儿等你哦！", "开心"),
    ("欢迎", "欢迎来到大肥鱼的直播间～先别走，我给你唱首歌好不好呀？", "开心"),
    ("读弹幕", "", "中性"),
    ("求礼物", "礼物不用太多啦，你陪我说话我就超开心的～", "害羞"),
    ("撒娇", "你怎么才来呀，我都等你好久好久了……", "害羞"),
    ("道谢", "谢谢你呀，你人真好，我记住你了哦！", "得意"),
]
# 每个形象自己的口吻。没配的角色回落到上面那套。
LIVE_QUOTES_BY_CHAR = {
    "lin": [
        ("点关注", "关注就关注吧。……别指望我说谢谢。", "生气"),
        ("欢迎", "来了就进来，别站在门口挡光。", "中性"),
        ("读弹幕", "", "中性"),
        ("求礼物", "礼物？我不缺那些。你留着吧。", "生气"),
        ("撒娇", "你怎么才来。……算了，坐。", "难过"),
        ("道谢", "嗯，记下了。", "中性"),
    ],
    "su": [
        ("点关注", "若你愿意留下，便看着吧。", "中性"),
        ("欢迎", "进来罢。莫要喧闹。", "中性"),
        ("读弹幕", "", "中性"),
        ("求礼物", "不必破费。心意我收到了。", "中性"),
        ("撒娇", "你迟了。为何。", "难过"),
        ("道谢", "多谢。我记着了。", "得意"),
    ],
}


def _live_quotes():
    return LIVE_QUOTES_BY_CHAR.get(_live_char(), LIVE_QUOTES)
_LIVE_ASSETS_DIR = os.path.join(HERE, LIVE_SUB)
try:
    os.makedirs(_LIVE_ASSETS_DIR, exist_ok=True)
except Exception as _e:
    print("[warn] assets_live 建立失败：", _e)
app.mount("/assets_live", StaticFiles(directory=_LIVE_ASSETS_DIR), name="assets_live")


def _live_dir():
    d = os.path.join(HERE, LIVE_TTS_SUB)
    os.makedirs(d, exist_ok=True)
    return d


def _live_settings():
    try:
        p = os.path.join(HERE, "config", "live_settings.json")
        if os.path.exists(p):
            return json.load(open(p, encoding="utf-8")) or {}
    except Exception:
        pass
    return {}


def _live_tts_base():
    s = _live_settings()
    port = str(s.get("tts_port") or os.environ.get("LIVE_TTS_PORT") or "7895")
    return "http://127.0.0.1:%s" % port


def _live_voice(cid=None):
    """当前角色的定妆音色。改 config/live_settings.json 即生效，不用重启。

    chars.<id> 里没写的字段回退到顶层那套 —— 这样新增角色只改一处。
    """
    s = _live_settings()
    cid = cid or _live_char()
    per = (s.get("chars") or {}).get(cid) or {}
    ins = per.get("instruct", s.get("instruct"))
    return {
        "speaker": str(per.get("speaker") or s.get("speaker") or "ono_anna"),
        "instruct": ("八岁小女孩，声音软糯奶气，带一点鼻音" if ins is None else str(ins)),
        "pitch": float(per.get("pitch", s.get("pitch") or 0) or 0),
        "language": str(s.get("language") or "Chinese"),
        "char": cid,
    }


# ---------- 形象（角色）清单 ----------
# 每个角色一个资源目录：hero_01.png(睁眼) / hero_02.png(闭眼) / mouth_01..03.png，
# 目录可由 assets_live/chars/index.json 配置，dir 为空表示用 assets_live 根目录。
LIVE_CHARS_INDEX = os.path.join(_LIVE_ASSETS_DIR, "chars", "index.json")
LIVE_CHARS_FALLBACK = [{"id": "dafeiyu", "name": "大肥鱼", "dir": "", "poses": True,
                        "desc": "内置形象", "accent": "#5b9bd5"}]


def _live_chars():
    """读形象清单。index.json 缺失或坏掉时退回内置的一条，保证界面不空。"""
    try:
        p = LIVE_CHARS_INDEX
        if os.path.exists(p):
            d = json.load(open(p, encoding="utf-8")) or {}
            out = []
            for c in (d.get("chars") or []):
                cid = str(c.get("id") or "").strip()
                if not cid:
                    continue
                out.append({
                    "id": cid,
                    "name": str(c.get("name") or cid),
                    "dir": str(c.get("dir") if c.get("dir") is not None else "chars/" + cid),
                    "poses": bool(c.get("poses")),
                    "desc": str(c.get("desc") or ""),
                    "accent": str(c.get("accent") or "#888888"),
                })
            if out:
                # idle：该角色有没有待机动作视频（tools/live_motion_build.py 的产物）。
                # 有就让前端带 ?idle=1 走视频层，没有就退回网格变形 —— 不用额外探测请求。
                for c in out:
                    d = os.path.join(_LIVE_ASSETS_DIR, c["dir"]) if c["dir"] else _LIVE_ASSETS_DIR
                    c["idle"] = os.path.isfile(os.path.join(d, "idle.webm"))
                return out
    except Exception as e:
        _log("[主播] 形象清单读失败：%s" % e)
    return [dict(c) for c in LIVE_CHARS_FALLBACK]


def _live_char(meta=False):
    """当前形象 id（meta=True 时返回整条记录）。配置里没有就取清单第一条。"""
    chars = _live_chars()
    want = str(_live_settings().get("char") or "").strip()
    hit = next((c for c in chars if c["id"] == want), None) or chars[0]
    return hit if meta else hit["id"]


def _live_char_dir(cid=None):
    """当前形象的资源绝对目录（给缺件检查用）。"""
    m = _live_char(meta=True) if not cid else next(
        (c for c in _live_chars() if c["id"] == cid), None)
    if not m:
        return _LIVE_ASSETS_DIR
    return os.path.join(_LIVE_ASSETS_DIR, m["dir"]) if m["dir"] else _LIVE_ASSETS_DIR


def _live_char_set(cid):
    """切换形象并写回配置。返回 (ok, msg)。"""
    cid = str(cid or "").strip()
    chars = _live_chars()
    if not any(c["id"] == cid for c in chars):
        return False, "没有这个形象：%s" % cid
    p = os.path.join(HERE, "config", "live_settings.json")
    s = _live_settings()
    if s.get("char") == cid:
        return True, "已经是 %s" % cid
    s["char"] = cid
    try:
        with open(p, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
    except Exception as e:
        return False, "写配置失败：%s" % e
    _live_mark("切换形象 → %s" % next(c["name"] for c in chars if c["id"] == cid))
    return True, "已切到 %s" % cid


def _live_mark(msg):
    LIVE["msgs"] = (list(LIVE.get("msgs") or [])
                    + ["%s  %s" % (time.strftime("%H:%M:%S"), msg)])[-40:]
    _log("[主播] " + msg)


def _live_prune(keep=300):
    """缓存只留最近 keep 个 wav，避免一年后塞满硬盘。"""
    try:
        d = _live_dir()
        fs = [(os.path.getmtime(os.path.join(d, f)), os.path.join(d, f))
              for f in os.listdir(d) if f.endswith(".wav")]
        if len(fs) <= keep:
            return 0
        fs.sort()
        n = 0
        for _, p in fs[:len(fs) - keep]:
            try:
                os.remove(p)
                n += 1
            except Exception:
                pass
        return n
    except Exception:
        return 0


class LiveSayReq(BaseModel):
    text: str = ""
    emotion: str = "中性"
    speaker: str = ""
    instruct: str | None = None
    pitch: float | None = None


@app.get("/live_mesh.js", include_in_schema=False)
def live_mesh_js():
    """立绘网格变形渲染器。和 live.html 一样：static/ 没整体挂载，必须显式出路由。"""
    return FileResponse(os.path.join(STATIC, "live_mesh.js"),
                        media_type="application/javascript",
                        headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/live.html", include_in_schema=False)
def live_layer_page():
    """立绘层单独一个页面：1080×1920 透明背景，既给工作台 iframe 预览，也给 OBS 当浏览器源。

    static/ 下没有整体挂载（只挂了 /assets 和 /assets_live），所以这里显式出一条路由。
    """
    return FileResponse(os.path.join(STATIC, "live.html"),
                        headers={"Cache-Control": "no-store, must-revalidate"})


class LiveCharReq(BaseModel):
    id: str = ""


@app.get("/api/live/status")
def live_status():
    base = _live_tts_base()
    try:
        h = json.loads(_mhttp(base + "/health", timeout=4).decode("utf-8", "replace"))
        tts = {"up": True, "loaded": bool(h.get("loaded")), "device": h.get("device"),
               "speakers": h.get("speakers") or [], "vram_mb": h.get("vram_mb"),
               "calls": h.get("calls"), "defaults": h.get("defaults") or {},
               "load_err": h.get("load_err") or ""}
    except Exception as e:
        tts = {"up": False, "err": "%s: %s" % (type(e).__name__, str(e)[:120])}
    d = _live_char_dir()
    poses = [n for n in ["pose_%02d.png" % i for i in range(1, 10)]
             if os.path.exists(os.path.join(d, n))]
    missing = [n for n in ("hero_01.png", "hero_02.png", "mouth_01.png",
                           "mouth_02.png", "mouth_03.png")
               if not os.path.exists(os.path.join(d, n))]
    try:
        cur = _live_char(meta=True)
    except Exception:
        cur = {"id": "dafeiyu", "name": "大肥鱼", "dir": "", "poses": True,
               "desc": "", "accent": "#5b9bd5"}
    asset_base = "/assets_live/" + (cur["dir"].strip("/") + "/" if cur["dir"] else "")
    return {"ok": True, "tts": tts, "voice": _live_voice(), "poses": poses,
            "missing": missing, "port": base.rsplit(":", 1)[-1],
            "char": cur["id"], "chars": _live_chars(), "char_meta": cur,
            "asset_base": asset_base,
            "quotes": [{"k": k, "text": t, "emo": e} for k, t, e in _live_quotes()],
            "calls": LIVE["calls"], "hits": LIVE["hits"],
            "last": LIVE["last"], "msgs": LIVE["msgs"][-12:]}


@app.post("/api/live/char")
def live_char_switch(req: LiveCharReq):
    """切换形象。音色跟着 chars.<id> 走，前端重载 iframe 即换图。"""
    ok, msg = _live_char_set(req.id)
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "msg": msg, "char": _live_char(),
            "voice": _live_voice(), "asset_base": "/assets_live/" + (
                _live_char(meta=True)["dir"].strip("/") + "/"
                if _live_char(meta=True)["dir"] else "")}


def _live_tts_make(text, spk=None, ins=None, pitch=None):
    """合成一句话并落到缓存目录。返回 (url, dur, hit, 耗时秒)。

    抽出来是因为「点歌队列」也要复用它 —— 队列 worker 不能在 HTTP 请求里等。
    """
    import hashlib
    v = _live_voice()
    spk = (spk or v["speaker"]).strip()
    ins = v["instruct"] if ins is None else ins
    pitch = float(v["pitch"] if pitch is None else pitch)
    key = hashlib.md5(("%s|%s|%s|%s|%s" % (text, spk, ins, pitch, v["language"]))
                      .encode("utf-8")).hexdigest()[:16]
    fp = os.path.join(_live_dir(), key + ".wav")
    t0 = time.time()
    hit = os.path.exists(fp) and os.path.getsize(fp) > 2000
    if hit:
        LIVE["hits"] += 1
    else:
        payload = json.dumps({
            "text": text, "speaker": spk, "instruct": ins,
            "pitch": pitch, "language": v["language"],
        }, ensure_ascii=False).encode("utf-8")
        try:
            data = _mhttp(_live_tts_base() + "/tts", payload, timeout=300)
        except Exception as e:
            raise RuntimeError(
                "本地 TTS 没起来（%s）。先单独跑：\n"
                "live_venv\\Scripts\\python.exe tools\\live_tts_server.py --port %s"
                % (type(e).__name__, _live_tts_base().rsplit(":", 1)[-1]))
        if not data or len(data) < 2000:
            raise RuntimeError("TTS 返回的音频是空的")
        tmp = fp + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, fp)
        LIVE["calls"] += 1
        if LIVE["calls"] % 20 == 0:
            _live_prune()
    dur = _audio_secs(fp)
    url = "/assets_live/_tts/%s.wav?v=%d" % (key, int(os.path.getmtime(fp)))
    return url, dur, hit, time.time() - t0


@app.post("/api/live/say")
def live_say(req: LiveSayReq):
    """把一句弹幕念出来：命中缓存秒回，否则调独立 TTS 进程合成（3~25 秒）。"""
    text = re.sub(r"\s+", " ", str(req.text or "")).strip()
    if not text:
        raise HTTPException(400, "弹幕内容是空的")
    if len(text) > 120:
        text = text[:120]
    emo = (req.emotion or "中性").strip()
    t0 = time.time()
    try:
        url, dur, hit, gen = _live_tts_make(text, req.speaker or None,
                                            req.instruct, req.pitch)
    except RuntimeError as e:
        raise HTTPException(503, str(e))
    LIVE["last"] = {"text": text, "emotion": emo, "dur": dur, "url": url, "hit": hit}
    _live_mark("%s %.2fs %.1fs生成｜%s" % ("命中" if hit else "合成", dur, gen, text[:24]))
    return {"ok": True, "url": url, "dur": dur, "text": text, "emotion": emo,
            "hit": hit, "gen": round(time.time() - t0, 2)}


@app.post("/api/live/clean")
def live_clean():
    d = _live_dir()
    n = 0
    for f in os.listdir(d):
        if f.endswith(".wav") or f.endswith(".part"):
            try:
                os.remove(os.path.join(d, f))
                n += 1
            except Exception:
                pass
    LIVE["last"] = None
    _live_mark("清空语音缓存 %d 个" % n)
    return {"ok": True, "removed": n}


# ---- 点歌：复用音乐工坊的生成槽 --------------------------------------------
# GPU 只有一张，直播唱歌与视频渲染/音乐工坊**不能并行**：
#   · 与视频互斥 —— ACE 走 ComfyUI，渲片时 GPU 已满，此刻点歌必然排队到天荒地老；
#   · 与工坊共槽 —— 共用 MUSIC 单例，但只认「MUSIC.finished 晚于本次提交」的产物，
#     否则会误播上一首（音乐工坊上次生成的 out 会一直留在 MUSIC 里）。
LIVE_SONG = {
    "active": False, "busy": False, "title": "", "lyrics": "", "caption": "",
    "seconds": 0.0, "started": 0.0, "elapsed": 0.0, "step": "",
    "name": "", "url": "", "dur": 0.0, "error": "", "emotion": "开心",
    "finished": 0.0,
}
LIVE_SONG_CAPTION = "温柔治愈的女声民谣，木吉他分解和弦，慢速，干净混音，不要鼓点"


class LiveSongReq(BaseModel):
    lyrics: str = ""
    caption: str = ""
    title: str = ""
    seconds: float = 30.0
    emotion: str = "开心"


def _vocal_url(fn, mtime=None):
    from urllib.parse import quote
    p = os.path.join(_music_dir(), fn)
    v = int(mtime if mtime else (os.path.getmtime(p) if os.path.isfile(p) else 0))
    return "/api/music/file?name=%s&v=%d" % (quote(fn, safe=""), v)


@app.post("/api/live/song")
def live_song_submit(req: LiveSongReq):
    """点歌：把歌词丢给 ACE 生成人声歌（≈0.8× 时长），完成后前端用 LIVE.sing 播。"""
    lyrics = (req.lyrics or "").strip()
    if len(re.sub(r"\s", "", lyrics)) < 4:
        raise HTTPException(400, "歌词太短了，至少写一句")
    if RENDER.get("running"):
        raise HTTPException(409, "正在渲视频，GPU 占满，出不了歌")
    if MUSIC.get("running"):
        raise HTTPException(409, "音乐槽正忙（%s），等它跑完再点" % (MUSIC.get("step") or "生成中"))
    cap = (req.caption or "").strip()[:120] or LIVE_SONG_CAPTION
    secs = max(8.0, min(120.0, float(req.seconds or 30)))
    # 没给标题就用第一句真歌词（跳过 [verse]/[chorus] 这类只有标签的行），曲库里一眼能认出来
    _lines = [re.sub(r"\[[^\]]*\]", "", x).strip() for x in lyrics.split("\n")]
    _lines = [x for x in _lines if x]
    auto = re.split(r"[，,。！!？?\s]+", _lines[0])[0][:14] if _lines else ""
    title = ((req.title or "").strip()[:24]
             or ((auto or "点歌") + "_" + time.strftime("%H%M")))
    r = api_music_gen({
        "engine": "ace", "mode": "vocal", "title": title, "caption": cap,
        "lyrics": lyrics, "seconds": secs, "language": "zh", "bpm": 90,
        "keyscale": "C major", "steps": 8, "pad": False, "seed": 0,
    })
    if not r.get("ok"):
        raise HTTPException(409, r.get("msg") or "提交失败")
    LIVE_SONG.update(active=True, busy=True, title=title, lyrics=lyrics, caption=cap,
                     seconds=secs, started=time.time(), elapsed=0.0, step="已提交",
                     name="", url="", dur=0.0, error="", finished=0.0,
                     emotion=(req.emotion or "开心"))
    _live_mark("🎤 点歌「%s」%.0f 秒｜%s" % (title, secs, cap[:20]))
    return {"ok": True, "title": title, "seconds": secs, "seed": r.get("seed")}


@app.get("/api/live/song/status")
def live_song_status():
    s = dict(LIVE_SONG)
    running = bool(MUSIC.get("running"))
    s["busy"] = running
    if running:
        s["step"] = MUSIC.get("step") or s.get("step") or ""
        s["elapsed"] = round(time.time() - (MUSIC.get("started") or time.time()), 1)
    s["msgs"] = (MUSIC.get("msgs") or [])[-6:]
    # 只有本次提交之后跑完的那一次才算数（否则会播到音乐工坊上一首）
    fresh = (MUSIC.get("finished") or 0) >= (LIVE_SONG.get("started") or 0) - 0.5
    if LIVE_SONG["active"] and not running and not LIVE_SONG["url"] and not LIVE_SONG["error"] and fresh:
        if MUSIC.get("error"):
            msg = str(MUSIC.get("error"))[:200]
            LIVE_SONG.update(error=msg, busy=False, step="失败",
                             elapsed=round(time.time() - (LIVE_SONG["started"] or time.time()), 1))
            _live_mark("❌ 点歌失败：" + msg[:60])
        elif MUSIC.get("out"):
            fn = MUSIC["out"]
            p = os.path.join(_music_dir(), fn)
            if os.path.isfile(p):
                dur = _audio_secs(p)
                LIVE_SONG.update(name=fn, url=_vocal_url(fn), dur=dur, busy=False,
                                 step="完成", finished=time.time(),
                                 elapsed=round(time.time() - (LIVE_SONG["started"] or time.time()), 1))
                _live_mark("🎵 出歌 %.1f 秒，可以唱了" % dur)
    return JSONResponse(dict(LIVE_SONG), headers={"Cache-Control": "no-store"})


@app.post("/api/live/song/cancel")
def live_song_cancel():
    LIVE_SONG.update(active=False, busy=False, step="已取消")
    r = api_music_stop()
    _live_mark("⏹ 取消点歌")
    return {"ok": True, "stop": r}


@app.get("/api/live/songs")
def live_songs(limit: int = 40):
    """直播可唱的曲库：音乐工坊里 mode=vocal 的歌，点一下就唱。"""
    d = _music_dir()
    try:
        names = sorted(os.listdir(d), reverse=True)
    except Exception:
        names = []
    items = []
    for fn in names:
        p = os.path.join(d, fn)
        if not os.path.isfile(p) or os.path.splitext(fn)[1].lower() not in AUDIO_EXT:
            continue
        meta = _music_read_meta(p)
        if (meta.get("mode") or "") != "vocal":
            continue
        items.append({"name": fn,
                      "title": meta.get("title") or os.path.splitext(fn)[0],
                      "secs": round(float(meta.get("secs") or _audio_secs(p)), 2),
                      "caption": meta.get("caption") or "",
                      "lyrics": meta.get("lyrics") or "",
                      "created": meta.get("created") or "",
                      "url": _vocal_url(fn)})
        if len(items) >= max(1, min(200, limit)):
            break
    return JSONResponse({"ok": True, "items": items}, headers={"Cache-Control": "no-store"})


# ---- 弹幕队列：直播时观众一条条来，必须串行播 ------------------------------
# 为什么排队放后端不放前端：出歌 15~30 秒、TTS 5~20 秒，前端排长任务一切页签就断了。
# 这里单 worker 串行「准备音频 → 等前端播完 → 下一个」，前端只做两件事：
#   拿到 state=ready 就播；播完 POST /api/live/q/done。
# 超时兜底：等 dur+10 秒还没 done 就跳过（否则一条卡死整个队列）。
LIVE_Q = {"items": [], "seq": 0, "worker": False, "last": None,
          "owner": "", "owner_ts": 0.0}
_LIVE_Q_LOCK = threading.Lock()
Q_OWN_TTL = 7.0        # 播放权心跳超时（秒）


class LiveQReq(BaseModel):
    kind: str = "say"                       # say | song
    text: str = ""
    lyrics: str = ""
    caption: str = ""
    title: str = ""
    seconds: float = 20.0
    emotion: str = "中性"
    user: str = "观众"


def _live_make_song(it):
    """队列内出歌：等音乐槽空闲 → 提交 → 等完成。返回 (url, dur, name)。"""
    t_wait = time.time()
    while MUSIC.get("running") and time.time() - t_wait < 300:
        time.sleep(1.0)
    started = time.time()
    r = api_music_gen({
        "engine": "ace", "mode": "vocal", "title": it.get("title") or "",
        "caption": it.get("caption") or LIVE_SONG_CAPTION,
        "lyrics": it["lyrics"], "seconds": it["seconds"], "language": "zh",
        "bpm": 90, "keyscale": "C major", "steps": 8, "pad": False, "seed": 0,
    })
    if not r.get("ok"):
        raise RuntimeError(r.get("msg") or "提交失败")
    while time.time() - started < 360:
        if not MUSIC.get("running"):
            if MUSIC.get("error"):
                raise RuntimeError(str(MUSIC["error"])[:180])
            fn = MUSIC.get("out")
            # 只认这一次提交之后跑完的产物
            if fn and (MUSIC.get("finished") or 0) >= started - 1:
                p = os.path.join(_music_dir(), fn)
                if os.path.isfile(p):
                    return _vocal_url(fn), _audio_secs(p), fn
        time.sleep(1.2)
    raise RuntimeError("出歌超时（6 分钟）")


def _live_q_worker():
    while True:
        with _LIVE_Q_LOCK:
            if not LIVE_Q["items"]:
                LIVE_Q["worker"] = False
                return
            it = LIVE_Q["items"][0]
        if it.get("state") == "pending":
            it["state"] = "making"
            it["t_make"] = time.time()
            try:
                if it["kind"] == "song":
                    it["url"], it["dur"], it["name"] = _live_make_song(it)
                    _live_mark("队列 #%d 出歌 %.1fs" % (it["no"], it["dur"]))
                else:
                    it["url"], it["dur"], it["hit"], it["gen"] = _live_tts_make(it["text"])
                    _live_mark("队列 #%d 合成 %.1fs%s"
                               % (it["no"], it["dur"], "（命中）" if it["hit"] else ""))
                it["state"] = "ready"
            except Exception as e:
                it["state"] = "error"
                it["err"] = str(e)[:180]
                _live_mark("队列 #%d 失败：%s" % (it["no"], it["err"][:60]))
        if it.get("state") == "ready":
            wait = float(it.get("dur") or 5) + 10
            t0 = time.time()
            while time.time() - t0 < wait:
                if it.get("done"):
                    break
                time.sleep(0.3)
            if not it.get("done"):
                it["timeout"] = True
                _live_mark("队列 #%d 播放超时（%.0fs）→ 跳过" % (it["no"], wait))
        with _LIVE_Q_LOCK:
            LIVE_Q["items"] = [x for x in LIVE_Q["items"] if x.get("no") != it.get("no")]
        LIVE_Q["last"] = dict(it)


def _live_q_len():
    with _LIVE_Q_LOCK:
        return len(LIVE_Q["items"])


def _live_q_add(kind="say", text="", lyrics="", caption="", title="", seconds=20.0,
                emotion="中性", user="观众", source="manual"):
    """入队（唯一实现）。网页、弹幕应答、外部推送都走这里，排队规则只有一份。

    失败抛 ValueError（人话原因），端点负责翻成 HTTP 状态码。
    """
    kind = "song" if str(kind or "").lower() == "song" else "say"
    if kind == "song":
        if len(re.sub(r"\s", "", lyrics or "")) < 4:
            raise ValueError("歌词太短了，至少写一句")
        if RENDER.get("running"):
            raise ValueError("正在渲视频，GPU 占满，出不了歌")
    elif not (text or "").strip():
        raise ValueError("弹幕是空的")
    with _LIVE_Q_LOCK:
        LIVE_Q["seq"] += 1
        no = LIVE_Q["seq"]
        it = {"no": no, "kind": kind, "state": "pending", "done": False,
              "user": (user or "观众")[:16], "source": source,
              "text": (text or "").strip()[:120],
              "lyrics": (lyrics or "").strip(),
              "caption": (caption or "").strip()[:120],
              "title": (title or "").strip()[:24],
              "seconds": max(8.0, min(120.0, float(seconds or 20))),
              "emotion": (emotion or "中性").strip(),
              "url": "", "dur": 0.0, "err": "", "hit": False, "gen": 0,
              "added": time.time(), "t_make": 0}
        LIVE_Q["items"].append(it)
        pos = len(LIVE_Q["items"]) - 1
        idle = not LIVE_Q["worker"]
        if idle:
            LIVE_Q["worker"] = True
    if idle:
        threading.Thread(target=_live_q_worker, daemon=True).start()
    _live_mark("📥 入队 #%d（%s，前面 %d 项）" % (no, kind, pos))
    return {"ok": True, "no": no, "pos": pos}


@app.post("/api/live/q")
def live_q_add(req: LiveQReq):
    try:
        return _live_q_add(kind=req.kind, text=req.text, lyrics=req.lyrics,
                           caption=req.caption, title=req.title, seconds=req.seconds,
                           emotion=req.emotion, user=req.user)
    except ValueError as e:
        raise HTTPException(409 if "GPU" in str(e) else 400, str(e))


@app.get("/api/live/q")
def live_q_state(who: str = ""):
    """队伍状态。带 who 时顺带报活并争取播放权。

    为什么需要播放权：控制台页面和 OBS 直播间是两个独立的 live.html 实例，
    都会轮询同一队列。两边同时看到 state=ready 就会各播一遍（双声/重影）。
    所以谁心跳拿到 owner 谁播，另一方只渲染列表不播。
    """
    now = time.time()
    with _LIVE_Q_LOCK:
        if who:
            cur, ts = LIVE_Q.get("owner") or "", LIVE_Q.get("owner_ts") or 0.0
            stale = (now - ts) > Q_OWN_TTL
            # 直播间（obs-*）优先：它才是真正的播放端。控制台先开再开 OBS 时，
            # 不能让控制台一直攥着播放权导致 OBS 那边不出声。
            grab = who.startswith("obs-") and not cur.startswith("obs-")
            if cur == who or not cur or stale or grab:
                LIVE_Q["owner"] = who
                LIVE_Q["owner_ts"] = now
        owner = LIVE_Q.get("owner") or ""
        owner_fresh = bool(owner) and (now - (LIVE_Q.get("owner_ts") or 0.0)) < Q_OWN_TTL
        mine = (not who) or (owner == who) or (not owner_fresh)
        items = [dict(x) for x in LIVE_Q["items"]]
    return JSONResponse({"ok": True, "items": items, "worker": bool(LIVE_Q["worker"]),
                         "last": LIVE_Q.get("last"),
                         "owner": owner, "mine": bool(mine)},
                        headers={"Cache-Control": "no-store"})


@app.post("/api/live/q/done")
def live_q_done(req: dict):
    """前端播完通知。no=0 时默认收掉队首。"""
    no = 0
    try:
        no = int((req or {}).get("no") or 0)
    except Exception:
        no = 0
    with _LIVE_Q_LOCK:
        for x in LIVE_Q["items"]:
            if (no and x["no"] == no) or (not no and x is LIVE_Q["items"][0]):
                x["done"] = True
                return {"ok": True, "no": x["no"]}
    return {"ok": False, "msg": "队列里没有这一项"}


@app.post("/api/live/q/skip")
def live_q_skip():
    """跳过当前项。不能直接 pop —— worker 还持有引用，要标 done 让它自己推进。"""
    with _LIVE_Q_LOCK:
        if not LIVE_Q["items"]:
            return {"ok": False, "msg": "队列是空的"}
        it = LIVE_Q["items"][0]
        it["skip"] = True
        it["done"] = True
    _live_mark("⏭ 跳过 #%d" % it["no"])
    return {"ok": True, "no": it["no"]}


@app.post("/api/live/q/clear")
def live_q_clear():
    with _LIVE_Q_LOCK:
        n = len(LIVE_Q["items"])
        for x in LIVE_Q["items"]:
            x["done"] = True
        LIVE_Q["items"] = []
    _live_mark("🗑 清空队列 %d 项" % n)
    return {"ok": True, "removed": n}



# ---- 弹幕源（适配器隔离）：模拟回放 / 外部推送 / 抖音桥 ----------------------
# 边界很硬：适配器只负责产出「谁说了什么」，应答全部在这里。
# 换平台＝在 adapters/danmu/ 里换一个类，下面这段一个字都不用改。
# 现在能跑的是「模拟回放」和「外部推送」；「抖音桥」接本地采集器的 stdout / WebSocket。
try:
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    from adapters.danmu import SOURCES as _DANMU_SOURCES, create as _danmu_create, describe as _danmu_describe
except Exception as _e:
    _DANMU_SOURCES, _danmu_create = {}, None
    _danmu_describe = lambda: []
    print("[warn] 弹幕适配器没加载起来：", _e)

import random

DANMU_CONF = os.path.join(HERE, "config", "live_danmu.json")
DANMU_RULES_DEFAULT = {
    "auto": "keyword",      # off 只记录 | keyword 命中关键词才答 | all 每条都答
    "interval": 4.0,        # 模拟回放的间隔（秒）
    "cooldown": 12.0,       # 同一个人多久内只答一次
    "gap": 3.0,             # 全局最小应答间隔（防止刷屏把队列塞爆）
    "max_queue": 4,         # 队列超过就不接新弹幕（她已经忙不过来了）
    "max_len": 80,          # 超过这么长的弹幕不理（多半是复制的歌词/广告）
    "song": True,           # 允许弹幕点歌
    "song_lead": True,      # 点歌时先垫一句「我这就唱」
    "token": "",            # 外部推送的令牌，空 = 不校验（只听过本机）
}

# 话术池：同一类多备几句，随机取，不然十条弹幕十条一样，一眼假。
DANMU_SAY = {
    "follow": ["谢谢{user}关注呀～喜欢我的话常来，我天天都在哦！",
               "{user}点关注啦，我记住你了！想听什么歌跟我说呀。",
               "哇，{user}关注我了，我开心得尾巴都要摇起来了～"],
    "hello": ["{user}来啦～我正等你呢，今天想聊点什么呀？",
              "你好呀{user}，看到你的弹幕我就精神了！"],
    "gift": ["谢谢{user}的礼物，你太破费啦～",
             "{user}又送我礼物，我都不知道怎么谢你好了。"],
    "praise": ["{user}说我可爱，我都不好意思啦～",
               "嘿嘿，{user}你这么夸我，我会当真的哦。"],
    "ask": ["{user}问的这个问题……我记下啦，等我想想怎么答你。",
            "这个有点难住我了{user}，我们换个话题好不好呀？"],
    "song": ["好呀{user}，我这就唱，你等我一下下哦～"],
    "song_ask": ["想听什么歌呀{user}？把歌词打在弹幕里，我就唱给你听。",
                 "{user}你说个歌名、或者把歌词发我，我唱给你听哦～"],
    "busy": ["{user}，我还在准备上一首呢，等我唱完就轮到你哦～"],
    "all": ["{user}说「{text}」，我听到啦！",
            "「{text}」——{user}你是不是在跟我说话呀？"],
}
DANMU_EMO = {"follow": "开心", "hello": "开心", "gift": "害羞", "praise": "害羞",
             "ask": "疑惑", "song": "开心", "song_ask": "中性", "busy": "中性",
             "all": "中性"}

# 每个形象的应答口吻。没配的角色回落到上面那套（大肥鱼的奶气版）。
# 改台词时注意：这些都是会被 TTS 真念出来的，写太长会挤爆队列。
DANMU_SAY_BY_CHAR = {
    "lin": {
        "follow": ["{user}……关注了。行，我记住了。",
                   "又来一个。{user}，别光看着，说话。"],
        "hello": ["{user}。来了。", "嗯。{user}，有事说事。"],
        "gift": ["{user}，礼物收下。别乱花钱。",
                 "……谢了，{user}。下次不必。"],
        "praise": ["{user}，我知道我好看。不用你说。",
                   "……嗯。这话我听着还行。"],
        "ask": ["{user}这个问题……问得好。我记下了。",
                "别问这么多。{user}，换个话题。"],
        "song": ["{user}要听歌？行吧。等我一下。",
                 "唱就唱。{user}，别催。"],
        "song_ask": ["唱什么。歌词发过来。", "{user}，把歌词打出来。快点。"],
        "busy": ["{user}，上一首还没完。等着。", "急什么。{user}，排队。"],
        "all": ["「{text}」……{user}，你在跟我说话。",
                "{user}，{text}。嗯，听见了。"],
    },
    "su": {
        "follow": ["{user}……既然来了，便留下罢。", "{user}点了关注。我记下了。"],
        "hello": ["{user}。你来了。", "嗯。{user}，坐下说话。"],
        "gift": ["{user}，不必如此破费。", "心意已收。{user}，多谢。"],
        "praise": ["{user}谬赞了。", "……你这样说，我倒不知如何应。"],
        "ask": ["{user}所问，容我想想。", "此事……我尚不知。{user}，换个话题罢。"],
        "song": ["好。{user}，且听我唱。", "{user}想听，我便唱一曲。"],
        "song_ask": ["{user}想听什么。歌词说与我听。",
                     "把歌词说与我。我唱给{user}听。"],
        "busy": ["{user}，待我唱完这一曲。", "稍候。{user}，还差一句。"],
        "all": ["「{text}」。{user}，我听见了。", "{user}说「{text}」……嗯。"],
    },
}
DANMU_EMO_BY_CHAR = {
    "lin": {"follow": "中性", "hello": "中性", "gift": "生气", "praise": "中性",
            "ask": "疑惑", "song": "中性", "song_ask": "中性", "busy": "生气",
            "all": "中性"},
    "su": {"follow": "中性", "hello": "中性", "gift": "中性", "praise": "害羞",
           "ask": "疑惑", "song": "中性", "song_ask": "中性", "busy": "中性",
           "all": "中性"},
}


def _danmu_say(kind):
    """按当前形象取应答模板。kind 不存在时用 all。"""
    d = DANMU_SAY_BY_CHAR.get(_live_char()) or DANMU_SAY
    return d.get(kind) or d["all"]


def _danmu_emo(kind):
    d = DANMU_EMO_BY_CHAR.get(_live_char()) or DANMU_EMO
    return d.get(kind, "中性")

# 顺序＝优先级：既说「关注」又说「唱歌」的，先谢关注（观众更在意被看见）
DANMU_KEYWORDS = (
    ("follow", ("关注", "点了", "已关注", "灯牌", "粉丝团")),
    ("gift", ("礼物", "小心心", "玫瑰", "火箭", "嘉年华", "打赏")),
    ("song", ("点歌", "唱一首", "唱一个", "唱首", "来一首", "来一段", "唱给", "唱歌", "唱吧")),
    ("praise", ("可爱", "好看", "漂亮", "喜欢你", "好听", "好萌", "好治愈", "声音好")),
    ("hello", ("你好", "在吗", "哈喽", "hi", "hello", "来了", "晚上好", "早上好", "晚安")),
)

_dc = {"source": "", "cfg": {}, "rules": {}}
DANMU = {"src": None, "name": "", "cfg": {}, "log": [], "last": None,
         "rules": dict(DANMU_RULES_DEFAULT), "users": {}, "seen": {},
         "last_reply": 0.0, "replied": 0, "skipped": 0, "started": 0.0, "err": ""}
_DANMU_LOCK = threading.Lock()


def _danmu_conf():
    d = {"source": "", "cfg": {}, "rules": dict(DANMU_RULES_DEFAULT)}
    try:
        if os.path.exists(DANMU_CONF):
            raw = json.load(open(DANMU_CONF, encoding="utf-8")) or {}
            if isinstance(raw.get("rules"), dict):
                d["rules"].update(raw["rules"])
            if isinstance(raw.get("cfg"), dict):
                d["cfg"] = raw["cfg"]
            d["source"] = str(raw.get("source") or "")
    except Exception as e:
        print("[warn] live_danmu.json 读取失败：", e)
    return d


def _danmu_save():
    try:
        os.makedirs(os.path.dirname(DANMU_CONF), exist_ok=True)
        with open(DANMU_CONF, "w", encoding="utf-8") as f:
            json.dump({"source": DANMU["name"], "cfg": DANMU["cfg"],
                       "rules": DANMU["rules"]}, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("[warn] live_danmu.json 写入失败：", e)


# 启动时读一次配置（规则/上次的源参数）。**不自动开源**：采集器是外部进程，
# 开机就拉起会在用户不知情的时候连网/占资源。界面里点「开始」才算数。
try:
    _dc = _danmu_conf()
    DANMU["rules"].update(_dc.get("rules") or {})
    DANMU["cfg"] = _dc.get("cfg") or {}
except Exception as _e:
    print("[warn] 弹幕配置初始化失败：", _e)


def _danmu_rules():
    return DANMU.get("rules") or dict(DANMU_RULES_DEFAULT)


def _danmu_kind(text):
    """这条弹幕属于哪一类。认不出返回空串（关键词模式下就不答）。"""
    low = text.lower()
    for kind, words in DANMU_KEYWORDS:
        for w in words:
            if w.isascii():
                if re.search(r"\b%s\b" % re.escape(w), low):
                    return kind
            elif w in text:
                return kind
    if re.search(r"[?？]|吗|怎么|为什么|多少|几岁|哪个", text):
        return "ask"
    return ""


def _danmu_lyric(text):
    """从「点歌！小星星眨眼睛…」里剥出真正的歌词。"""
    s = (text or "").strip()
    # 称呼前缀按当前形象动态拼：切到某个角色后「某某唱个歌」也要能剥干净
    try:
        cn = re.escape(_live_char(meta=True)["name"])
    except Exception:
        cn = "大肥鱼"
    s = re.sub(r"^(%s|大肥鱼|肥鱼|主播|小妹妹|小姐姐|帅哥)" % cn, "", s)
    s = re.sub(r"^(帮我|给我|能不能|可以|麻烦你|请|那就)", "", s)
    s = re.sub(r"^(点歌|唱一首|唱一个|唱一段|唱首|来一首|来一段|唱|来)[，,：:！!。\s]*", "", s)
    s = re.sub(r"^(吧|呀|呗|好不好|行吗|好吗)[！!。~～\s]*$", "", s)
    return s.strip(" ，,。.!！~～：:")


def _danmu_touch(user):
    with _DANMU_LOCK:
        DANMU["users"][user] = time.time()
        DANMU["last_reply"] = time.time()
        if len(DANMU["users"]) > 300:
            now = time.time()
            for k, t in list(DANMU["users"].items()):
                if now - t > 900:
                    DANMU["users"].pop(k, None)


def _danmu_enqueue_say(text, emo, user):
    try:
        return _live_q_add(kind="say", text=text, emotion=emo, user=user, source="danmu")
    except ValueError:
        return None


def _danmu_reply(m):
    """一条弹幕 → 决定答不答、答什么、要不要点歌。只做决策，不做重活。"""
    r = _danmu_rules()
    auto = str(r.get("auto") or "keyword")
    text = (m.get("text") or "").strip()
    user = (m.get("user") or "观众")[:16]
    if auto == "off":
        return {"act": "skip", "why": "应答已关"}
    if len(text) > int(r.get("max_len") or 80):
        return {"act": "skip", "why": "太长"}
    if re.fullmatch(r"(6+|哈+|啊+|哦+|嗯+|233+|\.{2,}|…+|~+)", text):
        return {"act": "skip", "why": "水弹幕"}

    kind = _danmu_kind(text)
    if auto == "keyword" and not kind:
        return {"act": "skip", "why": "没命中关键词"}

    now = time.time()
    cool = float(r.get("cooldown") or 0)
    gap = float(r.get("gap") or 0)
    key = "%s|%s" % (user, text[:40])
    with _DANMU_LOCK:
        if cool > 0 and now - float(DANMU["users"].get(user) or 0) < cool:
            return {"act": "skip", "why": "同一人冷却"}
        if gap > 0 and now - float(DANMU["last_reply"] or 0) < gap:
            return {"act": "skip", "why": "弹幕太密"}
        if now - float(DANMU["seen"].get(key) or 0) < 120:
            return {"act": "skip", "why": "重复"}

    if _live_q_len() >= int(r.get("max_queue") or 4):
        return {"act": "skip", "why": "队列满"}

    # 只有真的要答的那条才记进「已处理」。前面因为队列满/太密被挡掉的，不拉黑 ——
    # 否则等下她不忙了，同一句话发第二次会被判「重复」，观众会觉得她装死。
    with _DANMU_LOCK:
        DANMU["seen"][key] = now
        if len(DANMU["seen"]) > 600:
            for k, t in list(DANMU["seen"].items()):
                if now - t > 900:
                    DANMU["seen"].pop(k, None)

    # 点歌：歌词够长才真出歌，否则反问她唱什么
    if kind == "song" and r.get("song", True):
        lyric = _danmu_lyric(text)
        if len(lyric) >= 8:
            title = (re.split(r"[，,。！!？?\s]+", lyric)[0] or lyric)[:14]
            if r.get("song_lead", True):
                _danmu_enqueue_say(random.choice(_danmu_say("song")).format(user=user),
                                   _danmu_emo("song"), user)
            try:
                res = _live_q_add(kind="song", lyrics=lyric, title=title, seconds=20,
                                  emotion=_danmu_emo("song"), user=user, source="danmu")
            except ValueError as e:
                _danmu_enqueue_say(random.choice(_danmu_say("busy")).format(user=user),
                                   _danmu_emo("busy"), user)
                _danmu_touch(user)
                return {"act": "say", "why": "点歌失败→垫话", "say": str(e)[:40]}
            _danmu_touch(user)
            return {"act": "song", "why": "点歌", "no": res["no"], "say": "唱「%s」" % title}
        kind = "song_ask"

    tmpl = _danmu_say(kind)
    say = random.choice(tmpl).format(user=user, text=text)
    try:
        res = _live_q_add(kind="say", text=say, emotion=_danmu_emo(kind),
                          user=user, source="danmu")
    except ValueError as e:
        return {"act": "skip", "why": str(e)[:40]}
    _danmu_touch(user)
    return {"act": "say", "why": kind or "通用", "say": say, "no": res["no"]}


def _danmu_handle(m):
    """适配器回调：记日志 + 自动应答。任何异常都不许冒到采集线程里。"""
    res = {"act": "skip", "why": "", "say": "", "no": 0}
    try:
        res.update(_danmu_reply(m) or {})
    except Exception as e:
        res = {"act": "skip", "why": "应答出错 %s" % str(e)[:80], "say": "", "no": 0}
    rec = dict(m)
    rec.update(res)
    with _DANMU_LOCK:
        DANMU["log"].append(rec)
        DANMU["log"] = DANMU["log"][-200:]
        DANMU["last"] = rec
        if res.get("act") == "skip":
            DANMU["skipped"] += 1
        else:
            DANMU["replied"] += 1
    return rec


class DanmuStartReq(BaseModel):
    source: str = "mock"
    cfg: dict | None = None
    rules: dict | None = None


@app.get("/api/live/danmu/status")
def danmu_status():
    src = DANMU.get("src")
    st = src.status() if src else {"label": "关闭", "running": False, "started": 0,
                                   "count": 0, "skipped": 0, "err": ""}
    return JSONResponse({
        "ok": True, "name": DANMU["name"], "running": bool(st.get("running")),
        "label": st.get("label"),
        "since": st.get("started") or 0, "count": st.get("count") or 0,
        "dropped": st.get("skipped") or 0,
        "replied": DANMU["replied"], "skipped": DANMU["skipped"],
        "err": st.get("err") or DANMU["err"] or "",
        "sources": _danmu_describe(), "rules": _danmu_rules(),
        "cfg": DANMU["cfg"], "queue": _live_q_len(),
        "log": DANMU["log"][-40:], "last": DANMU["last"],
        "saved": _danmu_conf().get("source") or "",
        "push_url": "/api/live/danmu/push",
    }, headers={"Cache-Control": "no-store"})


@app.post("/api/live/danmu/start")
def danmu_start(req: DanmuStartReq):
    danmu_stop()
    src_name = str(req.source or "").strip().lower()
    if src_name in ("", "off", "none"):
        return {"ok": True, "running": False}
    if _danmu_create is None:
        raise HTTPException(500, "adapters/danmu 没加载起来，看控制台启动日志")
    if req.rules:
        DANMU["rules"].update({k: v for k, v in req.rules.items() if v is not None})
    cfg = dict(req.cfg if req.cfg is not None else
               (DANMU["cfg"] if src_name == DANMU["name"] else {}))
    if src_name == "mock":
        cfg.setdefault("interval", DANMU["rules"].get("interval") or 4)
    if src_name == "push":
        cfg.setdefault("token", DANMU["rules"].get("token") or "")
    try:
        src = _danmu_create(src_name, cfg, _danmu_handle)
        src.start()
    except Exception as e:
        DANMU["err"] = str(e)[:300]
        raise HTTPException(400, str(e)[:300])
    DANMU.update(src=src, name=src_name, cfg=cfg, err="", started=time.time(),
                 users={}, seen={}, last_reply=0.0)
    _danmu_save()
    _live_mark("📡 弹幕源启动：%s" % (src.label or src_name))
    return {"ok": True, "running": True, "name": src_name, "label": src.label}


@app.post("/api/live/danmu/stop")
def danmu_stop():
    src = DANMU.get("src")
    if src is not None:
        try:
            src.stop()
        except Exception:
            pass
        _live_mark("📡 弹幕源已停：%s" % (DANMU.get("name") or ""))
    DANMU.update(src=None, name="", started=0.0, users={}, seen={}, last_reply=0.0)
    _danmu_save()
    return {"ok": True, "running": False}


@app.post("/api/live/danmu/config")
def danmu_config(req: dict):
    body = req or {}
    rules = body.get("rules") if isinstance(body.get("rules"), dict) else body
    for k in ("auto", "interval", "cooldown", "gap", "max_queue", "max_len",
              "song", "song_lead", "token"):
        if k in rules and rules[k] is not None:
            DANMU["rules"][k] = rules[k]
    src = DANMU.get("src")
    name = getattr(src, "name", "") if src is not None else ""
    if name == "mock" and "interval" in rules:
        try:
            src.interval = max(0.5, min(120.0, float(rules["interval"])))
        except Exception:
            pass
    if name == "push" and "token" in rules:
        src.token = str(rules["token"] or "")
    _danmu_save()
    return {"ok": True, "rules": DANMU["rules"]}


@app.post("/api/live/danmu/push")
async def danmu_push(request: Request):
    """外部采集器把弹幕推进来。单条 dict 或数组都行。"""
    src = DANMU.get("src")
    if src is None or getattr(src, "name", "") != "push":
        raise HTTPException(409, "弹幕源没切到「外部推送」（📡 弹幕源 → 选「外部推送」→ 开始）")
    token = (request.headers.get("x-danmu-token")
             or request.query_params.get("token") or "")
    if not src.check_token(token):
        raise HTTPException(403, "token 不对")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, '要 JSON：{"user":"小鱼干","text":"你好呀"}')
    items = body if isinstance(body, list) else [body]
    n = src.feed(items)
    return {"ok": True, "accepted": n, "count": src.count}


@app.post("/api/live/danmu/clear")
def danmu_clear():
    with _DANMU_LOCK:
        n = len(DANMU["log"])
        DANMU["log"] = []
        DANMU["last"] = None
        DANMU["replied"] = 0
        DANMU["skipped"] = 0
    return {"ok": True, "removed": n}


# ============================================================================
# 画布通道（无限画布 / 节点出图出片）
# ----------------------------------------------------------------------------
# 设计要点：
# 1. 画布产物**全部**落在 canvas_out/<画布id>/ 下，绝不写进用户剧集目录
#    （豆包包 key 恒为「图片1…」，跨剧集/跨画布必然重名，这是本项目已经踩过的坑）。
# 2. 出片不重造渲染 worker：把节点图编译成一个"虚拟剧集"（同 schema 的 JSON + assets/），
#    临时切 STATE 后直接复用 _render_meta_html + build_render_args + batch_render_pipeline。
#    这样 9 参考图、尾帧通道、参数映射全都与整片渲染完全一致，不会漂移。
# 3. 与整片渲染互斥：RENDER 在跑时画布任务直接拒绝，避免两路抢同一个 ComfyUI。
# ============================================================================
CANVAS_ROOT = os.path.join(HERE, "canvas_out")
CV_TASKS = {}
CV_LOCK = threading.Lock()
CV_MAX_KEEP = 200
# 跨画布全局串行队列：一台机器只有一块卡，多个画布同时提交也不能真并行。
# 队列只保证「先来先跑」，界面按排队位次显示；同一节点重复提交会被挡掉。
CV_Q = []
CV_RUN = {"tid": None}
# 用户主动取消的任务。只影响画布自己的任务，与整片渲染的 RENDER["stop"] 完全隔离。
CV_CANCEL = set()


class CvGenReq(BaseModel):
    cid: str = ""
    nodeId: str = ""
    prompt: str = ""
    refs: list = []
    ratio: str = "16:9"
    seed: int = 0
    engine: str = ""


class CvRunReq(BaseModel):
    cid: str = ""
    nodeId: str = ""
    title: str = ""
    prompt: str = ""
    refs: list = []
    model: str = ""
    ratio: str = "16:9"
    dur: int = 5
    seed: int = 0
    # 首帧续接：上一段视频的产物 URL/路径（画布上「视频节点 → 视频节点」连线）
    firstFrame: str = ""


class CvPreReq(BaseModel):
    cid: str = ""
    nodes: list = []
    edges: list = []


class CvLlmReq(BaseModel):
    """无限画布 · 提示词助手：write=按想法写词 / polish=润色 / caption=看图反推"""
    mode: str = "polish"
    text: str = ""
    image: str = ""        # dataURL 或可由 _cv_ref_path 解析的路径/URL
    refs: list = []
    cid: str = ""
    model: str = ""
    hint: str = ""


class CvPromoteReq(BaseModel):
    """画布产物 → 当前剧集资产库（唯一会写剧集目录的画布动作，必须用户显式点）"""
    cid: str = ""
    nodeId: str = ""
    out: str = ""
    key: str = ""
    name: str = ""
    typ: str = "other"
    # 覆盖已存在的同 key 资产。旧代码里直接读 req.overwrite 却没在模型上声明，
    # 一旦 key 撞车就是 AttributeError（500），这条补上。
    overwrite: bool = False


class CvPromoteBatchReq(BaseModel):
    """一次把多张画布出图存进资产库。

    items: [{nodeId, out, key, name, typ}]；key 留空则自动取「图片N」下一个号。
    """
    cid: str = ""
    items: list = []
    overwrite: bool = False
    typ: str = "other"
    overwrite: bool = False


def _cv_safe(s):
    """画布 id → 安全目录名（用户目录下出现的东西必须是可预期的）"""
    return re.sub(r"[^\w\-]+", "_", str(s or ""))[:40] or "default"


def _cv_dir(cid):
    p = os.path.join(CANVAS_ROOT, _cv_safe(cid))
    os.makedirs(os.path.join(p, "assets"), exist_ok=True)
    os.makedirs(os.path.join(p, "gen"), exist_ok=True)
    os.makedirs(os.path.join(p, "out"), exist_ok=True)
    return p


def _cv_url(path):
    """绝对路径 → 前端可访问的 URL（限定在 CANVAS_ROOT 内）"""
    try:
        import urllib.parse as _up
        rel = os.path.relpath(os.path.abspath(path), os.path.abspath(CANVAS_ROOT))
        if rel.startswith(".."):
            return ""
        return "/api/canvas/file?p=" + _up.quote(rel.replace("\\", "/"))
    except Exception as _e:
        _log("画布 URL 构造失败：%s（%s）" % (_e, path))
        return ""


def _cv_aspect(a):
    """画布给的比例 → 管线认的 aspect 串（与资产出图保持同一套写法）"""
    a = str(a or "16:9")
    return {
        "16:9": "16:9 (Widescreen)", "9:16": "9:16 (Portrait Widescreen)",
        "1:1": "1:1 (Square)", "3:4": "3:4 (Portrait Standard)", "4:3": "4:3 (Standard)",
    }.get(a, a)


def _cv_ref_path(cid, ref):
    """把画布上的一条 ref 解析成本地文件。

    ref 可能是：资产 key（图片1）/ 画布产物文件名 / 绝对路径 / 带 URL 的产物。
    """
    s = str(ref or "").strip()
    if not s:
        return ""
    if s.startswith("/api/canvas/file?p="):
        try:
            import urllib.parse as _up
            s = _up.unquote(s.split("p=", 1)[1])
        except Exception:
            return ""
    if os.path.isabs(s) and os.path.isfile(s):
        return s
    d = _cv_dir(cid)
    for sub in ("", "assets", "gen", "out", "uploads"):
        p = os.path.join(d, sub, os.path.basename(s)) if sub else os.path.join(d, os.path.basename(s))
        if os.path.isfile(p):
            return p
    # 剧集资产表（图片1 → 真实 jpg/png）
    try:
        p = _asset_map().get(s)
        if p and os.path.isfile(p):
            return p
    except Exception:
        pass
    try:
        p = _asset_map().get(os.path.splitext(os.path.basename(s))[0])
        if p and os.path.isfile(p):
            return p
    except Exception:
        pass
    return ""


def _cv_out_local(cid, out):
    """画布产物 → 本地路径。只认 canvas_out 里面的东西，绝不回落到剧集资产。"""
    s = str(out or "").strip()
    if not s:
        return ""
    if s.startswith("/api/canvas/file?p="):
        try:
            import urllib.parse as _up
            s = _up.unquote(s.split("p=", 1)[1])
        except Exception:
            return ""
    root = os.path.abspath(CANVAS_ROOT)
    cands = []
    if os.path.isabs(s):
        cands.append(os.path.abspath(s))
    else:
        cands.append(os.path.abspath(os.path.join(root, s)))
        d = _cv_dir(cid)
        for sub in ("out", "gen", "uploads", ""):
            cands.append(os.path.abspath(os.path.join(d, sub, os.path.basename(s))))
    for p in cands:
        if p.startswith(root) and os.path.isfile(p):
            return p
    return ""


def _cv_task_new(kind, cid, node_id):
    tid = "t_" + secrets.token_hex(6)
    with CV_LOCK:
        CV_TASKS[tid] = {"id": tid, "kind": kind, "cid": _cv_safe(cid),
                         "nodeId": node_id, "state": "queued", "msg": "",
                         "out": "", "elapsed": 0, "created": time.time()}
        if len(CV_TASKS) > CV_MAX_KEEP:
            for old in sorted(CV_TASKS, key=lambda k: CV_TASKS[k]["created"])[:len(CV_TASKS) - CV_MAX_KEEP]:
                CV_TASKS.pop(old, None)
    return tid


def _cv_task_set(tid, **kw):
    with CV_LOCK:
        t = CV_TASKS.get(tid)
        if t:
            t.update(kw)
            if t.get("created"):
                t["elapsed"] = round(time.time() - t["created"], 1)


def _cv_queue_pos(tid):
    """排队位次（1 = 下一个跑）；不在队列里返回 0"""
    with CV_LOCK:
        for i, it in enumerate(CV_Q):
            if it.get("tid") == tid:
                return i + 1
    return 0


def _cv_pump():
    """队列泵：空闲就取队首开跑。跨画布共用一条队。"""
    with CV_LOCK:
        if CV_RUN["tid"]:
            return
        if not CV_Q:
            return
        it = CV_Q.pop(0)
        CV_RUN["tid"] = it["tid"]
    tid, req = it["tid"], it["req"]
    _cv_task_set(tid, state="running", msg="已出队，准备中…", queuePos=0)

    def _wrap():
        try:
            _cv_worker(tid, req)
        except Exception as e:
            _cv_task_set(tid, state="error", msg=("%s: %s" % (type(e).__name__, e))[:300])
        finally:
            CV_CANCEL.discard(tid)
            with CV_LOCK:
                if CV_RUN["tid"] == tid:
                    CV_RUN["tid"] = None
            threading.Thread(target=_cv_pump, daemon=True).start()

    threading.Thread(target=_wrap, daemon=True).start()


def _cv_enqueue(tid, req):
    with CV_LOCK:
        CV_Q.append({"tid": tid, "req": req})
    _cv_pump()


def _cv_queue_snapshot():
    """前端排队表用：谁在跑、谁在等（跨画布）"""
    with CV_LOCK:
        running = None
        rt = CV_RUN.get("tid")
        if rt and CV_TASKS.get(rt):
            t = CV_TASKS[rt]
            running = {"taskId": rt, "cid": t.get("cid"), "nodeId": t.get("nodeId"),
                       "elapsed": t.get("elapsed"), "created": t.get("created"),
                       "backend": t.get("backend"), "msg": t.get("msg") or "",
                       "route": t.get("route") or "", "params": t.get("params") or "",
                       "plan": t.get("plan") or [], "stageIdx": t.get("stageIdx", 0),
                       "stageT0": t.get("stageT0")}
        queued = []
        for i, it in enumerate(CV_Q):
            t = CV_TASKS.get(it["tid"]) or {}
            queued.append({"taskId": it["tid"], "cid": t.get("cid"),
                           "nodeId": t.get("nodeId"), "pos": i + 1})
    return {"running": running, "queued": queued}


def _cv_resolve_port(logfn=None):
    """解析出「这一单该打哪个端口」，与 _render_worker 里的分支保持同一份规则。

    返回 (port, note)。四条通道：本机 ComfyUI / custom / rhtv / runninghub。
    """
    say = logfn or (lambda m: None)
    port = "8188"
    be = _render_backend()
    if be == "custom":
        p = custom_api.video_proxy(prefer=(_gen_settings().get("custom_video_id") or ""), log=_rh_log)
        p.last_error = ""
        p.fatal = ""
        say("🔌 云端渲染：自定义接口「%s」（代理 127.0.0.1:%d）" % (p.item.get("name"), p.port))
        return str(p.port), be
    if be == "rhtv":
        cfg = _rhtv_cfg()
        if not (cfg.get("jwt") or "").strip():
            raise RuntimeError("rhTV 通道已开启，但没填登录态 JWT（⚙ 设置 → 云端渲染 → rhTV）")
        if not str(cfg.get("canvas_id") or "").strip().isdigit():
            raise RuntimeError("rhTV 通道需要画布 ID（纯数字）")
        p = rhtv_bridge.shared(cfg, log=_rh_log)
        p.last_error = ""
        p.fatal = ""
        say("🆓 云端渲染：rhTV 画布（代理 127.0.0.1:%d · 画布 %s）" % (p.port, cfg.get("canvas_id")))
        return str(p.port), be
    if be == "runninghub":
        cfg = _rh_cfg()
        if not (cfg.get("api_key") or "").strip():
            raise RuntimeError("云端渲染已开启，但没填 RunningHub API Key（⚙ 设置 → 云端渲染）")
        p = rh_bridge.shared(cfg, log=_rh_log)
        p.last_error = ""
        p.fatal = ""
        say("☁️ 云端渲染：RunningHub（代理 127.0.0.1:%d）" % p.port)
        return str(p.port), be
    if be == "autodl":
        cfg = _autodl_cfg()
        if not (cfg.get("host") or "").strip():
            raise RuntimeError("AutoDL 后端已开启，但没填实例地址（⚙ 设置 → 云端渲染 → AutoDL）")
        p = autodl_bridge.shared(cfg, log=_rh_log)
        p.last_error = ""
        p.fatal = ""
        say("🟢 云端渲染：AutoDL（隧道 127.0.0.1:%d → %s）" % (p.port, cfg.get("host")))
        return str(p.port), be
    return port, be


@app.api_route("/api/canvas/file", methods=["GET"])
def api_canvas_file(p: str = ""):
    """画布产物读取（视频要 Range，FileResponse 自带）"""
    root = os.path.abspath(CANVAS_ROOT)
    fp = os.path.abspath(os.path.join(root, p or ""))
    if not fp.startswith(root + os.sep) or not os.path.isfile(fp):
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(fp, headers={"Cache-Control": "no-cache"})


@app.post("/api/canvas/gen")
def api_canvas_gen(req: CvGenReq):
    """节点出图：不依赖当前剧集，产物进 canvas_out/<cid>/gen/"""
    desc = (req.prompt or "").strip()
    if not desc:
        return {"ok": False, "msg": "请先写提示词"}
    d = _cv_dir(req.cid)
    gdir = os.path.join(d, "gen")
    node = re.sub(r"[^\w\-]+", "_", req.nodeId or "node")[:40] or "node"
    dst = os.path.join(gdir, "%s_%s.png" % (node, time.strftime("%H%M%S")))

    src_path = ""
    for r in (req.refs or [])[:1]:
        src_path = _cv_ref_path(req.cid, r)
        if src_path:
            break

    eng_raw = (req.engine or "online").strip().lower()
    if eng_raw in ("local", "comfyui", "qwen"):
        # 本地 Qwen-Image 2.1（ComfyUI，8 步 Turbo）：连了参考图走 edit 工作流，没连走 t2i
        try:
            from core import studio_ext as _se, workflow_slots as _ws, local_power as _lp
        except Exception as e:
            return {"ok": False, "msg": "本地工作流模块不可用：%s" % e}
        wid = "qwen_image_2_1_edit" if src_path else "qwen_image_2_1_t2i"
        item, wf = _ws.get_workflow(wid)
        if not item or not wf:
            return {"ok": False, "msg": "本地工作流 %s 不存在（工坊 → 工作流槽位）" % wid}
        base = _se._local_base(None, wid)
        ok, why = _lp.acquire_comfy(base)
        if not ok:
            return {"ok": False, "msg": "本机 ComfyUI 未就绪：%s" % why}
        try:
            wh = {"16:9": (1344, 768), "9:16": (768, 1344), "1:1": (1024, 1024),
                  "3:4": (960, 1280), "4:3": (1280, 960)}.get(req.ratio or "16:9", (1024, 1024))
            seedv = int(req.seed or 0) or int(time.time() * 1000) % 2147483647
            values = {"prompt": desc, "negative_prompt": "", "seed": seedv,
                      "steps": 8, "cfg": 1.0, "width": wh[0], "height": wh[1], "lora_strength": 1.0}
            if src_path:
                try:
                    values["ref_image_1"] = _se._comfy_upload(base, src_path, "cv_ref.png")
                    values["resolution"] = 1024
                except Exception as e:
                    return {"ok": False, "msg": "上传参考图到 ComfyUI 失败：%s" % e}
            res = _ws.resolve_workflow(wf, (item or {}).get("slots") or _ws.guess_slots(wf), values)
            if not res.get("ok") or res.get("unresolved_placeholders"):
                return {"ok": False, "msg": "工作流槽位回填失败：%s"
                        % str(res.get("msg") or res.get("unresolved_placeholders"))[:160]}
            try:
                pid = _se._comfy_submit(base, res["workflow"])
                imgs, secs = _se._comfy_wait(base, pid, timeout=1800)
            except Exception as e:
                return {"ok": False, "msg": "本机 Qwen-Image 出图失败：%s" % str(e)[:200]}
            os.makedirs(gdir, exist_ok=True)
            p_out, raw = _se._comfy_fetch(base, imgs[0], gdir, prefix=node)
            return {"ok": True, "out": _cv_url(p_out), "file": os.path.basename(p_out),
                    "seed": seedv, "seconds": secs}
        except Exception as e:
            return {"ok": False, "msg": "本机 Qwen-Image 出图异常：%s" % e}
        finally:
            try:
                _lp.release_comfy(base)
            except Exception:
                pass
    engine, provider, key, err = _resolve_engine(req.engine or "online")
    if engine == "online" and err:
        return {"ok": False, "msg": err}
    if engine != "online":
        return {"ok": False, "msg": "画布出图支持：在线（wanx）或 本地 Qwen-Image 2.1（ComfyUI）"}
    try:
        if src_path:
            ok, raw, msg = _online_edit(src_path, desc, provider, key)
        else:
            ok, raw, msg = _online_gen(desc, _cv_aspect(req.ratio), provider, key)
        if not ok:
            return {"ok": False, "msg": msg}
        with open(dst, "wb") as f:
            f.write(raw)
    except Exception as e:
        return {"ok": False, "msg": "在线出图失败：%s" % e}
    return {"ok": True, "out": _cv_url(dst), "file": os.path.basename(dst)}


_CV_LLM_SYS = "你是漫剧分镜与 AI 绘图的提示词工程师。只输出最终提示词正文，不要解释、不要标题、不要分点、不要引号。"
_CV_LLM_KIND = {
    "write": ("根据用户的画面想法写一段中文生图提示词（可直接喂给 Qwen-Image 2.1 文生图）："
              "先写主体（人数、外形、发色、衣着、姿态与朝向），再写动作、环境背景、景别构图、光线色调、画风质感。"
              "画面要具体可见，不写剧情因果、不写人名、不用否定句。80–150 字，只输出这段提示词。"),
    "polish": ("把用户给的现有生图提示词改写得更准确、更具体，可直接喂给 Qwen-Image 2.1："
               "保留原意和主体不变，把模糊词换成可见细节（外形/衣着/姿态/环境/构图/光线/画风），"
               "删掉解释性文字和否定句；只输出改写后的提示词，不要解释改了什么。"),
    "caption": ("看用户给的图片，写一段可直接用于 Qwen-Image 2.1 文生图的中文画面提示词："
                "只写画面里真实可见的内容——人物数量与外形（发色发型、头饰、五官气质、衣着配色、姿态朝向）、"
                "前景与背景环境、构图与视角、光线与色调、画风；若图是角色多视图/设定板，就描述这个角色并注明是角色设定图。"
                "不要解释，不写人名，不用否定句，不超过 120 字。"),
}


@app.post("/api/canvas/llm")
def api_canvas_llm(req: CvLlmReq):
    """无限画布 · 提示词助手（默认本机 Qwen4-35B：免 Key、可看图）：写提示词 / 润色 / 看图反推。"""
    mode = (req.mode or "polish").strip().lower()
    if mode not in _CV_LLM_KIND:
        return {"ok": False, "msg": "mode 只能是 write / polish / caption"}
    model = req.model if req.model in AGENT_MODELS else "qwen4-local"
    prov = AGENT_MODELS[model]["provider"]
    text = (req.text or "").strip()
    hint = (req.hint or "").strip()
    img_b64 = ""
    if mode == "caption":
        if (req.image or "").startswith("data:image/"):
            img_b64 = req.image.split(",", 1)[1] if "," in req.image else ""
        else:
            raw = ""
            cand = ([req.image] if req.image else []) + [str(x) for x in (req.refs or [])[:1]]
            for c in cand:
                try:
                    p = _cv_ref_path(req.cid, c) if req.cid else ""
                    if not p and os.path.isfile(str(c)):
                        p = str(c)
                    if p and os.path.isfile(p):
                        raw = p
                        break
                except Exception:
                    continue
            if raw:
                try:
                    import base64 as _b64, io as _io
                    from PIL import Image as _Im
                    im = _Im.open(raw).convert("RGB")
                    im.thumbnail((768, 768))
                    buf = _io.BytesIO()
                    im.save(buf, "JPEG", quality=82)
                    img_b64 = _b64.b64encode(buf.getvalue()).decode()
                except Exception as e:
                    return {"ok": False, "msg": "读取图片失败：%s" % e}
        if not img_b64:
            return {"ok": False, "msg": "没找到可反推的图片：先给节点连一张参考图，或等节点出图后再点"}
    if mode == "caption":
        u_txt = ((("【补充要求】\n" + hint + "\n\n") if hint else "") + "请看这张图。").strip()
        content = [{"type": "text", "text": u_txt},
                   {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + img_b64}}]
    else:
        if mode == "polish":
            if not text:
                return {"ok": False, "msg": "先写点提示词再润色"}
            u_txt = "【现有提示词】\n" + text
        else:
            if not text:
                return {"ok": False, "msg": "先写一句画面想法"}
            u_txt = "【画面想法】\n" + text
        if hint:
            u_txt += "\n\n【补充要求】\n" + hint
        content = u_txt
    msgs = [{"role": "system", "content": _CV_LLM_SYS + "\n" + _CV_LLM_KIND[mode]},
            {"role": "user", "content": content}]
    # H3 六段式提示词润色后常有 1000–1600 字；max_tokens 给小了会被「思考+正文」吃满
    # 截在半句（实测 max_tokens=800 / reasoning=400 只回 475 字就断）。给足正文空间。
    extra = {"max_tokens": 6000}
    if prov == "strata":
        extra["reasoning_budget_tokens"] = 800
    t0 = time.time()
    try:
        data = _llm_chat(prov, model, msgs, temperature=0.4, timeout=900, extra_body=extra)
    except Exception as e:
        return {"ok": False, "msg": str(e)}
    ch = (data.get("choices") or [{}])[0]
    m = ch.get("message") or {}
    out = (m.get("content") or "").strip()
    if not out:
        out = (m.get("reasoning_content") or "").strip()
    out = out.strip().strip("`").strip().strip('"').strip()
    if not out:
        return {"ok": False, "msg": "模型没有返回内容"}
    truncated = (str(ch.get("finish_reason") or "").lower() == "length")
    return {"ok": True, "prompt": out[:8000], "model": model, "mode": mode,
            "truncated": truncated,
            "msg": ("模型输出达到长度上限，末尾可能不完整，可再点一次润色补齐" if truncated else ""),
            "seconds": round(time.time() - t0, 1)}


def _cv_build_act(req, adir, assets):
    """把一次画布出片请求编译成一幕（schema 与剧集 JSON 完全一致）"""
    refs, refs_meta = [], []
    orig_slot = {}
    for i, r in enumerate((req.refs or [])[:9]):
        src = _cv_ref_path(req.cid, r)
        if not src:
            raise RuntimeError("参考图找不到：%s" % r)
        key = "图片%d" % (i + 1)
        ext = os.path.splitext(src)[1].lower() or ".png"
        dst = os.path.join(adir, key + ext)
        if os.path.abspath(src) != os.path.abspath(dst):
            shutil.copy2(src, dst)
        note = os.path.splitext(os.path.basename(src))[0]
        # 画布提示词常沿用剧集资产号（图片5/图片8…）：把「原始号 → 本节点槽位」记下来，
        # 交给 _remap_picture_numbers 重排。<Picture N> 才能对上真正连进来的那张图。
        m_orig = re.match(r"^\s*图片\s*(\d+)", note)
        if m_orig:
            num = int(m_orig.group(1))
            if num not in orig_slot:
                orig_slot[num] = i + 1
        assets[key] = "%s：%s" % (key, note)
        refs.append("%s：%s" % (key, note))
        refs_meta.append({"slot": i + 1, "key": key, "role": "ref", "note": note})
    dur = max(1, min(15, int(req.dur or 5)))
    mm, ss = divmod(dur, 60)
    act = {
        "no": 1, "title": (req.title or "画布节点")[:40], "group": 1,
        "start": "00:00.000", "end": "%02d:%02d.000" % (mm, ss),
        "refs": refs, "refs_meta": refs_meta,
        "prompt": req.prompt or "", "dialogue": [], "shots": [],
    }
    if len(orig_slot) == len(refs) and any(k != v for k, v in orig_slot.items()):
        act["_cv_orig_slot"] = orig_slot
    return act


class _CvProgressIsolate:
    """把管线的断点文件指到画布自己的目录。

    管线内部（pyc）的 `load_render_progress` / `save_render_progress` 都通过模块级
    `render_progress_file()` 定位文件，所以这里只替换这个函数指针就够了：
    **磁盘上的 modules/render_progress.json 一个字节都不动**。
    比"备份→清空→还原"干净得多 —— 进程被杀也不会留下脏文件，也不会在那 8 分钟里
    让整片渲染的断点续传读到空表。
    """

    def __init__(self, path):
        self.path = path
        self.orig = None

    def __enter__(self):
        self.orig = getattr(UIL, "render_progress_file", None)
        if self.orig is not None:
            UIL.render_progress_file = lambda: self.path
        return self

    def __exit__(self, *exc):
        if self.orig is not None:
            UIL.render_progress_file = self.orig
        return False


def _cv_clip_frames(req, dst_dir, name, k=5):
    """画布 latent 片段续接：把 req.firstFrame（上一段成片）最后 k 帧抽成 png 序列。

    返回 (帧路径列表, 说明)；失败返回 ([], 原因)。k 取 continuity.CLIP_FRAMES 里的值（5 / 22）。
    """
    s = str(getattr(req, "firstFrame", "") or "").strip()
    if not s:
        return [], ""
    try:
        src = _cv_ref_path(req.cid, s)
    except Exception:
        src = ""
    if not src or not os.path.isfile(src):
        # 兜底：URL 指向的画布产物只认 canvas_out 内的本地文件（换画布/路径写法差异）
        try:
            src2 = _cv_out_local(req.cid, s)
        except Exception:
            src2 = ""
        if src2 and os.path.isfile(src2):
            src = src2
    if not src or not os.path.isfile(src):
        return [], "首帧源找不到：%s" % s[:80]
    if not src.lower().endswith((".mp4", ".webm", ".mov", ".mkv")):
        return [], "首帧源不是视频：%s" % os.path.basename(src)
    try:
        k = int(k or 5)
    except Exception:
        k = 5
    if k not in continuity.CLIP_FRAMES:
        k = 5
    sub = os.path.join(dst_dir, re.sub(r"[^\w\-]+", "_", str(name))[:40] + "_clip")
    try:
        os.makedirs(sub, exist_ok=True)
        for f in os.listdir(sub):
            if f.lower().endswith(".png"):
                os.remove(os.path.join(sub, f))
    except Exception as e:
        return [], "片段目录不可写：%s" % e
    try:
        dur = float(_probe_dur(src) or 0)
        if dur <= 0.05:
            return [], "读不到上一段时长"
        t0 = max(0.0, dur - (k / 24.0) - 0.02)
        _r = subprocess.run(
            [_ffmpeg_bin(), "-y", "-v", "error", "-ss", "%.3f" % t0, "-i", src,
             "-frames:v", str(k), "-fps_mode", "passthrough",
             os.path.join(sub, "f%02d.png")],
            capture_output=True, timeout=120)
        if _r.returncode != 0 and not any(f.endswith(".png") for f in os.listdir(sub)):
            _err = getattr(_r, "stderr", b"") or b""
            return [], "抽帧失败（rc=%s）：%s" % (_r.returncode, str(_err)[:120])
    except Exception as e:
        return [], "抽帧异常：%s" % e
    files = sorted(os.path.join(sub, f) for f in os.listdir(sub) if f.lower().endswith(".png"))
    if len(files) < k:
        if not files:
            return [], "抽帧失败"
        for i in range(len(files), k):
            shutil.copyfile(files[-1], os.path.join(sub, "f%02d.png" % i))
        files = sorted(os.path.join(sub, f) for f in os.listdir(sub) if f.lower().endswith(".png"))
    return files[:k], "末 %d 帧" % k


def _cv_first_frame_png(req, dst_dir, name):
    """画布首帧续接：把 req.firstFrame（上一个视频节点的成片）的末帧抽出来，清晰化存 png。

    返回 (png 路径 or None, 说明)；源缺失/不是视频/抽帧失败一律返回 (None, 原因)，不抛异常。
    抽帧口径与主链 _make_first 一致：片尾 0.10s 窗口里优先取最新帧，再走 _enhance_frame_file。
    """
    s = str(getattr(req, "firstFrame", "") or "").strip()
    if not s:
        return None, ""
    try:
        src = _cv_ref_path(req.cid, s)
    except Exception:
        src = ""
    if not src or not os.path.isfile(src):
        try:
            src2 = _cv_out_local(req.cid, s)
        except Exception:
            src2 = ""
        if src2 and os.path.isfile(src2):
            src = src2
    if not src or not os.path.isfile(src):
        return None, "首帧源找不到：%s" % s[:100]
    if not src.lower().endswith((".mp4", ".webm", ".mov", ".mkv")):
        return None, "首帧源不是视频：%s" % os.path.basename(src)
    try:
        os.makedirs(dst_dir, exist_ok=True)
        dst = os.path.join(dst_dir, re.sub(r"[^\w\-]+", "_", str(name))[:40] + "_first.png")
    except Exception as e:
        return None, "首帧图目录不可写：%s" % e
    try:
        if os.path.isfile(dst):
            os.remove(dst)
    except Exception:
        pass
    try:
        dur = _probe_dur(src)
        t_end = dur if dur and dur > 0.2 else 0.0
        ok, _v = _grab_sharp_frame(src, t_end, dst, max_back=0.10)
        if not ok:
            return None, "首帧抽帧失败"
        try:
            _enhance_frame_file(dst)
        except Exception:
            pass
        return dst, "上一段末帧 → 第 0 帧"
    except Exception as e:
        return None, "首帧抽帧异常：%s" % e


def _cv_run_tela(tid, req, d, adir, assets, data):
    """画布单个视频节点走 tela 单采通道（6 步快 4–5 倍）。

    复用整片 tela worker 同一套：prompt 先归一 <Picture N> 再按槽位重排、
    参考图 ASCII 化、按幕切 LoRA 链（画布按标题/提示词里「武戏/打斗」判，否则文戏链）。
    """
    try:
        act = (data.get("acts") or [{}])[0]
        cfg = tela_bridge._load_cfg()
        if not tela_bridge.tela_exe(cfg):
            raise RuntimeError("找不到 tela.exe（config/tela.json）")
        refs_paths = []
        for r in (act.get("refs") or []):
            k = str(r).split("：")[0]
            for fn in sorted(os.listdir(adir)):
                if fn.startswith(k + "."):
                    refs_paths.append(os.path.join(adir, fn))
                    break
        if not refs_paths:
            raise RuntimeError("tela 出片至少要 1 张参考图：先把图片节点连到本视频节点")
        safe = _cv_safe(req.cid) or "cv"
        work = os.path.join(_tela_work_dir(), "cv_" + safe)
        os.makedirs(work, exist_ok=True)
        node = re.sub(r"[^\w\-]+", "_", req.nodeId or "n")[:24] or "n"
        refs = tela_bridge.prepare_refs(refs_paths, cfg, os.path.join(work, "refs", node))
        _p, _add = prompt_with_dialogue(act, act.get("prompt") or "")
        _p = _norm_pic_alias(_p)
        try:
            _p, _rmap = _remap_picture_numbers(act, _p)
        except Exception:
            _rmap = None
        pf = os.path.join(work, "prompt_%s.txt" % node)
        with open(pf, "w", encoding="utf-8", newline="\n") as f:
            f.write(_p)
        ts = time.strftime("%Y%m%d_%H%M%S")
        sec = _act_dur(act)
        # 画布节点比例 → tela --size（原来不传 size 就永远是 16:9）
        _ratio = {"16:9": 16 / 9.0, "9:16": 9 / 16.0, "1:1": 1.0,
                  "3:4": 3 / 4.0, "4:3": 4 / 3.0}.get(str(getattr(req, "ratio", "") or "16:9"), 16 / 9.0)
        _tw, _th = tela_bridge._mp_size(cfg.get("mp", 0.5), ratio=_ratio)
        seed = int(getattr(req, "seed", 0) or 0) or (int(time.time()) % 2147483647)
        _lcfg = _lora_cfg()
        chain = []
        if _lcfg.get("enabled"):
            combat = _norm_loras(_lcfg)
            txt = ((req.title or "") + " " + (req.prompt or ""))[:300]
            is_fight = ("武戏" in txt) or any(k in txt for k in ("打斗", "对打", "交手", "出拳", "激战", "劈向"))
            chain = combat if is_fight else _dialogue_loras(_lcfg, combat)[0]
        t_loras = _tela_loras_from_chain(chain, cfg)
        cfg_act = dict(cfg)
        cfg_act["loras"] = t_loras

        # ---- 渲染进度计划：给画布节点「现在第几步 / 接下来干嘛」的跑马灯用 ----
        # 与剧集结构页整片跑马灯共用 _tela_ui_stages/_tela_ui_params 同一套文案。
        _ratio_lbl = str(getattr(req, "ratio", "") or "16:9").strip() or "16:9"
        _plan = _tela_ui_stages(cfg, _tw, _th, ratio=_ratio, ratio_label=_ratio_lbl)
        _ix = {p["k"]: i for i, p in enumerate(_plan)}
        _cv_task_set(tid, plan=_plan, stageIdx=0, stageT0=time.time(), pct=0, msg="", detail="",
                     route="tela 单采",
                     params=_tela_ui_params(cfg, _tw, _th, _ratio_lbl,
                                            lora_note=_tela_lora_short(t_loras)))

        def _log(m):
            # tela 原始日志（[tela:perf] / model …）是排错用的英文技术行，只进 detail，
            # 不进 msg —— 否则节点上「现在在干嘛」会被这些行刷掉。
            s = str(m).strip()
            if s:
                _cv_task_set(tid, detail=s.replace("\n", " ")[:220])

        def _note(m):
            # 给用户看的短状态/警告（停在当前步骤上，直到下一步或完成）
            s = str(m).strip()
            if s:
                _cv_task_set(tid, msg=s.replace("\n", " ")[:220])

        def _prog(p):
            _cv_task_set(tid, pct=max(0, min(100, int(p))))

        # 续接（视频节点 → 视频节点）：上一段成片的末帧/末 K 帧。
        #   latent 片段续接 → 末 K 帧追加在参考图后，--pins 逐帧钉到第 0..K-1 帧（tela 隐藏入口）；
        #   首帧锚定 → 末帧走 --first-frame 钉第 0 帧。图必须放 ASCII 路径（tela 读不了中文）
        #   → 都落在 tela work 目录下。开关跟随全局 config/continuity.json。
        _CONT = continuity.load()
        _ffpng = None
        _refs_n = len(refs)
        _clip_n = 0
        _cont_warn = ""
        _slog = globals().get("_log") or (lambda m: None)
        _ff_s = str(getattr(req, "firstFrame", "") or "").strip()
        _slog("画布出片 %s/%s tela %dx%d 比例=%s 参考图=%d firstFrame=%s 续接开关=latent:%s/%d帧 first:%s"
              % (safe, node, _tw, _th, getattr(req, "ratio", ""), _refs_n,
                 (_ff_s[:110] if _ff_s else "（空）"), _CONT.get("latent"),
                 int(_CONT.get("latent_frames") or 5), _CONT.get("first_frame")))
        if _ff_s:
            if _CONT.get("latent"):
                _cfs, _cwhy = _cv_clip_frames(req, work, "ff_" + node, int(_CONT.get("latent_frames") or 5))
                if len(_cfs) >= 2:
                    refs = refs + _cfs
                    cfg_act["pins"] = ",".join(["none"] * _refs_n + [str(j) for j in range(len(_cfs))])
                    _clip_n = len(_cfs)
                    _slog("画布续接 %s/%s：latent 末 %d 帧 → 第 0–%d 帧 pins=%s"
                          % (safe, node, _clip_n, _clip_n - 1, cfg_act["pins"]))
                    _note("🧬 latent 续接：上一段末 %d 帧 → 第 0–%d 帧（--pins 逐帧钉住）" % (_clip_n, _clip_n - 1))
                elif _cwhy:
                    _cont_warn = "latent 续接跳过：%s" % _cwhy
                    _slog("画布续接 %s/%s：⚠️ %s" % (safe, node, _cont_warn))
                    _note("⚠️ " + _cont_warn)
            if not _clip_n:
                if _CONT.get("first_frame"):
                    _ffpng, _ffwhy = _cv_first_frame_png(req, work, "ff_" + node)
                    if _ffpng:
                        cfg_act["first_frame"] = _ffpng
                        _slog("画布续接 %s/%s：首帧锚定 %s" % (safe, node, os.path.basename(_ffpng)))
                    elif _ffwhy:
                        _cont_warn = "首帧续接跳过：%s" % _ffwhy
                        _slog("画布续接 %s/%s：⚠️ %s" % (safe, node, _cont_warn))
                        _note("⚠️ " + _cont_warn)
                elif not _CONT.get("latent"):
                    _cont_warn = "首帧续接已关闭（设置里开启）"
                    _slog("画布续接 %s/%s：续接开关全关 → 不续接" % (safe, node))
                    _note("首帧续接已关闭（设置里开启首帧锚定）→ 本段不锚")
        else:
            _slog("画布续接 %s/%s：没有传入 firstFrame（上游视频节点未连线或未出片）" % (safe, node))

        raw = os.path.join(work, "cv_%s_%s.mp4" % (node, ts))
        _cv_task_set(tid, stageIdx=_ix["sample1"], stageT0=time.time(), pct=0)
        res = tela_bridge.run_one(pf, refs, raw, cfg_act, sec, seed=seed, size=(_tw, _th),
                                  on_log=_log, on_progress=_prog,
                                  stop_flag=lambda: tid in CV_CANCEL)
        if not res.get("ok"):
            raise RuntimeError("tela 失败（rc=%s）：%s" % (res.get("rc"), (res.get("err") or "")[:240]))
        # 二采细化（与整片 tela worker 同一套开关）：一采成片回灌 canvas 再采一遍，
        # 音轨沿用一采片。画布以前直接跳过 refine_*，设置里开了二采画布却没生效。
        out_final = raw
        try:
            _cvc = tela_bridge._load_cfg()
            if bool(_cvc.get("refine")) and not (tid in CV_CANCEL):
                _ref_out = os.path.join(work, "cv_%s_%s_refine.mp4" % (node, ts))
                cfg_ref = dict(cfg_act)
                _canvas_v = raw
                _r_dn = float(_cvc.get("refine_denoise") or 0.2)
                _r_mp = float(_cvc.get("refine_mp") or 0)
                _r_steps = int(_cvc.get("refine_steps") or 0)
                _r_note = "沿用一采 %dx%d / %d 步" % (_tw, _th, int(_cvc.get("steps") or 6))
                _r_size = (_tw, _th)
                if _r_mp > 0 and _r_mp != float(_cvc.get("mp") or 0):
                    _tw2, _th2 = tela_bridge._mp_size(_r_mp, ratio=_ratio)
                    _r_size = (_tw2, _th2)
                    _canvas2 = os.path.join(work, "cv_%s_%s_canvas.mp4" % (node, ts))
                    try:
                        _rs = subprocess.run(
                            [_ffmpeg_bin(), "-y", "-v", "error", "-i", raw, "-an",
                             "-vf", "scale=%d:%d:flags=lanczos" % (_tw2, _th2),
                             "-c:v", "libx264", "-preset", "veryfast", "-crf", "10",
                             "-pix_fmt", "yuv420p", _canvas2],
                            capture_output=True, text=True, timeout=900)
                        if _rs.returncode == 0 and os.path.isfile(_canvas2) and os.path.getsize(_canvas2) > 0:
                            _canvas_v = _canvas2
                            cfg_ref["mp"] = _r_mp
                            _r_note = "%dx%d（一采原片放大当 canvas）" % (_tw2, _th2)
                        else:
                            _note("⚠️ 二采放大 canvas 失败（%s）→ 退回一采原尺寸二采"
                                  % ((_rs.stderr or "").strip()[:160] or ("rc=%s" % _rs.returncode)))
                    except Exception as _e:
                        _note("⚠️ 二采放大 canvas 异常（%s）→ 退回一采原尺寸二采" % _e)
                if _r_steps > 0 and _r_steps != int(_cvc.get("steps") or 6):
                    cfg_ref["steps"] = _r_steps
                    cfg_ref["knots"] = tela_bridge.knots_for_steps(_r_steps, _cvc.get("knots"))
                    _r_note += " · %d 步 knots=%s" % (_r_steps, cfg_ref["knots"])
                cfg_ref["canvas"] = _canvas_v
                cfg_ref["denoise"] = _r_dn
                cfg_ref["audio"] = raw
                cfg_ref.pop("first_frame", None)
                cfg_ref.pop("pins", None)
                _refs_ref = refs[:_refs_n]
                _slog("画布二采 %s/%s：denoise %.2f，%s" % (safe, node, _r_dn, _r_note))
                _cv_task_set(tid, stageIdx=_ix["refine"], stageT0=time.time(), pct=0, msg="")
                _note("🔁 二采细化（denoise %.2f，%s，沿用一采音轨）" % (_r_dn, _r_note))
                res2 = tela_bridge.run_one(pf, _refs_ref, _ref_out, cfg_ref, sec, seed=seed,
                                           size=_r_size, on_log=_log, on_progress=_prog,
                                           stop_flag=lambda: tid in CV_CANCEL)
                if res2.get("ok"):
                    out_final = _ref_out
                    _note("✅ 二采完成")
                else:
                    _note("⚠️ 二采失败（rc=%s）：%s → 退回一采片"
                          % (res2.get("rc"), (res2.get("err") or "")[:200]))
        except Exception as _rfe:
            _note("⚠️ 二采异常，用一采片：%s" % _rfe)
        odir = os.path.join(d, "out")
        os.makedirs(odir, exist_ok=True)
        dst = os.path.join(odir, "%s_%s.mp4" % (re.sub(r"[^\w\-]+", "_", req.nodeId or "node")[:30], ts))
        _cv_task_set(tid, stageIdx=_ix["finish"], stageT0=time.time(), pct=0)
        shutil.copy2(out_final, dst)
        try:
            _trim_backfall(dst)
        except Exception:
            pass
        # 画布同样跟随全局「出片后自动超分」开关
        try:
            _cvcfg = tela_bridge._load_cfg()
            if bool(_cvcfg.get("sr")) and not (tid in CV_CANCEL):
                _srm = video_sr.norm_mode(_cvcfg.get("sr_mode"))
                _sro = os.path.join(odir, "%s_%s_sr.mp4" % (re.sub(r"[^\w\-]+", "_", req.nodeId or "node")[:30], ts))
                _cv_task_set(tid, stageIdx=_ix["sr"], stageT0=time.time(), pct=0,
                             msg="超分中（%s）…" % video_sr.mode_name(_srm))
                _rsr = video_sr.upscale_video(
                    dst, _sro, mode=_srm, cfg=_cvcfg, ffmpeg=_ffmpeg_bin(),
                    log=_log, stop_flag=lambda: tid in CV_CANCEL)
                if _rsr.get("ok"):
                    dst = _sro
                    _note("✅ 超分完成")
                else:
                    _note("⚠️ 超分失败，用原片")
                _cv_task_set(tid, stageIdx=_ix["finish"], stageT0=time.time())
        except Exception as _sre:
            _note("⚠️ 超分异常，用原片：%s" % _sre)
            _cv_task_set(tid, stageIdx=_ix["finish"], stageT0=time.time())
        _faststart(dst)
        _cv_task_set(tid, state="done", out=_cv_url(dst), msg="完成", seed=seed,
                     seconds=round(float(res.get("elapsed") or 0), 1),
                     stageIdx=len(_plan) - 1, stageT0=time.time(), pct=100)
    except Exception as e:
        _cv_task_set(tid, state="error", msg=("%s: %s" % (type(e).__name__, e))[:300])


def _cv_worker(tid, req):
    """画布出片：编译一份独立的「虚拟剧集」→ 用显式上下文跑管线 → 落盘。

    隔离原则（画布 / 网页工作台是独立体系，不得影响其他功能）：
      · 不保存、不设置、不恢复全局 STATE —— 其他接口永远看到真实剧集
      · 断点文件用内存 patch 指到画布目录，不动 modules/render_progress.json
      · 资产目录 / 剧集 key 全部经显式参数传给共享函数，不靠"临时切状态"传递
    """
    _cv_task_set(tid, state="running", msg="准备中…")
    key = _cv_safe(req.cid)
    try:
        d = _cv_dir(req.cid)
        adir = os.path.join(d, "assets")
        os.makedirs(adir, exist_ok=True)
        assets = {}
        act = _cv_build_act(req, adir, assets)
        data = {
            "meta": {"title": "画布_%s" % key, "style": "", "acts": 1},
            "assets": assets, "assets_meta": {}, "acts": [act],
        }
        jp = os.path.join(d, "画布_分镜.json")
        with open(jp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)

        # ---- 后端分派：tela 单采 / ComfyUI H3 双采 / 线上 API ----
        _mode = str(getattr(req, "model", "") or "").strip().lower()
        _gbe = _render_backend()
        _cloud = ("custom", "rhtv", "runninghub", "autodl")
        if _mode in ("", "follow", "跟随通道"):
            _be = "tela" if _gbe == "tela" else ("online" if _gbe in _cloud else "local")
        elif _mode == "tela":
            _be = "tela"
        elif _mode in ("local", "comfyui"):
            _be = "local"
        elif _mode == "online" or _mode in _cloud:
            _be = "online"
        else:
            _be = "local"
        if _be == "tela":
            _cv_task_set(tid, backend="tela")
            _cv_run_tela(tid, req, d, adir, assets, data)
            return
        if _be == "online" and _gbe not in _cloud:
            raise RuntimeError("线上 API 未配置：先在 ⚙ 出片设置里选 RunningHub / rhTV / 自定义 / AutoDL")
        if _be == "local":
            port = "8188"
            msgs = ["🎬 本机 ComfyUI H3 双采（8188）"]
            _cv_task_set(tid, backend="local")
        else:
            msgs = []
            port, _be = _cv_resolve_port(lambda m: msgs.append(m))
            _cv_task_set(tid, backend="online")
        _cv_task_set(tid, msg="；".join(msgs[-1:]) or "已连接渲染通道")
        # 非 tela 通道的进度计划（结构与 _cv_run_tela 相同，给节点跑马灯用）
        _ratio_lbl = str(getattr(req, "ratio", "") or "16:9").strip() or "16:9"
        if _be == "local":
            _rd0 = _render_defaults()
            _pl2 = _comfy_ui_stages(
                int(_rd0.get("steps1") or 8), float(_rd0.get("res1_mp") or 0.4),
                int(_rd0.get("steps2") or 6), float(_rd0.get("res2_mp") or 0.6), _ratio_lbl)
            _cv_task_set(tid, plan=_pl2, stageIdx=0, stageT0=time.time(), pct=0,
                         route="ComfyUI 双采", params=_comfy_ui_params(_rd0, _ratio_lbl))
        else:
            _be_lbl = {"custom": "云端 API·自定义", "rhtv": "云端 API·rhTV",
                       "runninghub": "云端 API·RunningHub",
                       "autodl": "云端 API·AutoDL"}.get(_be, "云端 API")
            _pl2 = [
                {"k": "prep", "t": "准备", "d": "准备素材：读参考图、打包工作流（约 30 秒）"},
                {"k": "render", "t": "云端出片",
                 "d": "云端 API 出片：%s（等云端返回，时长看服务商）" % _be_lbl},
                {"k": "finish", "t": "归档", "d": "收尾归档：裁尾、封装、保存成片（约 10 秒）"}]
            _cv_task_set(tid, plan=_pl2, stageIdx=0, stageT0=time.time(), pct=0,
                         route=_be_lbl, params="云端双采 · 比例%s" % _ratio_lbl)
        # 节点自带种子就钉死；0 = 真随机（否则会落回模板 RandomNoise 里那个固定值）
        _sd = int(req.seed or 0)
        if _sd <= 0:
            _sd = secrets.randbelow(281474976710656)
        _CUR_SEED[0] = _sd
        _seed_hook_install()
        # 首帧续接 / latent 片段续接（画布「视频节点 → 视频节点」）：上一段末帧 → 上传 →
        # AddGuide(frame_idx=0)。只给本机 ComfyUI 通道开（云端隧道不保证装了 AddGuide）。
        # 开关跟随全局 config/continuity.json；latent 片段续接优先于单帧首帧。
        _CUR_GUIDE[0] = None
        _CUR_CLIP[0] = []
        _CONT = continuity.load()
        if _be == "local":
            try:
                _nd = re.sub(r"[^\w\-]+", "_", req.nodeId or "node")[:40]
                _clip_ok = False
                if _CONT.get("latent") and getattr(req, "firstFrame", ""):
                    _cfs, _cwhy = _cv_clip_frames(req, os.path.join(d, "_first"), _nd,
                                                  int(_CONT.get("latent_frames") or 5))
                    _names = []
                    for _cf in _cfs:
                        _cn = _upload_first(_cf, port)
                        if _cn:
                            _names.append(_cn)
                    if len(_names) >= 2:
                        _CUR_CLIP[0] = _names
                        _clip_ok = True
                        _cv_task_set(tid, msg="🧬 latent 续接：上一段%s → 第 0–%d 帧片段（%d 张）"
                                     % (_cwhy, len(_names) - 1, len(_names)))
                    elif _cwhy:
                        _cv_task_set(tid, msg="⚠️ latent 续接跳过（%s）→ 退回单帧首帧" % _cwhy)
                if not _clip_ok and _CONT.get("first_frame"):
                    _ffpng, _ffwhy = _cv_first_frame_png(
                        req, os.path.join(d, "_first"), _nd)
                    if _ffpng:
                        _gn = _upload_first(_ffpng, port)
                        if _gn:
                            _CUR_GUIDE[0] = _gn
                            _cv_task_set(tid, msg="📌 首帧续接：%s（上一段末帧 → 第 0 帧）"
                                         % os.path.basename(_ffpng))
                        else:
                            _cv_task_set(tid, msg="⚠️ 首帧图上传失败 → 本段不做首帧续接")
                    elif _ffwhy:
                        _cv_task_set(tid, msg="⚠️ 首帧续接跳过：%s" % _ffwhy)
                elif not _clip_ok and getattr(req, "firstFrame", ""):
                    _cv_task_set(tid, msg="首帧锚定已关闭（设置里开启）→ 本段不续接")
            except Exception as _ffe:
                _cv_task_set(tid, msg="⚠️ 首帧续接异常，按无续接出片：%s" % _ffe)
        act_video = None
        seen = []
        cancelled = False
        _cv_task_set(tid, stageIdx=1, stageT0=time.time())
        try:
            with _CvProgressIsolate(os.path.join(d, "render_progress.json")) as iso:
                # 画布节点比例 → ComfyUI 一采/二采 aspect（默认原来写死 16:9）
                _aspx = _cv_aspect(getattr(req, "ratio", "") or "16:9")
                aargs = build_render_args([act], comfy_port=port,
                                          params={"res1_aspect": _aspx, "res2_aspect": _aspx},
                                          tail_img=None, data=data,
                                          asset_dirs=[adir], ep_key=key)
                if _be == "local":
                    _cv_task_set(tid, params=_comfy_ui_params(aargs.get("params"), _ratio_lbl))
                # 管线放旁路线程，主线程只消费它吐出来的进度：
                # 这样「取消」能在 1 秒内生效，而不用像以前那样只能停整个服务。
                import queue as _qmod
                _q = _qmod.Queue()

                def _feed_pipeline():
                    try:
                        for _y in UIL.batch_render_pipeline(*aargs["positional"]):
                            _q.put(("y", _y))
                    except BaseException as _e:
                        _q.put(("e", "%s: %s" % (type(_e).__name__, _e)))
                    finally:
                        _q.put(("end", None))

                threading.Thread(target=_feed_pipeline, daemon=True).start()
                while True:
                    # 取消位：只作用于这一个画布任务，与整片渲染的 RENDER["stop"] 无关
                    if tid in CV_CANCEL:
                        cancelled = True
                        # 旁路线程还会跑一会儿才退，把它的断点落到丢弃区，别污染真实剧集
                        try:
                            iso.path = os.path.join(d, ".cancelled_progress.json")
                        except Exception:
                            pass
                        break
                    try:
                        kind, payload = _q.get(timeout=1)
                    except _qmod.Empty:
                        continue
                    if kind == "end":
                        break
                    if kind == "e":
                        seen.append(payload)
                        break
                    y = payload
                    seq = y if isinstance(y, tuple) else (y,)
                    for x in seq:
                        if isinstance(x, str) and x.strip():
                            s = x.strip()
                            if ("temp_render_act_" in s or s.endswith(".mp4")) and os.path.isfile(s):
                                act_video = s
                            else:
                                # 长日志也要推给前端，否则状态栏会一直停在第一条
                                _cv_task_set(tid, msg=s.replace("\n", " ")[:220])
                                seen.append(s.replace("\n", " "))
                                _sk = _stage_from_msg(s)
                                if _sk:
                                    _six = ({"prep": 0, "sample1": 1, "sample2": 2, "finish": 3}
                                            if _be == "local" else
                                            {"prep": 0, "sample1": 1, "sample2": 1, "finish": 2}).get(_sk)
                                    if _six is not None and _six != (CV_TASKS.get(tid) or {}).get("stageIdx"):
                                        _cv_task_set(tid, stageIdx=_six, stageT0=time.time())
            if cancelled:
                raise RuntimeError("已取消（用户手动停止）")
            if not act_video or not os.path.isfile(act_video):
                # 管线失败时往往只 yield 一条错误日志，别用笼统一句话把它盖掉
                tail = [m for m in seen if m.strip()][-3:]
                raise RuntimeError("渲染管线没有产出成片" +
                                   ("：" + "；".join(tail) if tail else "（管线没有返回任何输出）"))
            odir = os.path.join(d, "out")
            os.makedirs(odir, exist_ok=True)
            dst = os.path.join(odir, "%s_%s.mp4" % (re.sub(r"[^\w\-]+", "_", req.nodeId or "node")[:30],
                                                    time.strftime("%Y%m%d_%H%M%S")))
            _fin_ix = max(0, len(_pl2) - 1)
            _cv_task_set(tid, stageIdx=_fin_ix, stageT0=time.time(), pct=100)
            shutil.copy2(act_video, dst)
            # 画布出片同样剪掉片尾回落段（没挂 AddGuide 时判据自然返回 no_backfall，不动文件）
            try:
                _trim_backfall(dst)
            except Exception:
                pass
            _faststart(dst)          # moov 挪到文件头，避免浏览器卡在 0.05 秒
            _cv_task_set(tid, state="done", out=_cv_url(dst), msg="完成", seed=_sd,
                         stageIdx=_fin_ix, stageT0=time.time())
        finally:
            _seed_hook_remove()
            _CUR_SEED[0] = 0
            _CUR_GUIDE[0] = None
            _CUR_CLIP[0] = []
    except Exception as e:
        _cv_task_set(tid, state="error", msg=("%s: %s" % (type(e).__name__, e))[:300])

@app.post("/api/canvas/run")
def api_canvas_run(req: CvRunReq):
    """节点出片：一个节点 = 一次任务。跨画布统一排队，先来先跑。"""
    if not HAS_UI:
        return {"ok": False, "msg": "渲染模块 ui.layout 不可用"}
    if RENDER["running"] or RENDER.get("worker_alive"):
        return {"ok": False, "msg": "整片渲染正在跑，等它结束再提交画布任务（避免两路抢显存）"}
    if not (req.prompt or "").strip():
        return {"ok": False, "msg": "请先写提示词"}
    # 同一节点已经在排队/在跑：不要重复入队
    with CV_LOCK:
        dup = [tid for tid, t in CV_TASKS.items()
               if t.get("cid") == _cv_safe(req.cid) and t.get("nodeId") == req.nodeId
               and t.get("state") in ("queued", "running")]
    if dup:
        return {"ok": False, "msg": "这个节点已经在队列里了（%s）" % dup[0], "taskId": dup[0]}
    tid = _cv_task_new("video", req.cid, req.nodeId)
    _cv_enqueue(tid, req)
    pos = _cv_queue_pos(tid)
    return {"ok": True, "taskId": tid, "queued": True, "queuePos": pos}


@app.get("/api/canvas/queue")
def api_canvas_queue():
    """排队表：当前在跑 + 等待中的任务（跨画布）"""
    return {"ok": True, **_cv_queue_snapshot()}


@app.post("/api/canvas/cancel/{tid}")
def api_canvas_cancel(tid: str):
    """取消一个画布任务（排队中的直接出队，在跑的停采样后由管线自行退出）。

    只动画布自己的任务表，与整片渲染的停止逻辑完全隔离。
    """
    t = CV_TASKS.get(tid)
    if not t:
        return {"ok": False, "msg": "没有这个任务（可能已被回收）"}
    if t.get("state") not in ("queued", "running"):
        return {"ok": False, "msg": "任务已经结束：%s" % t.get("state")}
    was_running = t.get("state") == "running"
    CV_CANCEL.add(tid)
    if not was_running:
        with CV_LOCK:
            for i, it in enumerate(CV_Q):
                if it.get("tid") == tid:
                    CV_Q.pop(i)
                    break
        _cv_task_set(tid, state="error", msg="已取消（还在排队，未开始渲染）")
        return {"ok": True, "msg": "已取消排队"}
    # 在跑：让后端停采样，管线下一轮 yield 时看到取消位就退出
    if not was_running or (t.get("backend") != "tela"):
        # tela 任务没有 ComfyUI /interrupt，靠 CV_CANCEL 位在 run_one 轮询里停进程
        try:
            import requests
            port, _be = _cv_resolve_port(lambda m: None)
            requests.post("http://127.0.0.1:%s/interrupt" % port, timeout=5)
        except Exception:
            pass
    _cv_task_set(tid, msg="正在取消…")
    return {"ok": True, "msg": "已发出取消，等当前采样退出"}


@app.get("/api/canvas/task/{tid}")
def api_canvas_task(tid: str):
    with CV_LOCK:
        t = dict(CV_TASKS.get(tid) or {})
    if not t:
        return {"state": "error", "msg": "任务不存在或已被回收"}
    if t.get("state") == "queued":
        t["queuePos"] = _cv_queue_pos(tid)
    return t


def _cv_promote_one(cid, item, data, root, overwrite=False, save=True):
    """单张入库的核心（单张 / 批量共用）。返回 (ok, info)。

    save=False：只改内存里的 data，不往回写分镜 JSON —— 批量入库用，
    由调用方在最后统一备份+落盘一次。
    """
    out = str(item.get("out") or "")
    src = _cv_out_local(cid, out)
    if not src:
        return False, {"msg": "找不到画布产物（可能已被清理）：%s" % out[:80]}
    ext = os.path.splitext(src)[1].lower() or ".png"
    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
        return False, {"msg": "资产库只收图片；视频留在画布目录里（%s）" % ext, "video": True}
    key = str(item.get("key") or "").strip() or _next_asset_key(data)
    if not re.match(r"^[\w\u4e00-\u9fa5\-]{1,20}$", key):
        return False, {"msg": "资产 key 只能用中英文数字和短横线：%s" % key, "key": key}
    exists = key in (_amap(data) or {}) or key in (data.get("assets") or {})
    if exists and not overwrite:
        return False, {"msg": "资产 %s 已存在；换个 key 或勾选覆盖" % key,
                       "key": key, "exists": True}
    adir = os.path.join(root, "assets")
    os.makedirs(adir, exist_ok=True)
    fname = key + ext
    dst = os.path.join(adir, fname)
    try:
        if os.path.abspath(src) != os.path.abspath(dst):
            shutil.copy2(src, dst)
        _register_asset(data, key, fname,
                        item.get("name") or ("画布_" + str(item.get("nodeId") or "")[:8]),
                        item.get("typ") or "other",
                        "来自画布节点 %s" % (item.get("nodeId") or ""), save=save)
        _make_thumb(dst, key)
    except Exception as e:
        return False, {"msg": "写入资产库失败：%s" % e, "key": key}
    _log("画布：%s → 资产 %s（%s）" % (os.path.basename(src), key, fname))
    return True, {"key": key, "file": fname, "src": "/assets/" + fname,
                  "nodeId": item.get("nodeId") or ""}


@app.post("/api/canvas/promote")
def api_canvas_promote(req: CvPromoteReq):
    """画布产物 → 当前剧集 assets + 分镜 JSON 登记。

    这是画布唯一会写剧集目录的动作，必须由用户显式点（前端带确认框）。
    资产库只收图片：视频留在 canvas_out，不往 assets 里塞 mp4。
    """
    if RENDER["running"] or RENDER.get("worker_alive"):
        return {"ok": False, "msg": "正在渲染，等它结束再写入资产库"}
    _ensure_loaded()
    # 用户看到的剧集才是要入库的目标：画布出片期间 STATE 是临时剧集，
    # 照它写会把图存进 canvas_out 然后随临时目录一起消失。
    data = STATE.get("data") or {}
    root = STATE.get("root") or ""
    path = STATE.get("path") or ""
    if not data or not root:
        return {"ok": False, "msg": "没有已加载的剧集，先导入分镜 JSON"}
    ok, info = _cv_promote_one(req.cid, {"out": req.out, "key": req.key, "name": req.name,
                                         "typ": req.typ, "nodeId": req.nodeId},
                               data, root, overwrite=req.overwrite, path=path)
    if not ok:
        return {"ok": False, **info}
    return {"ok": True, "msg": "已存入资产库：%s" % info["key"], **info}


@app.post("/api/canvas/promote_batch")
def api_canvas_promote_batch(req: CvPromoteBatchReq):
    """批量把画布出图存进资产库（一次备份、一次落盘）。

    逐张独立成败：某张重名或找不到文件不影响其余。视频一律跳过。
    """
    if RENDER["running"] or RENDER.get("worker_alive"):
        return {"ok": False, "msg": "正在渲染，等它结束再写入资产库"}
    items = [x for x in (req.items or []) if isinstance(x, dict)]
    if not items:
        return {"ok": False, "msg": "没有可入库的项"}
    if len(items) > 60:
        return {"ok": False, "msg": "一次最多 60 张（收到 %d）" % len(items)}
    _ensure_loaded()
    data = STATE.get("data") or {}
    root = STATE.get("root") or ""
    if not data or not root:
        return {"ok": False, "msg": "没有已加载的剧集，先导入分镜 JSON"}
    path = STATE.get("path") or ""

    done, failed, skipped = [], [], []
    for it in items:
        _it = dict(it)
        _it.setdefault("typ", req.typ)
        ok, info = _cv_promote_one(req.cid, _it, data, root,
                                   overwrite=req.overwrite, save=False)
        if ok:
            done.append(info)
        elif info.get("video"):
            skipped.append({"nodeId": _it.get("nodeId") or "", "msg": info.get("msg")})
        else:
            failed.append({"nodeId": _it.get("nodeId") or "",
                           "key": info.get("key") or "", "msg": info.get("msg")})
    # 全部改完只落盘一次：备份一个历史版本，而不是每张图备一次
    if done and path.lower().endswith(".json"):
        try:
            _backup_json(path)
            _write_json(path, data)
        except Exception as e:
            return {"ok": False, "msg": "写分镜 JSON 失败：%s" % e,
                    "done": done, "failed": failed, "skipped": skipped}
    msg = "已入库 %d 张" % len(done)
    if failed:
        msg += "，%d 张失败" % len(failed)
    if skipped:
        msg += "，跳过 %d 个视频" % len(skipped)
    return {"ok": True, "msg": msg, "done": done, "failed": failed, "skipped": skipped}


@app.post("/api/canvas/preflight")
def api_canvas_preflight(req: CvPreReq):
    """提交前参数预检（对应视频里的"自动核对参数"）

    只拦会真出事的：参考图超 9、文件不存在、时长越界、通道没配好、
    <Picture N> 越界、以及「没有台词却没声明无人说话」——最后这条是实测事故：
    H3 会按语义自己编台词，成片念出完全无关的内容。
    """
    items = []
    nodes = {str(n.get("id")): n for n in (req.nodes or []) if isinstance(n, dict)}
    edges = [e for e in (req.edges or []) if isinstance(e, dict)]

    def add(level, nid, msg):
        items.append({"level": level, "nodeId": nid, "msg": msg})

    if RENDER["running"] or RENDER.get("worker_alive"):
        add("warn", "", "整片渲染正在跑，画布任务会被拒绝")
    try:
        be = _render_backend()
        if be == "rhtv":
            cfg = _rhtv_cfg()
            if not (cfg.get("jwt") or "").strip():
                add("error", "", "rhTV 通道缺登录 JWT")
            if not str(cfg.get("canvas_id") or "").strip().isdigit():
                add("error", "", "rhTV 通道缺画布 ID")
        elif be == "runninghub" and not (_rh_cfg().get("api_key") or "").strip():
            add("error", "", "RunningHub 通道缺 API Key")
        elif be == "autodl":
            if not (_autodl_cfg().get("host") or "").strip():
                add("error", "", "AutoDL 通道缺实例地址")
            else:
                t = autodl_bridge.current()
                if not (t and t.alive()):
                    add("warn", "", "AutoDL 隧道未连接，首次出图会自动建立")
    except Exception as e:
        add("warn", "", "渲染通道自检失败：%s" % e)

    for nid, n in nodes.items():
        if n.get("type") not in ("video", "image"):
            continue
        title = n.get("title") or nid
        prompt = (n.get("prompt") or "").strip()
        ins = sorted([e for e in edges if str(e.get("to")) == nid], key=lambda e: e.get("port") or 0)
        outs = [e for e in edges if str(e.get("from")) == nid]
        # 被下游当参考图用的图片节点不需要提示词（它只是素材位）
        is_ref_only = (n.get("type") == "image" and outs)
        if not prompt and not is_ref_only:
            add("error", nid, "%s：提示词是空的" % title)
        if len(ins) > 9:
            add("error", nid, "%s：参考图 %d 张，H3 上限 9 张" % (title, len(ins)))
        for e in ins:
            src = nodes.get(str(e.get("from")))
            if not src:
                add("warn", nid, "%s：有一根连线的上游节点已不存在" % title)
                continue
            key = src.get("assetKey") or src.get("title") or ""
            if not _cv_ref_path(req.cid, key):
                add("warn", nid, "%s：参考图「%s」找不到文件" % (title, key))
        if n.get("type") == "video":
            dur = int(n.get("dur") or 5)
            if dur < 1 or dur > 15:
                add("error", nid, "%s：时长 %ss 越界（1–15）" % (title, dur))
            if not any(t in prompt for t in ("subject_definitions", "subject_definitions：", "Subject")):
                add("warn", nid, "%s：不像六段式 H3 提示词，画面可控性会差" % title)
            # 没台词却没声明 → H3 会自己编台词（实测事故）
            has_d = "<d>" in prompt or "<d " in prompt
            if not has_d and not any(w in prompt for w in ("无人说话", "没有人说话", "无台词", "SILENT")):
                add("error", nid, "%s：没有台词也没写「本幕无人说话」→ H3 会自编台词" % title)
    return {"ok": True, "items": items,
            "errors": len([x for x in items if x["level"] == "error"]),
            "warns": len([x for x in items if x["level"] == "warn"])}


# ---------------- 画布：外部素材进画布 + 素材库分类 ----------------
_CV_UP_IMG = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
_CV_UP_VID = (".mp4", ".webm", ".mov")


@app.post("/api/canvas/upload")
async def api_canvas_upload(request: Request, cid: str = "", name: str = ""):
    """把画布外的图/片传进画布（拖文件、Ctrl+V 粘贴、选文件都走这里）。

    只落 canvas_out/<cid>/uploads/，不进剧集目录、不登记资产 —— 用户点「入库」才进剧集。
    """
    raw = await request.body()
    if not raw:
        return {"ok": False, "msg": "空文件"}
    if len(raw) > 200 * 1024 * 1024:
        return {"ok": False, "msg": "单文件超过 200MB"}
    base = os.path.basename(str(name or "upload.png").replace("\\", "/")) or "upload.png"
    ext = os.path.splitext(base)[1].lower()
    if ext not in _CV_UP_IMG + _CV_UP_VID:
        return {"ok": False, "msg": "不支持的格式：%s（只收图片和 mp4/webm/mov）" % (ext or "无扩展名")}
    stem = re.sub(r"[^\w\-]+", "_", os.path.splitext(base)[0])[:40] or "upload"
    ud = os.path.join(_cv_dir(cid or "default"), "uploads")
    os.makedirs(ud, exist_ok=True)
    ts = time.strftime("%H%M%S")
    fn = "%s_%s%s" % (stem, ts, ext)
    i = 1
    while os.path.exists(os.path.join(ud, fn)):
        fn = "%s_%s_%d%s" % (stem, ts, i, ext)
        i += 1
    dst = os.path.join(ud, fn)
    with open(dst, "wb") as f:
        f.write(raw)
    _log("画布上传 %s（%d 字节）· cid=%s" % (fn, len(raw), cid))
    return {"ok": True, "url": _cv_url(dst), "name": fn, "base": fn, "size": len(raw)}


@app.get("/api/canvas/assets")
def api_canvas_assets(cid: str = "", scope: str = "cur"):
    """画布素材库数据：当前剧集资产 + 画布自己目录下的产物（按画布分组）

    scope=cur → 只看这一块画布；scope=all → canvas_out 下所有画布。
    全程只读，不改 STATE、不动剧集。
    """
    _ensure_loaded()
    meta = _amap(STATE.get("data") or {})
    root = STATE.get("root") or ""
    ep = {"name": os.path.basename(os.path.abspath(root)) if root else "当前剧集",
          "items": [{"key": k, "name": (v or {}).get("name") or k,
                     "type": (v or {}).get("type") or "other"} for k, v in meta.items()]}

    ids = []
    if scope == "all":
        try:
            ids = [n for n in sorted(os.listdir(CANVAS_ROOT))
                   if os.path.isdir(os.path.join(CANVAS_ROOT, n))]
        except Exception:
            ids = []
    elif cid:
        ids = [_cv_safe(cid)]

    groups = []
    for one in ids:
        d = os.path.join(CANVAS_ROOT, one)
        items = []
        for sub, kind, cap in (("uploads", "upload", 60), ("gen", "gen", 80), ("out", "out", 40)):
            sd = os.path.join(d, sub)
            if not os.path.isdir(sd):
                continue
            rows = []
            try:
                names = os.listdir(sd)
            except Exception:
                continue
            for n in names:
                p = os.path.join(sd, n)
                if not os.path.isfile(p):
                    continue
                low = n.lower()
                ok = low.endswith(_CV_UP_VID) if sub == "out" else low.endswith(_CV_UP_IMG)
                if not ok:
                    continue
                try:
                    mt = os.path.getmtime(p)
                except Exception:
                    mt = 0
                rows.append((mt, n, p))
            for mt, n, p in sorted(rows, reverse=True)[:cap]:
                items.append({"name": n, "base": n, "kind": kind, "url": _cv_url(p),
                              "at": time.strftime("%m-%d %H:%M", time.localtime(mt))})
        groups.append({"cid": one, "items": items})
    return {"ok": True, "ep": ep, "groups": groups}


# ---- 工坊扩展（剪映导出 / 资产抽卡 / 工作流槽位注册表）2026-12-19 ----
try:
    from core import studio_ext as _studio_ext
    _STUDIO_CTX = {
        "state": STATE, "ensure_loaded": _ensure_loaded,
        "load_storyboard": load_storyboard,
        "write_json": _write_json, "backup_json": _backup_json,
        "make_thumb": _make_thumb, "asset_map": _asset_map,
        "out_roots": _out_roots, "out_dir": _out_dir, "render": RENDER,
    }
    app.include_router(_studio_ext.make_router(_STUDIO_CTX))
    print("[info] studio_ext 工坊路由已挂载：/api/studio /api/jianying /api/workflow /api/asset/candidates")
except Exception as _studio_e:
    print("[warn] studio_ext 挂载失败：", _studio_e)


if __name__ == "__main__":
    port = int(os.environ.get("MMR_PORT", "7879"))
    # 默认只监听回环（和以前一样，不给自己开洞）。
    # 想在手机上用，设 MMR_HOST=0.0.0.0 —— 启动_手机.bat 已经帮你设好了。
    host = (os.environ.get("MMR_HOST", "127.0.0.1") or "127.0.0.1").strip()

    def _lan_ip():
        """本机内网 IP，只为了在启动横幅里告诉你在手机上该输哪个地址。
        用 UDP connect 让系统按路由表选出口网卡，不实际发包；拿不到就退回主机名解析。"""
        import socket as _sk
        for probe in (("223.5.5.5", 80), ("1.1.1.1", 80)):
            try:
                s = _sk.socket(_sk.AF_INET, _sk.SOCK_DGRAM)
                try:
                    s.connect(probe)
                    ip = s.getsockname()[0]
                finally:
                    s.close()
                if ip and not ip.startswith("127."):
                    return ip
            except Exception:
                continue
        try:
            ip = _sk.gethostbyname(_sk.gethostname())
            return "" if ip.startswith("127.") else ip
        except Exception:
            return ""
    # 预热一次，启动横幅就能看出到底读到了哪一集（读不到时先提示，别等前端白屏）
    try:
        _d, _n, _p = load_storyboard(STATE["root"])
        if _d:
            STATE["data"], STATE["name"], STATE["path"] = _d, _n, _p
    except Exception as _e:
        print("[warn] 分镜预读失败：", _e)
    print("=" * 64)
    print("  欧布布漫剧工作台 v4 · 导演暗房")
    print("  地址      : http://127.0.0.1:%d" % port)
    _lan = _lan_ip() if host in ("0.0.0.0", "::", "") else ""
    if _lan:
        print("  手机端    : http://%s:%d/m   ← 同一 WiFi 下用手机浏览器打开" % (_lan, port))
        print("  （桌面版  : http://%s:%d）" % (_lan, port))
    elif host in ("0.0.0.0", "::", ""):
        print("  手机端    : 已监听全部网卡，但没探到内网 IP（用 ipconfig 查 IPv4 地址）")
    print("  分镜源    : %s" % (STATE.get("root") or "(空)"))
    print("  分镜文件  : %s" % (STATE.get("name") or "(没读到分镜 JSON)"))
    print("  安装目录  : %s" % (APP_HOME or "未找到（改用系统 Python 依赖）"))
    print("  运行日志  : %s" % (_log_path() or OWN_LOG))
    print("  渲染引擎  : %s" % ("ui.layout 已加载" if HAS_UI else "ui.layout 缺失，无法渲染"))
    print("  ComfyUI   : http://127.0.0.1:8188")
    print("=" * 64)
    _log("服务启动 · 端口 %d · 分镜源 %s · 文件 %s"
         % (port, STATE.get("root"), STATE.get("name")))
    uvicorn.run(app, host=host, port=port, log_level="warning")

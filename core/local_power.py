# -*- coding: utf-8 -*-
"""本机模型电源管理：Strata（本地 LLM）与 ComfyUI 的「按需自动启动 / 空闲自动关闭」。

思路：
  - 调用方 acquire → 没在跑就自动启动并等就绪；用完 release → 引用计数归零后空闲 idle_sec 秒自动关闭。
  - 渲染（tela/local）前由 server 调 stop_for_render()：把 Strata 停掉、把我们自启的 headless ComfyUI 停掉。
  - ComfyUI 只自动启停「本进程拉起的 headless 实例」；你自己开的 ComfyUI 桌面版不动它。
  - 配置 config/local_power.json（可缺省；/api/power/settings 可改）。

Strata 启停用官方 CLI（control_dir 指向其 control 目录）：
  <control_dir>/bin/strata.cmd runtime stop  --profile app-1 --json
  <control_dir>/bin/strata.cmd runtime start --profile app-1 --json
"""
import json
import os
import re
import subprocess
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG_PATH = os.path.join(HERE, "config", "local_power.json")
_NO_WIN = 0x08000000 if os.name == "nt" else 0

DEFAULTS = {
    "strata": {
        "enabled": False,
        "auto_start": False,
        "auto_stop": True,
        "idle_sec": 45,
        "start_timeout": 150,
        "profile": "app-1",
        "control_dir": "",
    },
    "comfy": {
        "enabled": False,
        "auto_start": False,
        "auto_stop": True,
        "idle_sec": 300,
        "start_timeout": 150,
        "base_url": "http://127.0.0.1:8188",
        "comfy_dir": "",
        "log": os.path.join(HERE, "logs", "comfy_autopower.log"),
    },
}

_COMFY_PIDFILE = os.path.join(HERE, "config", "_comfy_headless.pid")

_LOCK = threading.RLock()
_ST = {
    "strata_inflight": 0, "strata_timer": None, "strata_last": 0.0, "strata_starting": False,
    "comfy_inflight": 0, "comfy_timer": None, "comfy_last": 0.0,
    "comfy_proc": None, "comfy_pid": 0, "comfy_started_by_us": False,
    "log": [],
}


# ---------------------------------------------------------------------------
# 配置 / 日志
# ---------------------------------------------------------------------------
def _merge(base, patch):
    out = dict(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_cfg():
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        if os.path.isfile(CFG_PATH):
            d = json.load(open(CFG_PATH, encoding="utf-8"))
            if isinstance(d, dict):
                cfg = _merge(cfg, d)
    except Exception:
        pass
    return cfg


def save_cfg(patch):
    cfg = _merge(load_cfg(), patch if isinstance(patch, dict) else {})
    try:
        os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
    except Exception as e:
        _log("保存配置失败：%s" % e)
    return cfg


def _log(msg):
    line = "%s %s" % (time.strftime("%H:%M:%S"), msg)
    _ST["log"].append(line)
    _ST["log"] = _ST["log"][-80:]


def log_tail(n=12):
    return list(_ST["log"][-n:])


def _cancel(timer_key):
    t = _ST.get(timer_key)
    if t:
        try:
            t.cancel()
        except Exception:
            pass
        _ST[timer_key] = None


# ---------------------------------------------------------------------------
# Strata
# ---------------------------------------------------------------------------
def _strata_probe():
    from core import local_storyboard as ls
    try:
        return ls.find_strata()
    except Exception:
        return "", "", ""


def strata_proc_alive():
    """引擎是否活着：优先用接口探测（新版是 serve.server 跑在 python.exe，没有 strata.exe 进程）。

    老版本桌面端仍可能有 strata.exe，保留 tasklist 兜底。任一命中即算活着。
    """
    # 主判据：接口探测（find_strata 认 serve.server / 老 strata.exe 两种形态）
    try:
        b, _k, _m = _strata_probe()
        if b:
            return True
    except Exception:
        pass
    # 兜底：老版本桌面端 strata.exe 进程名
    try:
        out = subprocess.check_output(
            ["tasklist", "/fi", "imagename eq strata.exe", "/fo", "csv", "/nh"],
            stderr=subprocess.DEVNULL, timeout=5).decode("gbk", "ignore")
        return '"strata.exe"' in (out or "").lower()
    except Exception:
        return False


def ensure_strata():
    """没在跑就自动启动并等接口就绪。返回 (ok, msg)。"""
    cfg = load_cfg().get("strata") or {}
    b, k, m = _strata_probe()
    if b:
        return True, "已在运行"
    if not cfg.get("enabled", True):
        return False, "自动启停总开关已关（strata.enabled=false）"
    if not cfg.get("auto_start", True):
        return False, "Strata 未运行且 auto_start=false"
    control = str(cfg.get("control_dir") or "").replace("/", "\\")
    bat = os.path.join(control, "bin", "strata.cmd")
    if not os.path.isfile(bat):
        return False, "找不到 %s" % bat
    profile = str(cfg.get("profile") or "app-1")
    timeout = int(cfg.get("start_timeout") or 150)
    with _LOCK:
        if _ST["strata_starting"]:
            # 另一个调用正在拉起来，等它就绪
            pass
        else:
            _ST["strata_starting"] = True
    t0 = time.time()
    try:
        if not _ST["strata_starting"]:
            pass
        _log("自动启动 Strata（profile=%s）…" % profile)
        try:
            r = subprocess.run(["cmd", "/c", bat, "runtime", "start", "--profile", profile, "--json"],
                               cwd=control, capture_output=True, timeout=timeout, creationflags=_NO_WIN)
            out = ((r.stdout or b"") + (r.stderr or b"")).decode("utf-8", "ignore")
            if r.returncode != 0 and '"ok": true' not in out.lower() and '"ok":true' not in out.lower():
                _log("Strata start 返回 %s：%s" % (r.returncode, out[:160]))
        except Exception as e:
            _log("Strata start 异常：%s" % e)
        while time.time() - t0 < timeout:
            b, k, m = _strata_probe()
            if b:
                _log("Strata 就绪（%.0fs）" % (time.time() - t0))
                return True, "已自动启动（%.0fs）" % (time.time() - t0)
            time.sleep(2)
        _log("Strata 启动超时（%ds）" % timeout)
        return False, "启动超时（%ds）" % timeout
    finally:
        with _LOCK:
            _ST["strata_starting"] = False


def stop_strata(reason="idle"):
    """停掉 Strata 推理实例（保留桌面端窗口）。返回 (ok, msg)。"""
    if not strata_proc_alive():
        return True, "Strata 未在运行"
    cfg = load_cfg().get("strata") or {}
    control = str(cfg.get("control_dir") or "").replace("/", "\\")
    bat = os.path.join(control, "bin", "strata.cmd")
    profile = str(cfg.get("profile") or "app-1")
    if not os.path.isfile(bat):
        return False, "找不到 %s" % bat
    _cancel("strata_timer")
    _log("关闭 Strata（%s）…" % reason)
    t0 = time.time()
    try:
        r = subprocess.run(["cmd", "/c", bat, "runtime", "stop", "--profile", profile, "--json"],
                           cwd=control, capture_output=True, timeout=90, creationflags=_NO_WIN)
    except Exception as e:
        _log("Strata stop 异常：%s" % e)
    for _ in range(40):
        if not strata_proc_alive():
            _log("Strata 已关闭（%.0fs）" % (time.time() - t0))
            return True, "已关闭（%.0fs）" % (time.time() - t0)
        time.sleep(1)
    return False, "停止超时（strata.exe 仍在）"


def strata_inflight():
    with _LOCK:
        return int(_ST["strata_inflight"])


def acquire_strata():
    """本机 LLM 调用前调用：计数 +1；需要时自动启动。返回 (ok, msg)。"""
    cfg = load_cfg().get("strata") or {}
    with _LOCK:
        _ST["strata_inflight"] += 1
        _cancel("strata_timer")
    ok, msg = ensure_strata()
    if not ok:
        with _LOCK:
            _ST["strata_inflight"] = max(0, _ST["strata_inflight"] - 1)
        if not cfg.get("enabled", True):
            return False, msg
        return False, msg
    return True, msg


def release_strata():
    """本机 LLM 调用后调用：计数 -1；到 0 安排空闲自动关闭。"""
    with _LOCK:
        _ST["strata_inflight"] = max(0, _ST["strata_inflight"] - 1)
        _ST["strata_last"] = time.time()
        if _ST["strata_inflight"] == 0:
            _schedule("strata")


def _schedule(kind):
    cfg = load_cfg().get(kind) or {}
    if not cfg.get("enabled", True) or not cfg.get("auto_stop", True):
        return
    if kind == "comfy" and not _ST.get("comfy_started_by_us"):
        return   # 不是我们自启的 ComfyUI 不关
    sec = max(1, int(cfg.get("idle_sec") or (45 if kind == "strata" else 300)))
    _cancel("%s_timer" % kind)
    t = threading.Timer(sec, _idle_stop, args=(kind,))
    t.daemon = True
    _ST["%s_timer" % kind] = t
    t.start()


def _idle_stop(kind):
    with _LOCK:
        if kind == "strata":
            if _ST["strata_inflight"] > 0:
                return
            last = _ST["strata_last"]
        else:
            if _ST["comfy_inflight"] > 0:
                return
            last = _ST["comfy_last"]
        cfg = load_cfg().get(kind) or {}
        sec = max(1, int(cfg.get("idle_sec") or (45 if kind == "strata" else 300)))
        if time.time() - last < sec - 1:
            _schedule(kind)
            return
    if kind == "strata":
        if strata_proc_alive():
            stop_strata("空闲 %ds" % sec)
    else:
        stop_comfy("空闲 %ds" % sec)


def strata_log_path():
    cfg = load_cfg().get("strata") or {}
    if cfg.get("log"):
        return str(cfg["log"])
    prof = str(cfg.get("profile") or "app-1")
    return os.path.join(os.path.expanduser("~"), "AppData", "Local", "Strata", "runtime", prof + ".server.log")


def strata_speed():
    """从 Strata runtime 日志抓最近一次 tok/s（answering 实时行 / done 汇总行）。

    返回 {ok, tok_s, tokens, elapsed, phase, age, raw, log}。不探测进程，供前端 2.5s 轮询。
    """
    log = strata_log_path()
    out = {"ok": False, "tok_s": 0.0, "tokens": 0, "elapsed": 0, "phase": "",
           "age": 0, "raw": "", "log": log}
    try:
        if not os.path.isfile(log):
            return out
        size = os.path.getsize(log)
        with open(log, "rb") as f:
            f.seek(max(0, size - 65536))
            tail = f.read().decode("utf-8", "ignore")
        pats = (
            (r"\[strata\] answering:\s*(\d+)\s+of max \d+ tokens,\s*([\d.]+)\s*tok/s,\s*(\d+)\s*s", "answering"),
            (r"\[strata\] done:\s*(\d+)\s+tokens in\s*(\d+)\s*s\s*\(([\d.]+)\s*tok/s\)", "done"),
        )
        found = []
        for pat, phase in pats:
            for m in re.finditer(pat, tail, re.I):
                try:
                    if phase == "answering":
                        tokens, spd, sec = int(m.group(1)), float(m.group(2)), int(m.group(3))
                    else:
                        tokens, sec, spd = int(m.group(1)), int(m.group(2)), float(m.group(3))
                except (ValueError, TypeError):
                    continue
                found.append((m.start(), phase, tokens, spd, sec, m.group(0)))
        if not found:
            return out
        _pos, phase, tokens, spd, sec, raw = max(found, key=lambda x: x[0])
        out.update({"ok": True, "tok_s": round(spd, 1), "tokens": tokens,
                    "elapsed": sec, "phase": phase, "raw": raw[-180:],
                    "age": max(0, int(time.time() - os.path.getmtime(log)))})
    except Exception:
        pass
    return out


def strata_status():
    cfg = load_cfg().get("strata") or {}
    b, k, m = _strata_probe()
    return {"ready": bool(b), "proc": strata_proc_alive(), "inflight": strata_inflight(),
            "starting": bool(_ST.get("strata_starting")), "model": m,
            "enabled": bool(cfg.get("enabled", True)), "auto_start": bool(cfg.get("auto_start", True)),
            "auto_stop": bool(cfg.get("auto_stop", True)), "idle_sec": int(cfg.get("idle_sec") or 45),
            "last_used": _ST["strata_last"], "speed": strata_speed()}


# ---------------------------------------------------------------------------
# ComfyUI（只管我们自启的 headless 实例）
# ---------------------------------------------------------------------------
def _pid_alive(pid):
    try:
        out = subprocess.check_output(["tasklist", "/fi", "pid eq %d" % int(pid), "/fo", "csv", "/nh"],
                                      stderr=subprocess.DEVNULL, timeout=5).decode("gbk", "ignore")
        return ('"%d"' % int(pid)) in out
    except Exception:
        return False


def _save_pidfile(pid):
    try:
        with open(_COMFY_PIDFILE, "w", encoding="utf-8") as f:
            f.write(str(int(pid)))
    except Exception:
        pass


def _clear_pidfile():
    try:
        if os.path.isfile(_COMFY_PIDFILE):
            os.remove(_COMFY_PIDFILE)
    except Exception:
        pass


def adopt_headless():
    """服务重启后：如果上次自启的 headless ComfyUI 还活着，从 pid 文件接管它（继续享受自动关）。"""
    if _ST.get("comfy_proc") is not None or _ST.get("comfy_pid"):
        return False
    try:
        if not os.path.isfile(_COMFY_PIDFILE):
            return False
        pid = int((open(_COMFY_PIDFILE, encoding="utf-8").read() or "0").strip())
    except Exception:
        return False
    if pid and _pid_alive(pid):
        _ST["comfy_pid"] = pid
        _ST["comfy_started_by_us"] = True
        _ST["comfy_last"] = time.time()
        _log("接管上次自启的 ComfyUI（pid=%d）" % pid)
        if comfy_ready():
            _schedule("comfy")
        return True
    _clear_pidfile()
    return False
def _comfy_base(base=None):
    if base:
        return str(base).rstrip("/")
    cfg = load_cfg().get("comfy") or {}
    return str(cfg.get("base_url") or "http://127.0.0.1:8188").rstrip("/")


def _comfy_is_local(base=None):
    b = _comfy_base(base).lower()
    return b in ("http://127.0.0.1:8188", "http://localhost:8188")


def comfy_ready(base=None):
    try:
        import requests
        r = requests.get(_comfy_base(base) + "/system_stats", timeout=1.5)
        return r.status_code == 200
    except Exception:
        return False


def ensure_comfy(base=None):
    """ComfyUI 不在就跑 headless 并等就绪。返回 (ok, msg)。"""
    cfg = load_cfg().get("comfy") or {}
    if not _comfy_is_local(base):
        return comfy_ready(base), "自定义地址：不自动启停"
    if comfy_ready(base):
        return True, "已在运行"
    if not cfg.get("enabled", True) or not cfg.get("auto_start", True):
        return False, "ComfyUI 未运行且自动启动已关"
    cdir = str(cfg.get("comfy_dir") or "").replace("/", "\\")
    py = os.path.join(cdir, ".venv", "Scripts", "python.exe")
    if not os.path.isfile(py):
        return False, "找不到 ComfyUI 的 .venv python：%s" % py
    logp = str(cfg.get("log") or "")
    try:
        os.makedirs(os.path.dirname(logp), exist_ok=True)
        logf = open(logp, "ab")
    except Exception:
        logf = subprocess.DEVNULL
    _log("自动启动 ComfyUI（headless 8188 --lowvram）…")
    t0 = time.time()
    try:
        p = subprocess.Popen([py, "main.py", "--listen", "127.0.0.1", "--port", "8188", "--lowvram"],
                             cwd=cdir, stdout=logf, stderr=subprocess.STDOUT, creationflags=_NO_WIN)
    except Exception as e:
        _log("ComfyUI 启动失败：%s" % e)
        return False, str(e)
    _ST["comfy_proc"] = p
    _ST["comfy_pid"] = p.pid
    _ST["comfy_started_by_us"] = True
    _save_pidfile(p.pid)
    timeout = int(cfg.get("start_timeout") or 150)
    while time.time() - t0 < timeout:
        if p.poll() is not None:
            _log("ComfyUI 进程退出（rc=%s）" % p.returncode)
            _ST["comfy_started_by_us"] = False
            return False, "ComfyUI 启动后退出（看日志 %s）" % logp
        if comfy_ready(base):
            _log("ComfyUI 就绪（%.0fs）" % (time.time() - t0))
            return True, "已自动启动（%.0fs）" % (time.time() - t0)
        time.sleep(1.5)
    _log("ComfyUI 启动超时")
    return False, "启动超时（%ds）" % timeout


def stop_comfy(reason="idle"):
    """只停「我们自启的」headless ComfyUI；桌面版不动。"""
    p = _ST.get("comfy_proc")
    pid = (p.pid if p is not None else int(_ST.get("comfy_pid") or 0))
    if not _ST.get("comfy_started_by_us") or not pid:
        return True, "无自启实例"
    _cancel("comfy_timer")
    _log("关闭自启 ComfyUI（%s）…" % reason)
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, timeout=15, creationflags=_NO_WIN)
    except Exception as e:
        _log("taskkill 失败：%s" % e)
    try:
        if p is not None:
            p.wait(timeout=8)
    except Exception:
        pass
    _ST["comfy_proc"] = None
    _ST["comfy_pid"] = 0
    _ST["comfy_started_by_us"] = False
    _clear_pidfile()
    return True, "已关闭"


def acquire_comfy(base=None):
    cfg = load_cfg().get("comfy") or {}
    with _LOCK:
        _ST["comfy_inflight"] += 1
        _cancel("comfy_timer")
    ok, msg = ensure_comfy(base)
    if not ok:
        with _LOCK:
            _ST["comfy_inflight"] = max(0, _ST["comfy_inflight"] - 1)
        _cancel("comfy_timer")
    return ok, msg


def release_comfy(base=None):
    with _LOCK:
        _ST["comfy_inflight"] = max(0, _ST["comfy_inflight"] - 1)
        _ST["comfy_last"] = time.time()
        if _ST["comfy_inflight"] == 0 and _comfy_is_local(base):
            _schedule("comfy")


def comfy_status():
    cfg = load_cfg().get("comfy") or {}
    p = _ST.get("comfy_proc")
    return {"ready": comfy_ready(), "started_by_us": bool(_ST.get("comfy_started_by_us")),
            "pid": (p.pid if p is not None else int(_ST.get("comfy_pid") or 0)), "inflight": int(_ST["comfy_inflight"]),
            "enabled": bool(cfg.get("enabled", True)), "auto_start": bool(cfg.get("auto_start", True)),
            "auto_stop": bool(cfg.get("auto_stop", True)), "idle_sec": int(cfg.get("idle_sec") or 300)}


# ---------------------------------------------------------------------------
# 渲染前：把本机模型关掉腾显存/内存
# ---------------------------------------------------------------------------
def stop_for_render():
    msgs = []
    ok_all = True
    if strata_proc_alive():
        ok, msg = stop_strata("渲染前腾资源")
        msgs.append("Strata：" + msg)
        ok_all = ok_all and ok
    if _ST.get("comfy_started_by_us"):
        ok, msg = stop_comfy("渲染前腾资源")
        msgs.append("ComfyUI：" + msg)
    return ok_all, "；".join(msgs) or "没有在跑的本机模型"


# 模块加载时：接管上次遗留的自启实例
try:
    adopt_headless()
except Exception:
    pass

# -*- coding: utf-8 -*-
"""自定义接口调用 · 调用引擎

一条"接口配置"= 怎么鉴权 + 请求体长什么样 + 图片怎么塞 + 结果从哪个字段读。
工作台只负责把 {{变量}} 填进去、把结果拿回来。

支持的变量（模板里写 {{name}}）：
    prompt / negative        正向、反向提示词
    aspect / width / height  比例与像素
    seed                     种子
    duration / fps           时长与帧率（视频接口常用）
    model                    模型名（配置里的 model 字段）
    images                   参考图数组（"{{images}}" 带引号时会展开成 JSON 数组）
    image / first_frame_image / last_frame_image   首张 / 首帧 / 末帧
    task_id                  异步轮询地址里用

三种连接形态：
    kind=image  资产库出图
    kind=edit   改图（尾帧清晰化、图生图）
    kind=video  出片 —— 由 CustomProxy 伪装成 ComfyUI，让渲染管线零改动接进来
"""
from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import requests

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # modules/
CONF = os.path.join(os.path.dirname(HERE), "config", "custom_api.json")

KINDS = ("image", "edit", "video")
ARRAY_VARS = ("images", "image_list")     # 只有这两个是真数组，首/尾帧是单值
NUM_VARS = ("seed", "width", "height", "duration", "fps", "steps", "cfg")
VAR_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")

DEFAULTS = {
    "id": "", "name": "新接口", "kind": "image", "enabled": True,
    "method": "POST", "url": "", "model": "",
    "auth": {"type": "bearer", "header": "Authorization", "key": "", "query_name": "api_key"},
    "headers": {},
    "body_tpl": '{\n  "prompt": "{{prompt}}",\n  "size": "{{width}}x{{height}}"\n}',
    "image_mode": "b64",          # url | b64 | multipart | upload_first
    "upload": {"url": "", "field": "file", "resp_path": "data.url",
               "id_prefix": "", "headers": {}},
    "mode": "sync",               # sync | async
    "async": {"id_path": "data.task_id", "poll_url": "", "poll_method": "GET",
              "status_path": "data.status", "success": ["SUCCEEDED", "succeeded", "success"],
              "interval": 3, "timeout": 600, "fail": ["FAILED", "failed", "error"]},
    "result_path": "data.data[0].url",
    "result_type": "url",         # url | base64 | binary
    "result_req": {"url": "", "method": "GET", "body_tpl": "{}"},   # 可选：轮询成功后单独取结果
    "timeout": 300, "retries": 2, "concurrency": 2,
    "fallback": [],
    "tested_at": "", "test_ms": 0, "last_error": "",
}


# ---------------------------------------------------------------- 配置存取
def _ensure():
    os.makedirs(os.path.dirname(CONF), exist_ok=True)
    if not os.path.isfile(CONF):
        with open(CONF, "w", encoding="utf-8") as f:
            json.dump({"items": []}, f, ensure_ascii=False, indent=1)


def load_items():
    _ensure()
    try:
        with open(CONF, encoding="utf-8") as f:
            d = json.load(f)
        items = d.get("items") if isinstance(d, dict) else d
        return [x for x in (items or []) if isinstance(x, dict)]
    except Exception:
        return []


def save_items(items):
    _ensure()
    with open(CONF, "w", encoding="utf-8") as f:
        json.dump({"items": items or []}, f, ensure_ascii=False, indent=1)
    return True


def get_item(iid):
    for it in load_items():
        if it.get("id") == iid:
            return it
    return None


def normalize(item):
    """把前端传来的半成品补全成完整配置"""
    out = json.loads(json.dumps(DEFAULTS))
    for k, v in (item or {}).items():
        if k in ("auth", "upload", "async", "result_req") and isinstance(v, dict):
            cur = dict(out.get(k) or {})
            cur.update(v)
            out[k] = cur
        elif k == "headers" and isinstance(v, dict):
            out["headers"] = v
        elif k == "fallback" and isinstance(v, list):
            out["fallback"] = [str(x) for x in v if x]
        else:
            out[k] = v
    out["kind"] = out["kind"] if out["kind"] in KINDS else "image"
    if not out.get("id"):
        out["id"] = "cap_" + uuid.uuid4().hex[:10]
    if isinstance(out.get("headers"), str):
        try:
            out["headers"] = json.loads(out["headers"] or "{}")
        except Exception:
            out["headers"] = {}
    return out


def upsert(item):
    it = normalize(item)
    items = load_items()
    for i, x in enumerate(items):
        if x.get("id") == it["id"]:
            items[i] = it
            break
    else:
        items.append(it)
    save_items(items)
    return it


def remove(iid):
    items = [x for x in load_items() if x.get("id") != iid]
    save_items(items)
    return True


def pick(kind, prefer=""):
    """挑一条可用接口：指定 id 优先，其次同类型里第一条启用的"""
    items = [x for x in load_items() if x.get("enabled", True) and x.get("kind") == kind]
    if prefer:
        for x in items:
            if x.get("id") == prefer:
                return x
        one = get_item(prefer)
        if one and one.get("enabled", True):
            return one
    return items[0] if items else None


def has_kind(kind):
    return any(x.get("enabled", True) and x.get("kind") == kind for x in load_items())


def mask(items):
    """给前端看的列表：Key 打码，其余原样"""
    out = []
    for it in items:
        c = json.loads(json.dumps(it))
        key = ((c.get("auth") or {}).get("key") or "")
        c["auth"]["key_masked"] = ("%s****%s" % (key[:4], key[-4:])) if len(key) > 10 else ("已填" if key else "")
        c["auth"]["key_set"] = bool(key)
        c["auth"]["key"] = ""
        out.append(c)
    return out


# ---------------------------------------------------------------- 模板渲染
def pick_path(obj, path):
    """点号路径取值，支持 data.items[0].url 这种写法；取不到返回 None"""
    if not path:
        return None
    cur = obj
    for seg in str(path).split("."):
        if not seg:
            continue
        m = re.match(r"^([^\[\]]*)((?:\[\d+\])*)$", seg)
        name, idxs = (m.group(1), m.group(2)) if m else (seg, "")
        if name:
            if isinstance(cur, dict):
                if name not in cur:
                    return None
                cur = cur[name]
            else:
                return None
        for idx in re.findall(r"\[(\d+)\]", idxs or ""):
            if not isinstance(cur, (list, tuple)):
                return None
            i = int(idx)
            if i >= len(cur):
                return None
            cur = cur[i]
    return cur


def all_keys(obj, prefix="", depth=0, out=None):
    """失败时给出"响应里实际有什么"，最多三层"""
    out = [] if out is None else out
    if depth > 2 or not isinstance(obj, dict):
        return out
    for k, v in list(obj.items())[:14]:
        p = (prefix + "." + k) if prefix else k
        out.append(p)
        if isinstance(v, dict):
            all_keys(v, p, depth + 1, out)
        elif isinstance(v, list) and v and isinstance(v[0], dict):
            all_keys(v[0], p + "[0]", depth + 1, out)
    return out


def render_body(tpl, ctx):
    """把 {{变量}} 填进模板，返回可 json.loads 的字符串

    三种替换顺序很关键：
      1. "{{images}}" 这类数组占位，连同外面的引号一起换成 JSON 数组
      2. 数值占位（无引号）换成裸数字
      3. 其余按字符串转义填充（模板里已经有引号）
    """
    out = str(tpl or "{}")
    for name in ARRAY_VARS:
        val = ctx.get(name)
        if val is None:
            continue
        if not isinstance(val, list):
            val = [val]
        pat = r'"\{\{\s*%s\s*\}\}"' % name
        out = re.sub(pat, lambda m, v=val: json.dumps(v, ensure_ascii=False), out)
    for name in NUM_VARS:
        if ctx.get(name) is None:
            continue
        try:
            n = int(float(ctx.get(name)))
        except Exception:
            continue
        out = re.sub(r"\{\{\s*%s\s*\}\}" % name, str(n), out)

    def _s(m):
        k = m.group(1)
        v = ctx.get(k)
        if v is None:
            return ""
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False)[1:-1]
        return json.dumps(str(v), ensure_ascii=False)[1:-1]

    return VAR_RE.sub(_s, out)


def render_url(tpl, ctx):
    def _s(m):
        v = ctx.get(m.group(1))
        return "" if v is None else str(v)
    return VAR_RE.sub(_s, str(tpl or ""))


# ---------------------------------------------------------------- HTTP
def _auth_apply(item, url, headers, params):
    a = item.get("auth") or {}
    t = a.get("type") or "bearer"
    key = (a.get("key") or "").strip()
    if t == "bearer" and key:
        headers[a.get("header") or "Authorization"] = "Bearer " + key
    elif t == "custom_header" and key:
        headers[a.get("header") or "X-API-Key"] = key
    elif t == "query" and key:
        params[a.get("query_name") or "api_key"] = key
    return url, headers, params


def _extra_headers(item):
    h = {"Content-Type": "application/json"}
    for k, v in (item.get("headers") or {}).items():
        if k:
            h[str(k)] = str(v)
    return h


def _upload_one(item, path):
    up = item.get("upload") or {}
    url = (up.get("url") or "").strip()
    if not url:
        raise RuntimeError("选了「先上传换地址」但没配上传接口")
    headers = {kk: str(vv) for kk, vv in (item.get("headers") or {}).items()}
    headers.pop("Content-Type", None)
    _, headers, _ = _auth_apply(item, url, headers, {})
    name = os.path.basename(path)
    with open(path, "rb") as f:
        data = f.read()
    field = up.get("field") or "file"
    r = requests.post(url, headers=headers, files={field: (name, data)}, timeout=180)
    if r.status_code != 200:
        raise RuntimeError("上传失败 HTTP %s：%s" % (r.status_code, (r.text or "")[:160]))
    try:
        j = r.json()
    except Exception:
        raise RuntimeError("上传接口返回的不是 JSON：%s" % (r.text or "")[:160])
    val = pick_path(j, up.get("resp_path") or "data.url")
    if not val:
        raise RuntimeError("上传成功但按路径 %s 没取到地址" % (up.get("resp_path") or "data.url"))
    pre = up.get("id_prefix") or ""
    return str(val) if str(val).startswith("http") else (pre + str(val))


def prepare_images(item, paths):
    """把本地图片变成这条接口要的形态，返回 (values, files)"""
    paths = [p for p in (paths or []) if p and os.path.isfile(p)]
    mode = item.get("image_mode") or "b64"
    if not paths:
        return [], []
    if mode == "b64":
        out = []
        for p in paths:
            with open(p, "rb") as f:
                raw = f.read()
            ext = (os.path.splitext(p)[1] or ".png").lstrip(".").lower()
            mime = "image/jpeg" if ext in ("jpg", "jpeg") else ("image/webp" if ext == "webp" else "image/png")
            out.append("data:%s;base64,%s" % (mime, base64.b64encode(raw).decode()))
        return out, []
    if mode in ("url", "upload_first"):
        return [_upload_one(item, p) for p in paths], []
    # multipart：文件随请求一起发
    field = (item.get("upload") or {}).get("field") or "image"
    files = []
    for p in paths:
        ext = (os.path.splitext(p)[1] or ".png").lstrip(".").lower()
        mime = "image/jpeg" if ext in ("jpg", "jpeg") else "image/png"
        files.append((field, (os.path.basename(p), open(p, "rb").read(), mime)))
    return [], files


# ---------------------------------------------------------------- 调用
def call_once(item, ctx, log=None, timeout_override=None):
    """调一次接口。返回 (ok, bytes|None, msg, meta)"""
    log = log or (lambda m: None)
    meta = {"steps": [], "request": "", "response": ""}
    t0 = time.time()

    def step(ok, title, detail="", ms=0):
        meta["steps"].append({"ok": ok, "title": title, "detail": detail, "ms": int(ms)})
        log(("✅ " if ok else "❌ ") + title + (("：" + detail) if detail else ""))

    # 1. 参考图
    vals, files = [], []
    imgs = ctx.get("images") or []
    if imgs:
        try:
            ts = time.time()
            vals, files = prepare_images(item, imgs)
            ctx = dict(ctx)
            ctx["images"] = vals or [""] * len(imgs)
            ctx["image"] = ctx["images"][0] if ctx["images"] else ""
            ctx["first_frame_image"] = ctx["images"][0] if ctx["images"] else ""
            if len(ctx["images"]) > 1:
                ctx["last_frame_image"] = ctx["images"][-1]
            step(True, "参考图 %d 张（%s）" % (len(imgs), item.get("image_mode")),
                 "已转为接口需要的形态", time.time() - ts)
        except Exception as e:
            step(False, "参考图处理失败", str(e))
            return False, None, str(e), meta

    # 1.5 按序号摊开：RH Enhanced 全能参考用 refImage1..refImage9 九个独立字段
    #    （不是 imageUrls 数组；未用到的位置补空串，平台自己也是这么传的）
    ctx = dict(ctx)
    _vals = ctx.get("images") or []
    for _i in range(1, 10):
        ctx["refImage%d" % _i] = _vals[_i - 1] if _i <= len(_vals) else ""

    # 2. 组装请求（{{key}} 让 apiKey 能放进 body，RunningHub 旧版就是这种）
    ctx = dict(ctx)
    _k = (item.get("auth") or {}).get("key") or ""
    ctx.setdefault("key", _k)
    ctx.setdefault("api_key", _k)
    ctx.setdefault("prompt_json", "{}")   # 自建 ComfyUI 模板要把整份工作流塞进去，缺省给空对象，避免渲染出非法 JSON
    # 数字变量缺省值：否则模板里 {{seed}} / {{duration}} 会被替换成空串，JSON 直接坏掉
    for _k, _v in (("seed", 0), ("duration", 5), ("fps", 24), ("width", 1280), ("height", 720),
                   ("steps", 20), ("cfg", 1.0)):
        if ctx.get(_k) in (None, ""):
            ctx[_k] = _v
    if not ctx.get("ratio"):
        m = re.search(r"(\d+)\s*[:：]\s*(\d+)", str(ctx.get("aspect") or ""))
        if m:
            ctx["ratio"] = "%s:%s" % (m.group(1), m.group(2))
        elif ctx.get("width") and ctx.get("height"):
            ctx["ratio"] = "%d:%d" % (int(ctx["width"]), int(ctx["height"]))
    if not ctx.get("orientation"):
        _a = str(ctx.get("aspect") or "") + " " + str(ctx.get("ratio") or "")
        ctx["orientation"] = ("portrait" if re.search(r"(9\s*[:：]\s*16|3\s*[:：]\s*4|portrait|竖)", _a)
                              else "landscape")
    url = render_url(item.get("url"), ctx)
    headers = _extra_headers(item)
    params = {}
    url, headers, params = _auth_apply(item, url, headers, params)
    body_txt = ""
    kwargs = {}
    try:
        if files:
            headers.pop("Content-Type", None)
            body_txt = render_body(item.get("body_tpl"), ctx)
            try:
                form = json.loads(body_txt)
            except Exception:
                form = {}
            kwargs["data"] = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v))
                              for k, v in form.items()}
            kwargs["files"] = files
        elif (item.get("method") or "POST").upper() == "GET":
            body_txt = render_body(item.get("body_tpl"), ctx)
            try:
                for k, v in (json.loads(body_txt) or {}).items():
                    params[k] = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
            except Exception:
                pass
        else:
            body_txt = render_body(item.get("body_tpl"), ctx)
            kwargs["data"] = body_txt.encode("utf-8")
    except Exception as e:
        step(False, "请求体渲染失败", "%s（模板里可能有多余引号或非 JSON 内容）" % e)
        return False, None, "请求体不是合法 JSON：%s" % e, meta
    meta["request"] = body_txt

    # 3. 发请求
    to = timeout_override or int(item.get("timeout") or 300)
    resp = None
    for attempt in range(int(item.get("retries") or 0) + 1):
        try:
            ts = time.time()
            resp = requests.request((item.get("method") or "POST").upper(), url,
                                    headers=headers, params=params or None,
                                    timeout=to, **kwargs)
            step(resp.status_code == 200, "%s %s" %
                 ((item.get("method") or "POST").upper(), urlparse(url).path or url),
                 "HTTP %s · %d B" % (resp.status_code, len(resp.content)), time.time() - ts)
            if resp.status_code == 200:
                break
            if attempt >= int(item.get("retries") or 0):
                msg = "接口返回 HTTP %s：%s" % (resp.status_code, (resp.text or "")[:200])
                return False, None, msg, meta
            log("↻ 第 %d 次重试…" % (attempt + 1))
            time.sleep(1.5)
        except Exception as e:
            if attempt >= int(item.get("retries") or 0):
                step(False, "请求没发出去", str(e))
                return False, None, "请求失败：%s" % e, meta
            time.sleep(1.5)

    # 4. 读响应
    try:
        data = resp.json()
    except Exception:
        if (item.get("result_type") == "binary"):
            return True, resp.content, "", meta
        step(False, "响应不是 JSON", (resp.text or "")[:160])
        return False, None, "响应不是 JSON，无法按路径取值", meta
    meta["response"] = json.dumps(data, ensure_ascii=False)[:4000]

    # 5. 异步轮询
    if (item.get("mode") or "sync") == "async":
        a = item.get("async") or {}
        tid = pick_path(data, a.get("id_path") or "")
        if not tid:
            step(False, "取不到任务 ID", "按路径 %s 没找到；响应里实际有：%s"
                 % (a.get("id_path"), "、".join(all_keys(data)[:8])))
            return False, None, "任务 ID 路径没命中", meta
        ctx2 = dict(ctx)
        ctx2["task_id"] = tid
        ctx = ctx2          # 让后面的「结果接口」也能用 {{task_id}}
        poll_url = render_url(a.get("poll_url"), ctx2)
        if not poll_url:
            return False, None, "异步模式没填轮询地址", meta
        success = [str(x).lower() for x in (a.get("success") or ["SUCCEEDED"])]
        fails = [str(x).lower() for x in (a.get("fail") or ["FAILED"])]
        iv = max(1, int(a.get("interval") or 3))
        deadline = time.time() + int(a.get("timeout") or 600)
        last = data
        polls = 0
        while time.time() < deadline:
            time.sleep(iv)
            polls += 1
            try:
                r2 = requests.request((a.get("poll_method") or "GET"), poll_url,
                                      headers=_extra_headers(item), timeout=60)
                last = r2.json()
            except Exception as e:
                log("… 第 %d 次轮询失败：%s" % (polls, e))
                continue
            st = str(pick_path(last, a.get("status_path") or "") or "").lower()
            if st in success:
                step(True, "轮询完成（%d 次）" % polls, "状态 %s" % st)
                data = last
                break
            if st in fails:
                step(False, "任务失败", "状态 %s：%s" % (st, json.dumps(last, ensure_ascii=False)[:200]))
                return False, None, "任务在平台侧失败（%s）" % st, meta
            if polls % 10 == 0:
                log("… 仍在跑（%s，已 %ds）" % (st or "无状态", polls * iv))
        else:
            step(False, "轮询超时", "超过 %s 秒" % a.get("timeout"))
            return False, None, "轮询超时", meta
        meta["response"] = json.dumps(data, ensure_ascii=False)[:4000]

    # 5.5 结果接口（可选）：轮询只给状态、结果要单独取的平台（如 RunningHub 旧版 outputs）
    rr = item.get("result_req") or {}
    if (rr.get("url") or "").strip():
        try:
            rurl = render_url(rr.get("url"), ctx)
            rbody = render_body(rr.get("body_tpl") or "{}", ctx)
            rmethod = (rr.get("method") or "GET").upper()
            rh = _extra_headers(item)
            rh, = (_auth_apply(item, rurl, rh, {})[1],)
            ts = time.time()
            if rmethod == "GET":
                r4 = requests.request("GET", rurl, headers=rh, timeout=to)
            else:
                r4 = requests.request(rmethod, rurl, headers=rh, data=rbody.encode("utf-8"), timeout=to)
            step(r4.status_code == 200, "%s %s（取结果）" % (rmethod, urlparse(rurl).path or rurl),
                 "HTTP %s · %d B" % (r4.status_code, len(r4.content)), time.time() - ts)
            if r4.status_code == 200:
                try:
                    data = r4.json()
                    meta["response"] = json.dumps(data, ensure_ascii=False)[:4000]
                except Exception:
                    pass
        except Exception as e:
            step(False, "结果接口调用失败", str(e))
            return False, None, "结果接口失败：%s" % e, meta

    # 6. 取结果
    rt = (item.get("result_type") or "url").lower()
    if rt == "binary":
        return True, resp.content, "", meta
    val = pick_path(data, item.get("result_path") or "")
    if not val:
        keys = "、".join(all_keys(data)[:10])
        step(False, "结果路径没命中", "按 %s 没取到；响应里实际有：%s" % (item.get("result_path"), keys))
        meta["actual_keys"] = all_keys(data)[:14]
        return False, None, "结果路径 %s 没命中" % item.get("result_path"), meta
    val = str(val)
    if rt == "base64":
        try:
            raw = val.split(",", 1)[1] if val.startswith("data:") else val
            step(True, "结果是 base64", "解码后准备落盘")
            return True, base64.b64decode(raw), "", meta
        except Exception as e:
            step(False, "base64 解码失败", str(e))
            return False, None, "base64 解码失败", meta
    ts = time.time()
    try:
        r3 = requests.get(val, timeout=600)
        if r3.status_code != 200:
            step(False, "下载结果失败", "HTTP %s" % r3.status_code)
            return False, None, "下载结果失败 HTTP %s" % r3.status_code, meta
        step(True, "下载结果", "%d B" % len(r3.content), time.time() - ts)
        return True, r3.content, "", meta
    except Exception as e:
        step(False, "下载结果失败", str(e))
        return False, None, "下载结果失败：%s" % e, meta


def run(kind, ctx, prefer="", log=None):
    """按类型跑一条接口，失败自动切备用。返回 (ok, bytes, msg, used_item, meta)"""
    log = log or (lambda m: None)
    chain = []
    first = pick(kind, prefer)
    if not first:
        return False, None, "还没有配置「%s」类接口（🔌 接口配置）" % kind, None, {}
    chain.append(first)
    for fid in (first.get("fallback") or []):
        one = get_item(fid)
        if one and one.get("enabled", True):
            chain.append(one)
    last_msg = ""
    last_meta = {}
    for i, item in enumerate(chain):
        if i:
            log("↪ 切换到备用接口「%s」" % item.get("name"))
        try:
            ok, data, msg, meta = call_once(item, dict(ctx), log=log)
        except Exception as e:
            ok, data, msg, meta = False, None, "%s: %s" % (type(e).__name__, e), {}
        if ok:
            return True, data, "", item, meta
        last_msg = msg
        last_meta = meta or last_meta
        it2 = dict(item)
        it2["last_error"] = msg
        upsert(it2)
    return False, None, last_msg or "调用失败", chain[0] if chain else None, last_meta


# ---------------------------------------------------------------- 出图/改图快捷入口
def _size_of(aspect, ctx=None):
    w, h = 1024, 1024
    a = str(aspect or "")
    if "9:16" in a:
        w, h = 720, 1280
    elif "16:9" in a:
        w, h = 1280, 720
    elif "4:3" in a:
        w, h = 1024, 768
    elif "3:4" in a:
        w, h = 768, 1024
    elif "21:9" in a:
        w, h = 1344, 576
    return w, h


def gen_image(prompt, aspect="1:1", negative="", seed=None, prefer="", log=None):
    w, h = _size_of(aspect)
    ctx = {"prompt": prompt, "negative": negative or "", "aspect": aspect,
           "width": w, "height": h, "seed": seed if seed is not None else int(time.time()) % 1000000,
           "duration": 5, "fps": 24}
    ok, data, msg, item, meta = run("image", ctx, prefer=prefer, log=log)
    return ok, data, msg


def edit_image(src_path, instruction, prefer="", log=None):
    ctx = {"prompt": instruction, "negative": "", "aspect": "1:1",
           "width": 1024, "height": 1024, "seed": int(time.time()) % 1000000,
           "images": [src_path], "duration": 5, "fps": 24}
    ok, data, msg, item, meta = run("edit", ctx, prefer=prefer, log=log)
    return ok, data, msg


# ---------------------------------------------------------------- 视频：伪装成 ComfyUI
def _extract_ctx(wf):
    """从管线提交的工作流里抽出提示词 / 种子 / 尺寸 / 参考图文件名"""
    prompt, negative, seed, w, h, fps = "", "", 0, 1280, 720, 24
    aspect = "16:9"
    imgs = []
    for nid, node in (wf or {}).items():
        if not isinstance(node, dict):
            continue
        ct = node.get("class_type") or ""
        ins = node.get("inputs") or {}
        if ct in ("LoadImage", "LoadImageMask") and isinstance(ins.get("image"), str):
            imgs.append(ins["image"])
        elif ct in ("PrimitiveStringMultiline", "PrimitiveString") and ins.get("value"):
            prompt = prompt or str(ins["value"])
        elif ct == "CLIPTextEncode" and isinstance(ins.get("text"), str) and ins["text"].strip():
            if not prompt:
                prompt = ins["text"]
            elif not negative and ins["text"] != prompt:
                negative = ins["text"]
        elif ct == "RandomNoise":
            for k in ("noise_seed", "seed"):
                if ins.get(k):
                    try:
                        seed = int(ins[k])
                    except Exception:
                        pass
        elif ct == "ResolutionSelector":
            raw_aspect = ins.get("aspect_ratio") or "16:9"
            aspect = raw_aspect
            w, h = _size_of(raw_aspect)
        elif ct == "VHS_VideoCombine":
            try:
                fps = int(ins.get("frame_rate") or 24)
            except Exception:
                pass
    return {"prompt": prompt, "negative": negative, "seed": seed,
            "width": w, "height": h, "fps": fps, "duration": 5, "images": imgs,
            "aspect": aspect}


class CustomProxy:
    """把任务型视频接口包装成 ComfyUI 协议，管线零改动"""

    def __init__(self, item, log=None):
        self.item = item
        self.log = log or (lambda m: None)
        self.uploads = {}
        self.tasks = {}
        self.files = {}
        self.lock = threading.Lock()
        self.httpd = None
        self.port = 0
        self.last_error = ""
        self.fatal = ""

    def start(self):
        p = self

        class H(_ProxyHandler):
            pass

        H.proxy = p
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.2},
                         daemon=True).start()
        self.log("🔌 自定义接口代理已启动：127.0.0.1:%d → %s" % (self.port, self.item.get("name")))
        return self

    def stop(self):
        try:
            if self.httpd:
                self.httpd.shutdown()
                self.httpd.server_close()
        except Exception:
            pass
        self.httpd = None

    def alive(self):
        return bool(self.httpd)

    def cancel_all(self):
        for t in list(self.tasks.values()):
            t["cancel"] = True
        return []

    def remember(self, name, data):
        d = os.path.join(CACHE, "in")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, os.path.basename(name or "upload.png"))
        with open(p, "wb") as f:
            f.write(data)
        with self.lock:
            self.uploads[os.path.basename(name)] = p
        return os.path.basename(name)

    def submit(self, wf):
        ctx = _extract_ctx(wf)
        tid = "CAP" + uuid.uuid4().hex[:8]
        rec = {"state": "RUNNING", "t": time.time(), "file": "", "err": "", "cancel": False,
               "ctx": ctx, "steps": []}
        with self.lock:
            self.tasks[tid] = rec

        def work():
            paths = []
            for nm in ctx.get("images") or []:
                with self.lock:
                    paths.append(self.uploads.get(os.path.basename(nm), ""))
            c = dict(ctx)
            c["images"] = [x for x in paths if x]
            self.log("🔌 提交自定义视频接口「%s」（参考图 %d 张）"
                     % (self.item.get("name"), len(c["images"])))
            try:
                ok, data, msg, used, meta = run("video", c, prefer=self.item.get("id"), log=self.log)
            except Exception as e:
                ok, data, msg = False, None, "%s: %s" % (type(e).__name__, e)
            if not ok:
                rec["state"] = "FAILED"
                rec["err"] = msg or "调用失败"
                self.last_error = rec["err"]
                self.fatal = rec["err"]
                self.log("❌ 自定义视频接口失败：%s" % rec["err"])
                return
            ext = ".mp4"
            name = "cap_%s%s" % (tid, ext)
            out = os.path.join(CACHE, name)
            with open(out, "wb") as f:
                f.write(data)
            with self.lock:
                self.files[name] = out
            rec["file"] = name
            rec["state"] = "DONE"

        threading.Thread(target=work, daemon=True).start()
        return tid

    def history(self, tid):
        rec = self.tasks.get(tid)
        if not rec:
            return {}
        if rec["state"] != "DONE":
            return {}
        ent = {"filename": rec["file"], "subfolder": "", "type": "output"}
        return {tid: {"status": {"status_str": "success", "completed": True, "messages": []},
                      "outputs": {"168": {"videos": [ent]}, "285": {"videos": [ent]}}}}

    def view_bytes(self, fn):
        p = self.files.get(os.path.basename(fn or ""))
        if p and os.path.isfile(p):
            with open(p, "rb") as f:
                return f.read()
        return None


CACHE = os.path.join(os.environ.get("TEMP") or "/tmp", "oubu_custom_api")


class _ProxyHandler(BaseHTTPRequestHandler):
    proxy: CustomProxy = None

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        if p == "/system_stats":
            return self._send(200, {"system": {"os": "linux", "comfyui_version": "custom-api"},
                                    "devices": [{"name": "自定义接口（%s）" % self.proxy.item.get("name"),
                                                 "type": "cuda", "vram_total": 0, "vram_free": 0}]})
        if p.startswith("/history/"):
            if self.proxy.fatal:
                return self._send(500, "custom-api: " + self.proxy.fatal)
            return self._send(200, self.proxy.history(p[len("/history/"):]))
        if p == "/view":
            fn = (parse_qs(u.query).get("filename") or [""])[0]
            raw = self.proxy.view_bytes(fn)
            if raw is None:
                return self._send(404, {"error": "no such file"})
            ext = os.path.splitext(fn)[1].lower()
            return self._send(200, raw, {".mp4": "video/mp4", ".png": "image/png",
                                         ".jpg": "image/jpeg"}.get(ext, "application/octet-stream"))
        if p == "/queue":
            return self._send(200, {"queue_running": [], "queue_pending": []})
        if p in ("/object_info", "/object_info/"):
            return self._send(200, {})
        return self._send(404, {"error": "not found", "path": p})

    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        if p == "/upload/image":
            try:
                fields = _multipart(self.headers.get("Content-Type", ""), raw)
                item = fields.get("image") or fields.get("file") or next(iter(fields.values()), None)
                if not item:
                    return self._send(400, {"error": "没有文件"})
                fname, data = item
                nm = self.proxy.remember(fname or ("up_%d.png" % int(time.time())), data)
                return self._send(200, {"name": nm, "subfolder": "", "type": "input"})
            except Exception as e:
                return self._send(500, {"error": str(e)})
        if p == "/prompt":
            if self.proxy.fatal:
                return self._send(500, "custom-api: " + self.proxy.fatal)
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                return self._send(400, {"error": "body 不是 JSON"})
            wf = body.get("prompt")
            if not isinstance(wf, dict):
                return self._send(200, {"node_errors": {"_": {"class_type": "Input",
                                                              "errors": [{"message": "空工作流"}]}}})
            tid = self.proxy.submit(wf)
            return self._send(200, {"prompt_id": tid, "number": 1, "node_errors": {}})
        if p == "/interrupt":
            self.proxy.cancel_all()
            return self._send(200, {"ok": True})
        if p == "/queue":
            return self._send(200, {})
        return self._send(404, {"error": "not found"})


def _multipart(ctype, body):
    if "boundary=" not in (ctype or ""):
        return {}
    import email.parser
    import email.policy
    head = ("Content-Type: " + ctype + "\r\nMIME-Version: 1.0\r\n\r\n").encode()
    msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(head + body)
    out = {}
    if not msg.is_multipart():
        return out
    for part in msg.iter_parts():
        try:
            name = part.get_param("name", header="content-disposition")
            out[name] = (part.get_filename(), part.get_payload(decode=True) or b"")
        except Exception:
            pass
    return out


_VIDEO_PROXY = None
_VLOCK = threading.Lock()


def current():
    return _VIDEO_PROXY


def current_cancel():
    p = current()
    return p.cancel_all() if p else []


def video_proxy(prefer="", log=None):
    global _VIDEO_PROXY
    item = pick("video", prefer)
    if not item:
        raise RuntimeError("还没有配置「视频」类接口（🔌 接口配置）")
    with _VLOCK:
        if _VIDEO_PROXY and _VIDEO_PROXY.item.get("id") == item.get("id") and _VIDEO_PROXY.alive():
            if log:
                _VIDEO_PROXY.log = log
            return _VIDEO_PROXY
        if _VIDEO_PROXY:
            _VIDEO_PROXY.stop()
        _VIDEO_PROXY = CustomProxy(item, log=log).start()
        return _VIDEO_PROXY


# ---------------------------------------------------------------- 模板库
TEMPLATES = [
    {"key": "openai_img", "name": "OpenAI 兼容 · 文生图", "item": {
        "name": "OpenAI 兼容 · 文生图", "kind": "image", "method": "POST",
        "url": "https://api.example.com/v1/images/generations",
        "auth": {"type": "bearer", "header": "Authorization", "key": ""},
        "body_tpl": '{\n  "model": "{{model}}",\n  "prompt": "{{prompt}}",\n  "n": 1,\n  "size": "{{width}}x{{height}}"\n}',
        "result_path": "data[0].url", "image_mode": "b64", "model": "gpt-image-1"}},
    {"key": "nano", "name": "中转站 · nano-banana（带参考图）", "item": {
        "name": "中转站 · nano-banana", "kind": "image", "method": "POST",
        "url": "https://api.example.com/v1/images/generations",
        "body_tpl": '{\n  "model": "nano-banana",\n  "prompt": "{{prompt}}",\n  "image": "{{images}}",\n  "size": "{{width}}x{{height}}"\n}',
        "result_path": "data.data[0].url", "image_mode": "b64", "model": "nano-banana"}},
    {"key": "comfy_json", "name": "自建 ComfyUI · /prompt 样式", "item": {
        "name": "自建 ComfyUI", "kind": "image", "method": "POST",
        "url": "http://10.0.0.12:8188/prompt",
        "auth": {"type": "none", "key": ""},
        "body_tpl": '{\n  "prompt": {{prompt_json}}\n}',
        "result_path": "", "image_mode": "b64"}},
    {"key": "async_task", "name": "通用异步 · 提交 + 轮询", "item": {
        "name": "通用异步接口", "kind": "video", "method": "POST",
        "url": "https://api.example.com/v1/video/create",
        "body_tpl": '{\n  "prompt": "{{prompt}}",\n  "image": "{{first_frame_image}}",\n  "duration": {{duration}},\n  "fps": {{fps}}\n}',
        "mode": "async",
        "async": {"id_path": "data.task_id", "poll_url": "https://api.example.com/v1/video/{{task_id}}",
                  "status_path": "data.status", "success": ["SUCCEEDED"], "interval": 3, "timeout": 900},
        "result_path": "data.video_url", "image_mode": "url", "model": "seedance"}},
    {"key": "grsai_nano", "name": "Grsai · nano-banana-2（图片）", "item": {
        "name": "Grsai · nano-banana-2", "kind": "image", "method": "POST",
        "url": "https://grsaiapi.com/v1/api/generate",
        "auth": {"type": "bearer", "header": "Authorization", "key": ""},
        "body_tpl": '{"model": "nano-banana-2", "prompt": "{{prompt}}", "images": "{{images}}", "aspectRatio": "{{ratio}}", "imageSize": "1K", "replyType": "json"}',
        "image_mode": "b64", "result_path": "results[0].url", "result_type": "url",
        "timeout": 180},
     "note": "Grsai 统一端点 /v1/api/generate，靠 model 区分。参考图支持 base64 或 URL，最多 9 张。"
              "国内节点把 URL 换成 https://grsai.dakka.com.cn/v1/api/generate 更快。"},

    {"key": "grsai_gptimg", "name": "Grsai · gpt-image-2 / 2.5（图片）", "item": {
        "name": "Grsai · gpt-image-2", "kind": "image", "method": "POST",
        "url": "https://grsaiapi.com/v1/api/generate",
        "auth": {"type": "bearer", "header": "Authorization", "key": ""},
        "body_tpl": '{"model": "gpt-image-2", "prompt": "{{prompt}}", "images": "{{images}}", "aspectRatio": "{{ratio}}", "quality": "auto", "replyType": "json"}',
        "image_mode": "b64", "result_path": "results[0].url", "result_type": "url",
        "timeout": 180},
     "note": "aspectRatio 对 gpt-image-2 直接给比例串（16:9、9:16…）；换成 vip / flare / sunburst 型号时要给像素值"
              "（16:9 → 2048x1152）。quality：gpt-image-2 只有 auto，flare/sunburst 可选 low~max。"},

    {"key": "grsai_h3", "name": "Grsai · minimax-h3（视频）", "item": {
        "name": "Grsai · minimax-h3", "kind": "video", "method": "POST",
        "url": "https://grsaiapi.com/v1/api/generate",
        "auth": {"type": "bearer", "header": "Authorization", "key": ""},
        "body_tpl": '{"model": "minimax-h3", "prompt": "{{prompt}}", "aspectRatio": "{{orientation}}", "images": "{{images}}", "resolution": "768p", "duration": {{duration}}, "seed": {{seed}}, "promptSkill": false, "replyType": "async"}',
        "image_mode": "b64",
        "mode": "async",
        "async": {"id_path": "id", "poll_url": "https://grsaiapi.com/v1/api/result?id={{task_id}}",
                  "poll_method": "GET", "status_path": "status",
                  "success": ["succeeded"], "fail": ["failed", "violation"],
                  "interval": 8, "timeout": 1800},
        "result_path": "results[0].url", "result_type": "url", "timeout": 60},
     "note": "aspectRatio 只认 portrait / landscape（不是 16:9）→ 用 {{orientation}} 自动判。"
              "**promptSkill 必须设 false**：我们给的已经是六段提示词，平台再优化一遍会改坏结构。"
              "duration 1~15 秒整数（1080p 最多 10 秒）；参考图 base64 或 URL，最多 9 张；另可加 audios（≤3）。"
              "文档提醒：minimax-h3 需要精确提示词，门槛较高。"},

    {"key": "grsai_agnes", "name": "Grsai · agnes-video-2.5（视频）", "item": {
        "name": "Grsai · agnes-video-2.5", "kind": "video", "method": "POST",
        "url": "https://grsaiapi.com/v1/api/generate",
        "auth": {"type": "bearer", "header": "Authorization", "key": ""},
        "body_tpl": '{"model": "agnes-video-2.5", "prompt": "{{prompt}}", "aspectRatio": "{{ratio}}", "images": "{{images}}", "resolution": "1080p", "duration": {{duration}}, "seed": {{seed}}, "replyType": "async"}',
        "image_mode": "b64",
        "mode": "async",
        "async": {"id_path": "id", "poll_url": "https://grsaiapi.com/v1/api/result?id={{task_id}}",
                  "poll_method": "GET", "status_path": "status",
                  "success": ["succeeded"], "fail": ["failed", "violation"],
                  "interval": 8, "timeout": 1800},
        "result_path": "results[0].url", "result_type": "url", "timeout": 60},
     "note": "aspectRatio 支持 16:9 / 9:16 / 21:9 / 4:3 / 1:1 / 3:4 → 用 {{ratio}}；"
              "resolution 是 720p / 1080p / 2k；duration 4~12 秒整数；参考图最多 5 张。"},

    {"key": "rh_v2", "name": "RunningHub · AI App（v2 提交+轮询）", "item": {
        "name": "RunningHub · AI App", "kind": "video", "method": "POST",
        "url": "https://www.runninghub.cn/openapi/v2/run/ai-app/2090774740146413570",
        "auth": {"type": "bearer", "header": "Authorization", "key": ""},
        "body_tpl": '{\n  "nodeInfoList": [\n    {"nodeId": "138", "fieldName": "text", "fieldValue": "{{prompt}}"},\n    {"nodeId": "132", "fieldName": "value", "fieldValue": {{duration}}}\n  ]\n}',
        "mode": "async",
        "async": {"id_path": "taskId", "poll_url": "https://www.runninghub.cn/openapi/v2/query",
                  "poll_method": "POST", "status_path": "status",
                  "success": ["SUCCESS"], "fail": ["FAILED"], "interval": 6, "timeout": 1800},
        "result_path": "results[0].url", "image_mode": "b64", "timeout": 60},
     "note": "URL 里的 2090774740146413570 换成你的 App ID（画布/工作流发布成 AI 应用后得到）。"
              "nodeId 要换成你自己工作流里的：提示词节点、时长节点等。"},

    {"key": "rh_h3_i2v", "name": "RunningHub · MiniMax-H3 首尾帧（模型 API）", "item": {
        "name": "RunningHub · H3 首尾帧", "kind": "video", "method": "POST",
        "url": "https://www.runninghub.cn/openapi/v2/minimax/hailuo-h3/image-to-video",
        "auth": {"type": "bearer", "header": "Authorization", "key": ""},
        "body_tpl": '{\n  "prompt": "{{prompt}}",\n  "resolution": "768P",\n  "duration": "{{duration}}",\n  "firstFrameUrl": "{{first_frame_image}}",\n  "lastFrameUrl": "{{last_frame_image}}",\n  "aigc_watermark": false\n}',
        "image_mode": "upload_first",
        "upload": {"url": "https://www.runninghub.cn/openapi/v2/media/upload/binary",
                   "field": "file", "resp_path": "data.download_url", "id_prefix": ""},
        "mode": "async",
        "async": {"id_path": "taskId", "poll_url": "https://www.runninghub.cn/openapi/v2/query",
                  "poll_method": "POST", "status_path": "status",
                  "success": ["SUCCESS"], "fail": ["FAILED"], "interval": 6, "timeout": 1800},
        "result_path": "results[0].url", "result_type": "url", "timeout": 60},
     "note": "模型 API，只支持「企业级-共享」Key。参考图先传到 media/upload/binary 换 URL，"
              "再填 firstFrameUrl / lastFrameUrl：工作台按本幕参考图顺序，第 1 张当首帧、最后 1 张当尾帧。"
              "要纯文生视频就把 URL 换成 /text-to-video 并删掉两个 Frame 字段。"},

    {"key": "rh_h3_r2v", "name": "RunningHub · MiniMax-H3 全能参考（多参考生视频）", "item": {
        "name": "RunningHub · H3 全能参考", "kind": "video", "method": "POST",
        "url": "https://www.runninghub.cn/openapi/v2/minimax/hailuo-h3/multimodal-to-video",
        "auth": {"type": "bearer", "header": "Authorization", "key": ""},
        "body_tpl": '{\n  "prompt": "{{prompt}}",\n  "imageUrls": "{{images}}",\n  "resolution": "2K",\n  "duration": "{{duration}}",\n  "ratio": "{{ratio}}",\n  "aigc_watermark": false\n}',
        "image_mode": "upload_first",
        "upload": {"url": "https://www.runninghub.cn/openapi/v2/media/upload/binary",
                   "field": "file", "resp_path": "data.download_url", "id_prefix": ""},
        "mode": "async",
        "async": {"id_path": "taskId", "poll_url": "https://www.runninghub.cn/openapi/v2/query",
                  "poll_method": "POST", "status_path": "status",
                  "success": ["SUCCESS"], "fail": ["FAILED"], "interval": 6, "timeout": 1800},
        "result_path": "results[0].url", "result_type": "url", "timeout": 60},
     "note": "全能参考：图片最多 9 张（工作台每幕上限也是 9），另有 videoUrls 最多 3、audioUrls 最多 3，"
              "需要时在请求体里加数组字段即可。ratio 不想指定就写 adaptive。"},

    {"key": "rh_ref2va", "name": "RunningHub · H3 RH Enhanced 全能参考（refImage1-9）", "item": {
        "name": "RunningHub · H3 RH Enhanced 全能参考", "kind": "video", "method": "POST",
        "url": "https://www.runninghub.cn/openapi/v2/rhart-video/minimax-h3-rh-enhanced/ref2va",
        "auth": {"type": "bearer", "header": "Authorization", "key": ""},
        "body_tpl": '{"prompt": "{{prompt}}", "resolution": "768p", "duration": {{duration}}, "audioMode": "native", "imageUrls": "{{images}}"}',
        "image_mode": "upload_first",
        "upload": {"url": "https://www.runninghub.cn/openapi/v2/media/upload/binary",
                   "field": "file", "resp_path": "data.download_url", "id_prefix": ""},
        "mode": "async",
        "async": {"id_path": "taskId", "poll_url": "https://www.runninghub.cn/openapi/v2/query",
                  "poll_method": "POST", "status_path": "status",
                  "success": ["SUCCESS"], "fail": ["FAILED"], "interval": 8, "timeout": 2400},
        "result_path": "results[0].url", "result_type": "url", "timeout": 60},
     "note": "【模型 API · 只认企业级-共享 Key，按现金计费，会员免费时段不覆盖】"
              "参考图字段是 imageUrls 数组（不是 refImage1-9，那是画布接口的写法）；"
              "必有 resolution(480p/768p/1080p)、duration(4-15，数字不是字符串)、audioMode(native/lock_source/remix_source/reference_only)。"
              "错误码：1014=仅限企业级 Key；605=现金余额不足；416/812=余额不足。"
              "参考图必须是公网 http(s) URL —— 本模板用 upload_first 先传到平台再填，能用。"
              "想免费用请改用「rhTV 免费通道」（⚙ 设置 → 视频渲染后端 → 🆓 rhTV），那条走登录 JWT。"},

    {"key": "rh_h3_t2v", "name": "RunningHub · MiniMax-H3 文生视频（模型 API）", "item": {
        "name": "RunningHub · H3 文生视频", "kind": "video", "method": "POST",
        "url": "https://www.runninghub.cn/openapi/v2/minimax/hailuo-h3/text-to-video",
        "auth": {"type": "bearer", "header": "Authorization", "key": ""},
        "body_tpl": '{\n  "prompt": "{{prompt}}",\n  "resolution": "768P",\n  "duration": "{{duration}}",\n  "ratio": "{{ratio}}",\n  "aigc_watermark": false\n}',
        "mode": "async",
        "async": {"id_path": "taskId", "poll_url": "https://www.runninghub.cn/openapi/v2/query",
                  "poll_method": "POST", "status_path": "status",
                  "success": ["SUCCESS"], "fail": ["FAILED"], "interval": 6, "timeout": 1800},
        "result_path": "results[0].url", "result_type": "url",
        "image_mode": "b64", "timeout": 60},
     "note": "模型 API，只支持「企业级-共享」Key。ratio 用 {{ratio}} 自动取 16:9 / 9:16 / 1:1。"},

    {"key": "rh_create", "name": "RunningHub · 工作流 create（旧版 apiKey）", "item": {
        "name": "RunningHub · 工作流", "kind": "video", "method": "POST",
        "url": "https://www.runninghub.cn/task/openapi/create",
        "auth": {"type": "none"},
        "body_tpl": '{\n  "apiKey": "{{key}}",\n  "workflowId": "把工作流ID填这里",\n  "nodeInfoList": [\n    {"nodeId": "138", "fieldName": "text", "fieldValue": "{{prompt}}"}\n  ]\n}',
        "mode": "async",
        "async": {"id_path": "data.taskId", "poll_url": "https://www.runninghub.cn/task/openapi/status",
                  "poll_method": "POST", "status_path": "data",
                  "success": ["SUCCESS"], "fail": ["FAILED"], "interval": 5, "timeout": 1800},
        "result_req": {"url": "https://www.runninghub.cn/task/openapi/outputs",
                       "method": "POST", "body_tpl": '{"apiKey": "{{key}}", "taskId": "{{task_id}}"}'},
        "result_path": "data[0].fileUrl", "image_mode": "b64", "timeout": 60},
     "note": "apiKey 用 {{key}} 自动填（把 Key 填在「端点与鉴权」里，鉴权方式选无鉴权即可）。"
              "workflowId 从 https://www.runninghub.cn/#/workflow/<ID> 取；工作流必须在网页端跑通过至少一次。"},

    {"key": "rh_video", "name": "RunningHub · 工作流任务", "item": {
        "name": "RunningHub 视频", "kind": "video", "method": "POST",
        "url": "https://www.runninghub.cn/task/openapi/create",
        "auth": {"type": "bearer", "header": "X-Api-Key", "key": ""},
        "body_tpl": '{\n  "workflowId": "{{model}}",\n  "nodeInfoList": []\n}',
        "mode": "async",
        "async": {"id_path": "data.taskId", "poll_url": "https://www.runninghub.cn/task/openapi/outputs",
                  "status_path": "code", "success": ["0"], "interval": 4, "timeout": 900},
        "result_path": "data[0].fileUrl", "image_mode": "url"}},
]

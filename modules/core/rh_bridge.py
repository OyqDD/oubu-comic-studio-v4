# -*- coding: utf-8 -*-
"""RunningHub 云端渲染适配层

把「本地 ComfyUI HTTP 协议」翻译成「RunningHub 任务 API」，让工作台的渲染管线
在不改一行渲染代码的前提下跑在 RunningHub 云端。

为什么走"本地回环代理"这条路：
    渲染管线编译在 ui/layout.pyc 里，它把后端地址硬编码成
        http://127.0.0.1:<port>/prompt
        http://127.0.0.1:<port>/history/<prompt_id>
        http://127.0.0.1:<port>/view?filename=...
    上传走 core.comfy_api 的 http://127.0.0.1:<port>/upload/image。
    于是这里起一个回环 HTTP 服务，把这四个端点翻译成 RunningHub 的
    upload / create / status+outputs / 结果下载 —— 换端口即换后端，管线零改动。

端点覆盖（管线实际用到的全部）：
    POST /upload/image       → POST /task/openapi/upload      （顺手缓存，避免重复上传）
    POST /prompt             → POST /task/openapi/create      （整份 workflow 直传，无需 nodeInfoList）
    GET  /history/<taskId>   → POST /task/openapi/status + /outputs
    GET  /view?...           → 下载 RunningHub 的结果文件
    GET  /system_stats       → 伪造成 Linux 云端实例（工作台「测试连接」显示云端）
    POST /queue, /interrupt  → /task/openapi/cancel

注意：RunningHub 云端必须能跑这套工作流（H3 的节点与模型要在平台上存在）。
      缺节点/缺模型时它会在 create 阶段直接报错，错误原样抛回工作台日志。
"""
from __future__ import annotations

import email.parser
import email.policy
import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import requests

DEFAULT_BASE = "https://www.runninghub.cn"

# 管线认的输出节点号（_pick_output_video 里的候选顺序）
OUTPUT_NODES = ("285", "168", "203")
IMAGE_FIELDS = ("image", "image2", "video", "file", "filename")


class RHError(Exception):
    """RunningHub 返回的业务错误（带可读中文原因）"""


def _cache_dir():
    d = os.path.join(tempfile.gettempdir(), "oubu_rh")
    os.makedirs(d, exist_ok=True)
    return d


class RunningHubClient:
    """RunningHub OpenAPI 的最小封装。所有方法失败都抛 RHError。"""

    def __init__(self, api_key, base=DEFAULT_BASE, workflow_id="", instance="", timeout=90):
        self.api_key = (api_key or "").strip()
        self.base = (base or DEFAULT_BASE).strip().rstrip("/")
        self.workflow_id = (workflow_id or "").strip()
        self.instance = (instance or "").strip()
        self.timeout = timeout
        self.host = urlparse(self.base).netloc or "www.runninghub.cn"

    # ---------- 基础 ----------
    def _headers(self):
        # RunningHub 文档要求 Host 精确填写，缺了会 403
        return {"Host": self.host, "Content-Type": "application/json"}

    def _call(self, path, body, timeout=None):
        if not self.api_key:
            raise RHError("未填 RunningHub API Key（设置 → 云端渲染）")
        url = self.base + path
        try:
            r = requests.post(url, json=body, headers=self._headers(),
                              timeout=timeout or self.timeout)
        except Exception as e:
            raise RHError("连不上 %s：%s" % (self.host, e))
        if r.status_code != 200:
            raise RHError("%s 返回 HTTP %s：%s" % (path, r.status_code, (r.text or "")[:200]))
        try:
            d = r.json()
        except Exception:
            raise RHError("%s 返回的不是 JSON：%s" % (path, (r.text or "")[:200]))
        code = d.get("code")
        if code not in (0, "0", None):
            msg = str(d.get("msg") or d.get("message") or "")[:300]
            hint = ""
            if "workflow" in msg.lower() and "id" in msg.lower():
                hint = "（在设置里填一个该账号下已保存的工作流 ID）"
            raise RHError("RunningHub 错误 %s：%s%s" % (code, msg, hint))
        return d.get("data")

    # ---------- 业务 ----------
    def upload(self, filename, data):
        """上传一张图/一个视频，返回 RunningHub 的文件名（api/xxx.png）"""
        if not self.api_key:
            raise RHError("未填 RunningHub API Key（设置 → 云端渲染）")
        url = self.base + "/task/openapi/upload"
        files = {"file": (filename, data)}
        form = {"apiKey": self.api_key, "fileType": "input"}
        try:
            r = requests.post(url, headers={"Host": self.host}, data=form,
                              files=files, timeout=180)
        except Exception as e:
            raise RHError("上传失败（网络）：%s" % e)
        if r.status_code != 200:
            raise RHError("上传返回 HTTP %s：%s" % (r.status_code, (r.text or "")[:200]))
        try:
            d = r.json()
        except Exception:
            raise RHError("上传返回的不是 JSON：%s" % (r.text or "")[:200])
        if d.get("code") not in (0, "0", None):
            raise RHError("上传被拒：%s %s" % (d.get("code"), (d.get("msg") or "")[:200]))
        name = (d.get("data") or {}).get("fileName")
        if not name:
            raise RHError("上传成功但没有返回 fileName")
        return name

    def create(self, workflow, workflow_id=None):
        """提交任务。workflow 是完整工作流 dict；给了 workflow 时平台忽略 workflowId。"""
        body = {"apiKey": self.api_key, "addMetadata": False}
        wid = (workflow_id if workflow_id is not None else self.workflow_id or "").strip()
        if wid:
            body["workflowId"] = wid
        if workflow:
            body["workflow"] = json.dumps(workflow, ensure_ascii=False)
        if self.instance:
            body["instanceType"] = self.instance
        data = self._call("/task/openapi/create", body)
        task_id = ""
        if isinstance(data, dict):
            task_id = str(data.get("taskId") or data.get("taskID") or "")
        if not task_id:
            raise RHError("提交成功但没有返回 taskId：%s" % str(data)[:200])
        return task_id

    def status(self, task_id):
        d = self._call("/task/openapi/status", {"apiKey": self.api_key, "taskId": task_id})
        if isinstance(d, dict):
            return str(d.get("status") or d.get("taskStatus") or "RUNNING").upper()
        return str(d or "").strip().upper()

    def outputs(self, task_id):
        d = self._call("/task/openapi/outputs", {"apiKey": self.api_key, "taskId": task_id})
        if isinstance(d, dict):
            for k in ("results", "outputs", "files"):
                if isinstance(d.get(k), list):
                    return d[k]
            return []
        return d if isinstance(d, list) else []

    def cancel(self, task_id):
        try:
            return self._call("/task/openapi/cancel",
                              {"apiKey": self.api_key, "taskId": task_id})
        except Exception:
            return None


class RHProxy:
    """回环 ComfyUI 协议代理。start() 后拿 .port 传给渲染管线。"""

    def __init__(self, cfg, log=None):
        cfg = cfg or {}
        self.client = RunningHubClient(cfg.get("api_key"), cfg.get("base") or DEFAULT_BASE,
                                       cfg.get("workflow_id"), cfg.get("instance"))
        self.poll = max(1, int(cfg.get("poll") or 3))
        self.sig = (self.client.api_key, self.client.base, self.client.instance,
                    self.client.workflow_id)
        self.cache = _cache_dir()
        self.uploads = {}          # 本地文件名 -> 本地实际路径
        self.rh_names = {}         # 本地文件名 -> RunningHub 文件名
        self.upload_hash = {}      # 内容 sha1 -> RunningHub 文件名
        self.tasks = {}            # taskId -> dict(state, files, err)
        self.files = {}            # 结果文件名 -> 本地路径
        self.lock = threading.Lock()
        self.httpd = None
        self.port = 0
        self.thread = None
        self.last_error = ""
        self.fatal = ""            # 一旦置位，后续请求全部拒绝，让渲染快速失败
        self.log = log or (lambda m: None)

    # ---------- 生命周期 ----------
    def start(self):
        proxy = self

        class Handler(_RHHandler):
            pass

        Handler.proxy = proxy
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.2}, daemon=True)
        self.thread.start()
        self.log("☁️ RunningHub 代理已启动：127.0.0.1:%d → %s" % (self.port, self.client.base))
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
        return bool(self.httpd and self.thread and self.thread.is_alive())

    def cancel_all(self):
        ids = [t for t, v in list(self.tasks.items()) if v.get("state") == "RUNNING"]
        for t in ids:
            self.client.cancel(t)
        return ids

    # ---------- 上传 ----------
    def remember_upload(self, name, data):
        """管线把图推给"ComfyUI"，这里存本地一份并转投 RunningHub"""
        path = os.path.join(self.cache, os.path.basename(name or "upload.bin"))
        with open(path, "wb") as f:
            f.write(data)
        with self.lock:
            self.uploads[os.path.basename(path)] = path
            self.uploads[name] = path
        self.ensure_rh(name, data)
        return name

    def ensure_rh(self, name, data=None):
        """拿本地名换 RunningHub 文件名；同名或同内容只上传一次"""
        with self.lock:
            hit = self.rh_names.get(name)
        if hit:
            return hit
        if data is None:
            p = self.uploads.get(name)
            if not p or not os.path.isfile(p):
                return ""
            with open(p, "rb") as f:
                data = f.read()
        sha = hashlib.sha1(data).hexdigest()
        with self.lock:
            hit = self.upload_hash.get(sha)
        if not hit:
            hit = self.client.upload(os.path.basename(name) or "image.png", data)
            with self.lock:
                self.upload_hash[sha] = hit
        with self.lock:
            self.rh_names[name] = hit
            self.rh_names[os.path.basename(name)] = hit
        return hit

    def _resolve_local(self, name):
        """没经过代理上传的名字（比如直接写了 ComfyUI input 里的文件名）就从磁盘找"""
        if not name:
            return ""
        p = self.uploads.get(name)
        if p and os.path.isfile(p):
            return p
        base = os.path.basename(name)
        cands = [os.path.join(self.cache, base)]
        try:
            from core import comfy_api as ca
            out = ca.get_comfy_output_dir() or ""
            if out:
                root = os.path.dirname(out)          # .../ComfyUI
                cands += [os.path.join(root, "input", base),
                          os.path.join(out, base)]
        except Exception:
            pass
        for c in cands:
            if os.path.isfile(c):
                return c
        return ""

    # ---------- 提交 ----------
    def submit(self, workflow):
        wf = json.loads(json.dumps(workflow))       # 深拷贝，别改管线的对象
        missing = []
        for nid, node in wf.items():
            if not isinstance(node, dict):
                continue
            ins = node.get("inputs")
            if not isinstance(ins, dict):
                continue
            for fld in IMAGE_FIELDS:
                v = ins.get(fld)
                if not isinstance(v, str) or not v:
                    continue
                if v.startswith("http") or "/" in v and v.startswith("api/"):
                    continue                        # 已是平台文件名或外链
                rh = self.ensure_rh(v)
                if not rh:
                    p = self._resolve_local(v)
                    if p:
                        with open(p, "rb") as f:
                            rh = self.ensure_rh(os.path.basename(p), f.read())
                if rh:
                    ins[fld] = rh
                else:
                    missing.append("%s.%s=%s" % (nid, fld, v))
        if missing:
            self.log("⚠️ 以下参考图找不到本地文件，按原名提交：%s" % "；".join(missing[:4]))
        task_id = self.client.create(wf)
        with self.lock:
            self.tasks[task_id] = {"state": "RUNNING", "t": time.time(), "files": [], "err": ""}
        return task_id

    # ---------- 轮询 ----------
    def history(self, task_id):
        with self.lock:
            rec = self.tasks.get(task_id)
        if rec is None:
            rec = {"state": "RUNNING", "t": time.time(), "files": [], "err": ""}
            with self.lock:
                self.tasks[task_id] = rec
        if rec["state"] == "DONE":
            return self._history_payload(task_id, rec)
        if rec["state"] == "FAILED":
            return {}
        try:
            st = self.client.status(task_id)
        except RHError as e:
            self.last_error = str(e)
            return {}
        if st in ("QUEUED", "RUNNING", "CREATED", "PENDING", "PROCESSING", ""):
            return {}
        if st in ("FAILED", "FAIL", "ERROR", "CANCELED", "CANCELLED"):
            rec["state"] = "FAILED"
            rec["err"] = "RunningHub 任务失败（%s）" % st
            self.last_error = rec["err"]
            self.fatal = rec["err"]
            return {}
        # SUCCESS
        try:
            outs = self.client.outputs(task_id)
        except RHError as e:
            rec["state"] = "FAILED"
            rec["err"] = str(e)
            self.last_error = str(e)
            self.fatal = str(e)
            return {}
        files = self._download(outs, task_id)
        if not files:
            rec["state"] = "FAILED"
            rec["err"] = "RunningHub 成功但没有可下载的产物"
            self.last_error = rec["err"]
            self.fatal = rec["err"]
            return {}
        rec["state"] = "DONE"
        rec["files"] = files
        return self._history_payload(task_id, rec)

    def _download(self, outs, task_id):
        got = []
        for i, o in enumerate(outs or []):
            if not isinstance(o, dict):
                continue
            url = o.get("fileUrl") or o.get("file_url") or o.get("url") or ""
            if not url:
                continue
            ftype = str(o.get("fileType") or o.get("file_type") or "").lower()
            ext = ftype if ftype in ("mp4", "webm", "mov", "gif", "png", "jpg", "jpeg", "webp") else ""
            if not ext:
                ext = os.path.splitext(url.split("?")[0])[1].lstrip(".").lower() or "mp4"
            name = "rh_%s_%d.%s" % (task_id, i, ext)
            path = os.path.join(self.cache, name)
            if not os.path.isfile(path) or os.path.getsize(path) < 1024:
                try:
                    r = requests.get(url, timeout=600, stream=True)
                    if r.status_code != 200:
                        raise RHError("下载结果失败 HTTP %s" % r.status_code)
                    with open(path, "wb") as f:
                        for chunk in r.iter_content(262144):
                            if chunk:
                                f.write(chunk)
                except Exception as e:
                    self.log("⚠️ 下载 RunningHub 产物失败：%s" % e)
                    continue
            with self.lock:
                self.files[name] = path
            got.append({"filename": name, "nodeId": str(o.get("nodeId") or ""),
                        "kind": "video" if ext in ("mp4", "webm", "mov") else "image"})
        return got

    def _history_payload(self, task_id, rec):
        outputs = {}
        for item in rec.get("files") or []:
            nid = item.get("nodeId") or ""
            key = "videos" if item["kind"] == "video" else "images"
            ent = {"filename": item["filename"], "subfolder": "", "type": "output"}
            if nid:
                outputs.setdefault(nid, {}).setdefault(key, []).append(ent)
            # 节点号对不上管线候选（285/168/203）时，额外挂一份到 168
            if nid not in OUTPUT_NODES:
                outputs.setdefault("168", {}).setdefault(key, []).append(ent)
        return {task_id: {"status": {"status_str": "success", "completed": True, "messages": []},
                          "outputs": outputs}}

    def view_bytes(self, filename):
        with self.lock:
            p = self.files.get(os.path.basename(filename or ""))
        if p and os.path.isfile(p):
            with open(p, "rb") as f:
                return f.read()
        return None


class _RHHandler(BaseHTTPRequestHandler):
    proxy: RHProxy = None
    server_version = "oubu-rh/1.0"
    label = "RunningHub"        # 子类可换成别的通道名（rhTV 等），只影响日志与错误文案

    def log_message(self, *a):
        pass

    # ---------- 工具 ----------
    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        return self.rfile.read(n) if n else b""

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _guard(self):
        if self.proxy.fatal:
            return False
        return True

    # ---------- 路由 ----------
    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        if p == "/system_stats":
            return self._send(200, {
                "system": {"os": "linux", "comfyui_version": "runninghub-cloud",
                           "pytorch_version": "", "python_version": "",
                           "ram_total": 0, "ram_free": 0},
                "devices": [{"name": self.label + " 云端 GPU", "type": "cuda",
                             "vram_total": 0, "vram_free": 0}]})
        if p.startswith("/history/"):
            if not self._guard():
                return self._send(500, self.label + ": " + self.proxy.fatal)
            pid = p[len("/history/"):]
            try:
                return self._send(200, self.proxy.history(pid))
            except Exception as e:
                self.proxy.last_error = str(e)
                return self._send(200, {})
        if p == "/view":
            q = parse_qs(u.query)
            fn = (q.get("filename") or [""])[0]
            raw = self.proxy.view_bytes(fn)
            if raw is None:
                return self._send(404, {"error": "no such file", "filename": fn})
            ext = os.path.splitext(fn)[1].lower()
            ctype = {".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
                     ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                     ".webp": "image/webp", ".gif": "image/gif"}.get(ext, "application/octet-stream")
            return self._send(200, raw, ctype)
        if p == "/queue":
            return self._send(200, {"queue_running": [], "queue_pending": []})
        if p in ("/object_info", "/object_info/"):
            return self._send(200, {})
        if p == "/":
            return self._send(200, {"backend": self.label, "port": self.proxy.port})
        return self._send(404, {"error": "not found", "path": p})

    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        raw = self._body()
        if p == "/upload/image":
            try:
                fields = _parse_multipart(self.headers.get("Content-Type", ""), raw)
                item = fields.get("image") or fields.get("file") or next(iter(fields.values()), None)
                if not item:
                    return self._send(400, {"error": "没有收到文件字段"})
                fname, data = item
                fname = fname or (fields.get("filename") or ("upload_%d.png" % int(time.time())))
                self.proxy.remember_upload(fname, data)
                base = os.path.basename(fname)
                return self._send(200, {"name": base, "subfolder": "", "type": "input"})
            except RHError as e:
                self.proxy.last_error = str(e)
                return self._send(500, {"error": str(e)})
            except Exception as e:
                return self._send(500, {"error": "上传处理失败：%s" % e})
        if p == "/prompt":
            if not self._guard():
                return self._send(500, self.label + ": " + self.proxy.fatal)
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                return self._send(400, {"error": "body 不是 JSON"})
            wf = body.get("prompt") if isinstance(body, dict) else None
            if not isinstance(wf, dict) or not wf:
                return self._send(200, {"node_errors": {"_": {"class_type": "Input",
                                                              "errors": [{"message": "空工作流"}]}}})
            try:
                tid = self.proxy.submit(wf)
            except RHError as e:
                msg = str(e)
                self.proxy.last_error = msg
                self.proxy.log("❌ %s 拒绝任务：%s" % (self.label, msg))
                return self._send(200, {"node_errors": {self.label: {
                    "class_type": self.label, "errors": [{"message": msg}]}}})
            except Exception as e:
                self.proxy.last_error = str(e)
                return self._send(500, self.label + " 提交失败：%s" % e)
            self.proxy.log("☁️ 已提交 %s 任务 %s" % (self.label, tid))
            return self._send(200, {"prompt_id": tid, "number": 1, "node_errors": {}})
        if p == "/interrupt":
            ids = self.proxy.cancel_all()
            return self._send(200, {"ok": True, "canceled": ids})
        if p == "/queue":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            if body.get("clear"):
                self.proxy.cancel_all()
            return self._send(200, {})
        return self._send(404, {"error": "not found", "path": p})


def _parse_multipart(ctype, body):
    """返回 {字段名: (文件名, bytes)}"""
    if "boundary=" not in (ctype or ""):
        return {}
    head = ("Content-Type: " + ctype + "\r\nMIME-Version: 1.0\r\n\r\n").encode("utf-8", "replace")
    msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(head + body)
    out = {}
    if not msg.is_multipart():
        return out
    for part in msg.iter_parts():
        try:
            name = part.get_param("name", header="content-disposition")
            fname = part.get_filename()
            data = part.get_payload(decode=True) or b""
        except Exception:
            continue
        if name:
            out[name] = (fname, data)
    return out


# ---------- 单例 ----------
_PROXY = None
_LOCK = threading.Lock()


def shared(cfg, log=None):
    """同一份配置复用同一个代理；配置变了就重建。"""
    global _PROXY
    c = RunningHubClient((cfg or {}).get("api_key"), (cfg or {}).get("base") or DEFAULT_BASE,
                         (cfg or {}).get("workflow_id"), (cfg or {}).get("instance"))
    sig = (c.api_key, c.base, c.instance, c.workflow_id)
    with _LOCK:
        if _PROXY and _PROXY.sig == sig and _PROXY.alive():
            if log:
                _PROXY.log = log
            return _PROXY
        if _PROXY:
            _PROXY.stop()
        _PROXY = RHProxy(cfg, log=log).start()
        return _PROXY


def current():
    return _PROXY


def cancel_all():
    p = current()
    return p.cancel_all() if p else []


def test_connection(cfg):
    """设置面板的「测试连接」：真传一张 1x1 PNG，验证 Key / 网络 / 上传三件事"""
    c = RunningHubClient((cfg or {}).get("api_key"), (cfg or {}).get("base") or DEFAULT_BASE,
                         (cfg or {}).get("workflow_id"), (cfg or {}).get("instance"))
    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
        "890000000a49444154789c6360000002000100ffffff03385db90000000049454e44ae426082")
    t0 = time.time()
    try:
        name = c.upload("oubu_probe.png", png)
    except RHError as e:
        return {"ok": False, "msg": str(e)}
    extra = ""
    if c.workflow_id:
        extra = " · 工作流 ID 已填（%s）" % c.workflow_id
    else:
        extra = " · 未填工作流 ID（整份 workflow 直传模式）"
    return {"ok": True, "msg": "Key 与上传都正常（%.1fs，测试文件 %s）%s"
                               % (time.time() - t0, name, extra)}

# -*- coding: utf-8 -*-
"""RunningHub rhTV 画布通道 —— 免费时段出片（登录 JWT，不扣现金不扣 R 币）

和 rh_bridge.py 同一套思路：起一个回环 HTTP 服务，把 ComfyUI 的四个端点翻译成
rhTV 画布的私有接口；工作台只把 comfy_port 换成代理端口，渲染代码零改动。

rhTV 链路（每个请求都要登录态 JWT，不是 32 位 API Key）：

    1. POST /api/storage/getCredentials {scene:"canvas"}     → COS 临时凭证（8 小时）
    2. PUT  https://<bucket>.cos.accelerate.myqcloud.com/<identify>/uploads/<日期>/<毫秒>-<名>
       （SigV4 签名，Key 必须带 identify 前缀，必须走 accelerate 域，普通地域域会 403）
       → 公开地址 https://<cdnDomain>/<identify>/uploads/...
    3. POST /canvas/task/run     画布快照（在画布上新建一个视频节点）→ taskId
    4. POST /canvas/task/batchStatus {taskIds, includeResults:true} → plans[].outputs[].url

与另外两条通道的区别：

    | 通道          | 鉴权          | 计费         | 参考图字段        |
    |---------------|---------------|--------------|-------------------|
    | rhTV 画布(本文件) | 登录 JWT      | 平台内，免费时段 ¥0 | refImage1..9      |
    | 模型 API      | 企业级 Key    | 现金         | imageUrls 数组    |
    | 工作流 API    | 消费级 Key    | R 币         | nodeInfoList      |

已知副作用：每次渲染会在画布上多出一个视频节点卡片（与手动生成一样），
可在网页上随手删；整集 40 幕会多 40 个，不删也只影响画布整洁。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import re
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from urllib.parse import urlparse

import requests

from . import rh_bridge as rb

DEFAULT_BASE = "https://www.runninghub.cn"
MODEL_CODE = "multimodal-video-rhart-video-minimax-h3-rh-enhanced-ref2va-app"
COS_HOST_TPL = "%s.cos.accelerate.myqcloud.com"


class RhTvError(rb.RHError):
    """rhTV 通道的业务错误（带可读中文原因）

    继承 rh_bridge.RHError，好让复用的 _RHHandler 直接按 RHError 捕获。
    """


def _cache_dir():
    d = os.path.join(tempfile.gettempdir(), "oubu_rhtv")
    os.makedirs(d, exist_ok=True)
    return d


def _ratio_of(aspect):
    """'16:9 (Widescreen)' → '16:9'；认不出就回 16:9"""
    m = re.search(r"(\d+)\s*[:：]\s*(\d+)", str(aspect or ""))
    return "%s:%s" % (m.group(1), m.group(2)) if m else "16:9"


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


class RhTvClient:
    """rhTV 画布接口客户端"""

    def __init__(self, jwt, canvas_id, base=DEFAULT_BASE, resolution="768p", timeout=120,
                 cos_base=""):
        self.jwt = (jwt or "").strip()
        self.canvas_id = str(canvas_id or "").strip()
        self.base = (base or DEFAULT_BASE).rstrip("/")
        self.resolution = (resolution or "768p").lower()
        self.timeout = timeout
        self.cos_base = (cos_base or "").rstrip("/")   # 只在自测时指向假 COS
        self._cred = None
        self._cred_at = 0.0
        self._lock = threading.Lock()

    # ---------- 基础请求 ----------
    def _headers(self, json_body=True):
        h = {
            "Authorization": "Bearer " + self.jwt,
            "user-language": "zh_CN",
            "version": "1.0.0",
            "x-rh-lang": "zh",
        }
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def _post(self, path, body, retries=2):
        url = self.base + path
        last = ""
        for i in range(retries + 1):
            try:
                r = requests.post(url, headers=self._headers(), json=body, timeout=self.timeout)
            except Exception as e:
                last = "%s: %s" % (type(e).__name__, e)
                if i < retries:
                    time.sleep(3)
                    continue
                raise RhTvError("请求 %s 失败：%s" % (path, last))
            if r.status_code in (401, 403):
                raise RhTvError("登录态被拒（HTTP %s）：Rh-Accesstoken 过期或无效，去 rhTV 网页重抓 Cookie 更新"
                                % r.status_code)
            if r.status_code >= 500 and i < retries:
                last = "HTTP %s" % r.status_code
                time.sleep(5)
                continue
            try:
                j = r.json()
            except Exception:
                raise RhTvError("HTTP %s 返回的不是 JSON：%s" % (r.status_code, (r.text or "")[:200]))
            code = j.get("code")
            if code not in (0, None):
                raise RhTvError("%s 返回 code=%s %s" % (path, code, j.get("msg") or j.get("message") or ""))
            return j
        raise RhTvError("请求 %s 反复失败：%s" % (path, last))

    # ---------- 1. COS 临时凭证 ----------
    def credentials(self, force=False):
        with self._lock:
            if not force and self._cred and time.time() - self._cred_at < 7 * 3600:
                return self._cred
        j = self._post("/api/storage/getCredentials", {"scene": "canvas"})
        d = j.get("data") or {}
        if not d.get("accessKey") or not d.get("bucket"):
            raise RhTvError("拿存储凭证失败（登录态可能过期）：%s" % json.dumps(j, ensure_ascii=False)[:220])
        with self._lock:
            self._cred = d
            self._cred_at = time.time()
        return d

    # ---------- 2. SigV4 上传到 COS ----------
    def upload(self, filename, data):
        c = self.credentials()
        now = datetime.now(timezone.utc)
        datestamp = now.strftime("%Y%m%d")
        amzdate = now.strftime("%Y%m%dT%H%M%SZ")
        day = now.strftime("%Y-%m-%d")
        safe = re.sub(r"[^a-zA-Z0-9._-]", "_", os.path.basename(filename or "img.png"))[-60:] or "img.png"
        key = "%s/uploads/%s/%d-%s" % (c.get("identify") or "", day, int(time.time() * 1000), safe)
        host = COS_HOST_TPL % c["bucket"]
        put_url = "https://" + host + "/" + key
        if self.cos_base:
            host = urlparse(self.cos_base).netloc or host
            put_url = self.cos_base + "/" + key
        ph = hashlib.sha256(data).hexdigest()
        signed = "host;x-amz-content-sha256;x-amz-date;x-amz-security-token"
        canonical = "\n".join([
            "PUT", "/" + key, "",
            "host:" + host,
            "x-amz-content-sha256:" + ph,
            "x-amz-date:" + amzdate,
            "x-amz-security-token:" + c["sessionToken"],
            "", signed, ph,
        ])
        scope = "%s/%s/s3/aws4_request" % (datestamp, c.get("region") or "ap-beijing")
        sts = "\n".join([
            "AWS4-HMAC-SHA256", amzdate, scope,
            hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        ])
        k = ("AWS4" + c["secretKey"]).encode("utf-8")
        k = _hmac(k, datestamp)
        k = _hmac(k, c.get("region") or "ap-beijing")
        k = _hmac(k, "s3")
        k = _hmac(k, "aws4_request")
        sig = hmac.new(k, sts.encode("utf-8"), hashlib.sha256).hexdigest()
        auth = ("AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s"
                % (c["accessKey"], scope, signed, sig))
        ext = (os.path.splitext(safe)[1] or ".png").lstrip(".").lower()
        ctype = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}.get(ext, "image/png")
        r = requests.put(put_url, data=data, timeout=300, headers={
            "Host": host,
            "Authorization": auth,
            "x-amz-content-sha256": ph,
            "x-amz-date": amzdate,
            "x-amz-security-token": c["sessionToken"],
            "Content-Type": ctype,
        })
        if r.status_code not in (200, 201, 204):
            raise RhTvError("COS 上传失败 HTTP %s：%s" % (r.status_code, (r.text or "")[:200]))
        cdn = (c.get("cdnDomain") or "rh-canvas-files.xiaoyaoyou.com").rstrip("/")
        if not cdn.startswith("http"):
            cdn = "https://" + cdn
        return "%s/%s" % (cdn, key)

    # ---------- 3. 提交画布任务 ----------
    def run(self, prompt, ref_urls=None, seconds=5, ratio="16:9"):
        prompt = str(prompt or "").strip()
        if not prompt:
            raise RhTvError("提示词为空")
        if not self.canvas_id.isdigit():
            raise RhTvError("画布 ID 必须是纯数字（rhTV 画布地址栏 /canvas/<这串数字>）")
        try:
            secs = int(seconds)
        except Exception:
            secs = 5
        if not 4 <= secs <= 15:
            secs = 5
        refs = [u for u in (ref_urls or []) if isinstance(u, str) and u.startswith("http")][:9]

        ts = int(time.time() * 1000)
        vid = "node_%d_obb%d" % (ts, random.randint(0, 999999))
        img_ids = ["node_%d_obbs%d" % (ts + i + 1, i) for i in range(len(refs))]

        params = {
            "prompt": prompt, "text": prompt,
            "aspectRatio": ratio, "resolution": self.resolution,
            "duration": str(secs), "audioMode": "native",
        }
        for i, u in enumerate(refs):
            params["refImage%d" % (i + 1)] = u

        nodes = []
        for i, nid in enumerate(img_ids):
            nodes.append({
                "id": nid, "type": "rh-image",
                "position": {"x": 1175, "y": 500 + i * 300},
                "data": {"label": "参考图%d" % (i + 1), "title": "参考图%d" % (i + 1),
                         "status": "idle", "width": 480, "height": 270,
                         "sourceObjects": [refs[i]], "aspectRatio": ratio,
                         "subType": "text-image", "addNewGroup": True},
                "style": {"width": 480, "height": 270}, "selectable": True, "hidden": False,
            })
        nodes.append({
            "id": vid, "type": "rh-video",
            "position": {"x": 2388, "y": 844},
            "data": {"label": "视频", "title": "视频", "status": "idle",
                     "width": 360, "height": 201, "prompt": prompt, "params": params,
                     "modelCode": MODEL_CODE, "generateNum": 1, "subType": "multimodal-video",
                     "maxConnect": {"image": None, "text": None, "video": None},
                     "addNewGroup": True},
            "style": {"height": 201, "width": 360}, "selectable": True, "hidden": False,
        })
        body = {
            "canvasId": self.canvas_id, "targetType": "NODE", "targetId": vid,
            "canvas": {"nodes": nodes,
                       "edges": [{"source": nid, "target": vid} for nid in img_ids]},
            "name": "OBB-" + datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        j = self._post("/canvas/task/run", body)
        tid = ((j.get("data") or {}).get("taskId")) or ""
        if not tid:
            raise RhTvError("task/run 没返回 taskId：%s" % json.dumps(j, ensure_ascii=False)[:260])
        return str(tid)

    # ---------- 4. 查询 ----------
    def status(self, task_id):
        """返回 ('QUEUED'|'RUNNING'|'SUCCESS'|'FAILED', url, err)"""
        j = self._post("/canvas/task/batchStatus",
                       {"taskIds": [str(task_id)], "includeResults": True})
        tasks = ((j.get("data") or {}).get("tasks") or [])
        t = tasks[0] if tasks else {}
        st = str(t.get("status") or "").upper()
        if "FAIL" in st or "CANCEL" in st:
            return "FAILED", "", ("%s（taskId %s）" % (t.get("errorMessage") or st, task_id))
        outs = []
        for plan in (t.get("plans") or []):
            for o in ((plan or {}).get("outputs") or []):
                if isinstance(o, dict) and o.get("url") and o.get("success") is not False:
                    outs.append(o)
        vids = [o for o in outs
                if o.get("outputType") == "mp4" or o.get("mediaCategory") == "video"]
        pick = (vids or outs)
        if pick:
            return "SUCCESS", pick[0]["url"], ""
        if "SUCCESS" in st:
            return "FAILED", "", "任务成功但没拿到产物：%s" % json.dumps(t, ensure_ascii=False)[:260]
        return ("QUEUED" if ("QUEUE" in st or "PEND" in st or not st) else "RUNNING"), "", ""


class RhTvProxy:
    """回环代理：伪装成 ComfyUI，把四个端点翻译成 rhTV 画布接口"""

    def __init__(self, cfg, log=None):
        self.cfg = dict(cfg or {})
        self.log = log or (lambda m: None)
        self.client = RhTvClient(
            jwt=self.cfg.get("jwt") or "",
            canvas_id=self.cfg.get("canvas_id") or "",
            base=self.cfg.get("base") or DEFAULT_BASE,
            resolution=self.cfg.get("resolution") or "768p",
            cos_base=self.cfg.get("cos_base") or "",
        )
        self.cache = _cache_dir()
        self.files = {}
        self.tasks = {}
        self.uploads = {}
        self.lock = threading.Lock()
        self.last_error = ""
        self.fatal = ""
        self.httpd = None
        self.port = 0

    # ---------- 生命周期 ----------
    def start(self):
        if self.httpd:
            return self.port
        proxy = self

        class Handler(rb._RHHandler):
            label = "rhTV"
        Handler.proxy = proxy      # 基类用类属性 proxy 引用后端（类体内同名赋值会遮蔽外层变量）

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.log("rhTV 代理已启动 127.0.0.1:%d（画布 %s）" % (self.port, self.client.canvas_id))
        return self.port

    def stop(self):
        if self.httpd:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
            self.httpd = None

    def alive(self):
        return bool(self.httpd)

    def cancel_all(self):
        # rhTV 没有公开的取消接口；只能停止本地轮询
        ids = [k for k, v in self.tasks.items() if v.get("state") in ("RUNNING", "QUEUED")]
        for k in ids:
            self.tasks[k]["state"] = "FAILED"
            self.tasks[k]["err"] = "用户中断（画布任务可能仍在跑）"
        return ids

    # ---------- 上传缓存 ----------
    def remember_upload(self, name, data):
        name = os.path.basename(name or "")
        if not name or not data:
            return name
        with self.lock:
            self.uploads[name] = data
        return name

    def _resolve_local(self, name):
        """按文件名找本地文件：先看缓存目录，再看剧集 assets 目录"""
        name = os.path.basename(name or "")
        if not name:
            return None
        cands = [os.path.join(self.cache, name)]
        try:
            root = (self.cfg.get("root") or "").strip()
            if root:
                cands.append(os.path.join(root, "assets", name))
        except Exception:
            pass
        for p in cands:
            if p and os.path.isfile(p):
                return p
        return None

    # ---------- 提交 ----------
    def submit(self, workflow):
        from .custom_api import _extract_ctx
        ctx = _extract_ctx(workflow)
        prompt = (ctx.get("prompt") or "").strip()
        if not prompt:
            raise RhTvError("工作流里没抽到提示词（找不到带 prompt 的节点）")
        names = [str(x) for x in (ctx.get("images") or [])]
        ref_urls = []
        for nm in names:
            if nm.startswith("http"):
                ref_urls.append(nm)
                continue
            data = None
            with self.lock:
                data = self.uploads.get(os.path.basename(nm))
            if data is None:
                p = self._resolve_local(nm)
                if p:
                    with open(p, "rb") as f:
                        data = f.read()
            if not data:
                self.log("⚠️ 参考图 %s 找不到本地文件，跳过" % nm)
                continue
            ref_urls.append(self.client.upload(nm, data))
        secs = int(self.cfg.get("seconds") or 5)
        ratio = _ratio_of(ctx.get("aspect"))
        tid = self.client.run(prompt, ref_urls, seconds=secs, ratio=ratio)
        with self.lock:
            self.tasks[tid] = {"state": "RUNNING", "t": time.time(), "files": [], "err": ""}
        self.log("rhTV 已提交 taskId=%s（参考图 %d 张，%ds，%s）"
                 % (tid, len(ref_urls), secs, ratio))
        return tid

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
            st, url, err = self.client.status(task_id)
        except RhTvError as e:
            self.last_error = str(e)
            return {}
        if st in ("QUEUED", "RUNNING"):
            return {}
        if st == "FAILED":
            rec["state"] = "FAILED"
            rec["err"] = err or "rhTV 任务失败"
            self.last_error = rec["err"]
            self.fatal = rec["err"]
            return {}
        files = self._download([{"url": url}], task_id)
        if not files:
            rec["state"] = "FAILED"
            rec["err"] = "任务成功但下载失败"
            self.last_error = rec["err"]
            self.fatal = rec["err"]
            return {}
        rec["state"] = "DONE"
        rec["files"] = files
        return self._history_payload(task_id, rec)

    def _download(self, outs, task_id):
        got = []
        for i, o in enumerate(outs or []):
            url = (o or {}).get("url") or ""
            if not url:
                continue
            ext = os.path.splitext(url.split("?")[0])[1].lstrip(".").lower() or "mp4"
            name = "rhtv_%s_%d.%s" % (task_id, i, ext)
            path = os.path.join(self.cache, name)
            if not os.path.isfile(path) or os.path.getsize(path) < 1024:
                try:
                    r = requests.get(url, timeout=600, stream=True)
                    if r.status_code != 200:
                        raise RhTvError("HTTP %s" % r.status_code)
                    with open(path, "wb") as f:
                        for chunk in r.iter_content(262144):
                            if chunk:
                                f.write(chunk)
                except Exception as e:
                    self.log("⚠️ 下载 rhTV 产物失败：%s" % e)
                    continue
            with self.lock:
                self.files[name] = path
            got.append({"filename": name, "nodeId": "",
                        "kind": "video" if ext in ("mp4", "webm", "mov") else "image"})
        return got

    def _history_payload(self, task_id, rec):
        outputs = {}
        for item in rec.get("files") or []:
            key = "videos" if item["kind"] == "video" else "images"
            ent = {"filename": item["filename"], "subfolder": "", "type": "output"}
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


# ---------------------------------------------------------------- 单例
_PROXY = None
_PLOCK = threading.Lock()


def shared(cfg, log=None):
    """按配置复用同一个代理；配置变了就重建"""
    global _PROXY
    key = (str((cfg or {}).get("jwt") or ""), str((cfg or {}).get("canvas_id") or ""),
           str((cfg or {}).get("resolution") or ""))
    with _PLOCK:
        if _PROXY is not None and _PROXY.alive():
            cur = (str(_PROXY.cfg.get("jwt") or ""), str(_PROXY.cfg.get("canvas_id") or ""),
                   str(_PROXY.cfg.get("resolution") or ""))
            if cur == key:
                if log:
                    _PROXY.log = log
                return _PROXY
            _PROXY.stop()
        _PROXY = RhTvProxy(cfg, log=log)
        _PROXY.start()
        return _PROXY


def current():
    return _PROXY


def cancel_all():
    p = current()
    return p.cancel_all() if p else []


def test_connection(cfg):
    """验登录态：只拿一次存储凭证，不提交任务、不花钱"""
    try:
        c = RhTvClient(jwt=(cfg or {}).get("jwt") or "",
                       canvas_id=(cfg or {}).get("canvas_id") or "",
                       base=(cfg or {}).get("base") or DEFAULT_BASE)
        d = c.credentials(force=True)
        bucket = d.get("bucket") or ""
        return {"ok": True, "msg": "登录态有效 · 存储桶 %s（画布 %s）" % (bucket[:24], c.canvas_id or "未填"),
                "bucket": bucket, "canvas_id": c.canvas_id}
    except RhTvError as e:
        return {"ok": False, "msg": str(e)}
    except Exception as e:
        return {"ok": False, "msg": "%s: %s" % (type(e).__name__, e)}

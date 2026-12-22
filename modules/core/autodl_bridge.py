# -*- coding: utf-8 -*-
"""AutoDL 云显卡适配层（SSH 隧道直连）

为什么这里不需要协议翻译：
    RunningHub / rhTV 是「任务 API」，必须把 ComfyUI 的四个端点翻译成平台的
    upload / create / status / download。AutoDL 不一样 —— 实例上跑的就是真正的
    ComfyUI，`/upload/image`、`/prompt`、`/history/<id>`、`/view` 原生都在。
    所以这里只做一件事：把远端的 127.0.0.1:<remote_port> 通过 SSH 端口转发
    搬到本地 127.0.0.1:<local_port>，然后把 .port 交给渲染管线。

    好处是管线里所有钩子（首帧锚定 AddGuide、打斗 LoRA 注入、种子改写、
    提示词探针）全部原样生效 —— 它们只改 payload，不关心 payload 走多远。

    代价是要求云端环境与本地一致：H3 自定义节点、EasyCache、KJNodes 等必须齐备，
    模型文件必须同名。缺什么都由 probe() 逐项列出来，不靠猜。

用法：
    t = shared(cfg, log=print)         # 起隧道（已通就复用）
    comfy_port = t.port                # 交给 build_render_args
    t.stop()
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))

# 工作台提交的 41 节点工作流里，非 ComfyUI 内置的那批。probe() 逐个查，
# 缺哪个就报哪个 —— 接云第一次必踩「节点没装」，报清楚比让用户猜强。
REQUIRED_NODES = (
    "MiniMaxH3ReferenceToVideo",
    "MiniMaxH3AddGuide",
    "PT_H3ConcatAVLatent",
    "EasyCache",
    "VHS_VideoCombine",
    "ImageResizeKJv2",
    "ResolutionSelector",
    "ModelAttentionBackend",
    "ReservedVRAMSetter",
    "ComfyMathExpression",
    "INTConstant",
    "PrimitiveFloat",
    "PrimitiveStringMultiline",
)

KNOWN_HOSTS = os.path.join(HERE, "_autodl_known_hosts")
# 隧道进程的 pid。工作台重启后 ssh 子进程会成为孤儿继续占着 8189，
# 新进程再起隧道就会撞「端口已被占用」—— 有 pid 才能认出「那条是我们自己的」。
PIDFILE = os.path.join(HERE, "_autodl_tunnel.pid")

# 「只透传、不改数据」的节点：云端没装（如 ComfyUI-Easy-Use）不算问题 ——
# server.py 提交前会自动把它摘掉并把下游接到上游，画面完全等价。
# 列在这里只是让自检说清楚「为什么看到它不在却不报错」。
OPTIONAL_NODES = ("easy clearCacheAll",)


def _ssh_exe():
    """找 ssh 可执行文件。Windows 优先系统自带，避免踩到 Git 里那个依赖 msys 的版本。"""
    cands = [
        os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe"),
        "/usr/bin/ssh", "/usr/local/bin/ssh",
    ]
    for c in cands:
        if os.path.isfile(c):
            return c
    return shutil.which("ssh") or "ssh"


def _no_window():
    """Windows 下别给用户弹黑框。"""
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def _port_busy(port):
    s = socket.socket()
    try:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", int(port))) == 0
    finally:
        s.close()


def _http_ok(port, path="/system_stats", timeout=3.0):
    """隧道通不通，只看 ComfyUI 是否应答。"""
    try:
        r = requests.get("http://127.0.0.1:%d%s" % (int(port), path), timeout=timeout)
        return r.status_code == 200
    except Exception:
        return False


# ---------- 残留隧道（工作台重启后 ssh 变孤儿，仍占着本地端口） ----------
def _read_pid():
    try:
        with open(PIDFILE, encoding="utf-8") as f:
            return int((f.read() or "0").strip() or 0)
    except Exception:
        return 0


def _write_pid(pid):
    try:
        with open(PIDFILE, "w", encoding="utf-8") as f:
            f.write(str(int(pid)))
    except Exception:
        pass


def _clear_pid():
    try:
        if os.path.isfile(PIDFILE):
            os.remove(PIDFILE)
    except Exception:
        pass


def _is_ssh_pid(pid):
    """这个 pid 是不是 ssh（只认 ssh 才敢杀，别误伤本地 ComfyUI 之类）。"""
    if not pid:
        return False
    try:
        if os.name == "nt":
            p = subprocess.run(["tasklist", "/FI", "PID eq %d" % int(pid), "/FO", "CSV", "/NH"],
                               capture_output=True, creationflags=_no_window(), timeout=10)
            txt = (p.stdout or b"").decode("utf-8", "replace").lower()
            return "ssh.exe" in txt
        p = subprocess.run(["ps", "-o", "comm=", "-p", str(int(pid))],
                           capture_output=True, timeout=10)
        return "ssh" in (p.stdout or b"").decode("utf-8", "replace").lower()
    except Exception:
        return False


def _kill_pid(pid):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(int(pid)), "/F"],
                           capture_output=True, creationflags=_no_window(), timeout=15)
        else:
            os.kill(int(pid), 15)
    except Exception:
        pass


def reclaim_stale_tunnel(port, wait=4.0):
    """端口被占时，看看是不是上次工作台留下的隧道；是就收掉它。返回是否腾出了端口。"""
    if not _port_busy(port):
        return True
    pid = _read_pid()
    if pid and _is_ssh_pid(pid):
        _kill_pid(pid)
    else:
        # pid 文件丢了（老版本起的、或被杀过）：按端口找监听者，只杀 ssh
        for p in _port_pids(port):
            if _is_ssh_pid(p):
                _kill_pid(p)
    deadline = time.time() + max(1.0, float(wait))
    while time.time() < deadline:
        if not _port_busy(port):
            _clear_pid()
            return True
        time.sleep(0.25)
    return not _port_busy(port)


def _port_pids(port):
    """监听该端口的 pid 列表（Windows 走 netstat，其余走 lsof）。"""
    out = []
    try:
        if os.name == "nt":
            p = subprocess.run(["netstat", "-ano"], capture_output=True,
                               creationflags=_no_window(), timeout=15)
            for line in (p.stdout or b"").decode("utf-8", "replace").splitlines():
                t = line.split()
                if len(t) >= 5 and t[1].endswith(":%d" % int(port)) and t[3].upper() == "LISTENING":
                    try:
                        out.append(int(t[4]))
                    except Exception:
                        pass
        else:
            p = subprocess.run(["lsof", "-ti", "tcp:%d" % int(port), "-sTCP:LISTEN"],
                               capture_output=True, timeout=15)
            out = [int(x) for x in (p.stdout or b"").decode().split() if x.strip().isdigit()]
    except Exception:
        pass
    return out


class AutoDLTunnel:
    """一条 SSH -L 隧道 + 一份配置。start() 后 .port 就是本地可用的 ComfyUI 端口。"""

    def __init__(self, cfg, log=None):
        cfg = cfg or {}
        self.host = str(cfg.get("host") or "").strip()
        self.ssh_port = int(cfg.get("ssh_port") or 22)
        self.user = str(cfg.get("user") or "root").strip()
        self.key_path = str(cfg.get("key_path") or "").strip()
        self.remote_port = int(cfg.get("remote_port") or 6006)
        self.local_port = int(cfg.get("local_port") or 8189)
        self.extra = str(cfg.get("extra") or "").strip()
        self.sig = (self.host, self.ssh_port, self.user, self.key_path,
                    self.remote_port, self.local_port)
        self.proc = None
        self.err = []          # ssh 的 stderr 尾部，报错时最有用的就是它
        self.err_lock = threading.Lock()
        self.last_error = ""
        self.fatal = ""        # 置位后后续请求全拒，让渲染快速失败而不是干等
        self.port = self.local_port
        self.log = log or (lambda m: None)
        self.started = 0.0

    # ---------- 生命周期 ----------
    def cmd(self):
        argv = [
            _ssh_exe(), "-N", "-T",
            # 首次连接自动收 host key；实例重装后 key 变了会拒绝，删掉 workbuddy_known_hosts 即可
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "UserKnownHostsFile=%s" % KNOWN_HOSTS,
            # 别让半死的隧道假装活着：心跳断了主动退出
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            # 本地端口被占要立刻失败，而不是挂着不报错
            "-o", "ExitOnForwardFailure=yes",
            # 绝不交互：没有密钥就报错，不能卡在密码提示上让渲染永久挂起
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=15",
        ]
        if self.key_path:
            argv += ["-i", self.key_path]
        argv += ["-p", str(self.ssh_port),
                 "-L", "127.0.0.1:%d:127.0.0.1:%d" % (self.local_port, self.remote_port)]
        if self.extra:
            argv += self.extra.split()
        argv.append("%s@%s" % (self.user, self.host))
        return argv

    def _drain(self, pipe):
        """把 ssh 的 stderr 收着，隧道失败的唯一线索就在这儿。"""
        try:
            for raw in iter(pipe.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                with self.err_lock:
                    self.err.append(line)
                    if len(self.err) > 60:
                        self.err = self.err[-60:]
        except Exception:
            pass

    def start(self, wait=60):
        if not self.host:
            raise RuntimeError("AutoDL 实例地址（host）没填")
        if self.alive() and _http_ok(self.local_port):
            return self
        # 端口已被占用：可能是上次工作台留下的孤儿隧道（工作台重启不会带走 ssh 子进程）
        if _port_busy(self.local_port):
            if reclaim_stale_tunnel(self.local_port):
                self.log("🧹 已收掉上次残留的隧道进程，端口 %d 已腾出" % self.local_port)
        if _port_busy(self.local_port):
            raise RuntimeError(
                "本地端口 %d 已被占用（本机 ComfyUI 默认占 8188，隧道请换个端口）"
                % self.local_port)
        try:
            os.makedirs(HERE, exist_ok=True)
            if not os.path.isfile(KNOWN_HOSTS):
                open(KNOWN_HOSTS, "a").close()
        except Exception:
            pass
        argv = self.cmd()
        self.log("🔗 AutoDL 隧道：%s:%d → 127.0.0.1:%d（远端 ComfyUI %d）"
                 % (self.host, self.ssh_port, self.local_port, self.remote_port))
        try:
            self.proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                creationflags=_no_window())
        except Exception as e:
            raise RuntimeError("起 ssh 失败（%s）：%s" % (_ssh_exe(), e))
        try:
            _write_pid(self.proc.pid)     # 下次工作台重启靠它认出「这是自己的隧道」
        except Exception:
            pass
        self.started = time.time()
        threading.Thread(target=self._drain, args=(self.proc.stderr,), daemon=True).start()

        # 等 ComfyUI 应答。首次连接 + 远端冷启动可能慢，给 60 秒。
        deadline = time.time() + max(5, int(wait))
        while time.time() < deadline:
            if self.proc.poll() is not None:
                break
            if _http_ok(self.local_port):
                self.last_error = ""
                self.log("✅ AutoDL 隧道已通：127.0.0.1:%d（%.1fs）"
                         % (self.local_port, time.time() - self.started))
                return self
            time.sleep(0.7)

        code = self.proc.poll() if self.proc else None
        detail = " / ".join(self.err[-6:]) if self.err else "无 stderr 输出"
        self.stop()
        if code is None:
            raise RuntimeError(
                "隧道端口已开，但远端 ComfyUI 没有应答（%d 秒超时）。"
                "确认实例里 ComfyUI 已经起来、且启动端口是 %d。ssh 输出：%s"
                % (self.remote_port, self.remote_port, detail))
        raise RuntimeError(
            "SSH 连接失败（退出码 %s）。常见原因：没配 SSH 公钥（AutoDL 控制台 → "
            "添加公钥）、实例关机、端口不对。ssh 输出：%s" % (code, detail))

    def stop(self):
        p = self.proc
        self.proc = None
        if not p:
            _clear_pid()
            return
        try:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=4)
                except Exception:
                    p.kill()
        except Exception:
            pass
        _clear_pid()

    def alive(self):
        return bool(self.proc and self.proc.poll() is None)

    def cancel_all(self):
        """停止渲染时打断远端。ComfyUI 原生 /interrupt，直接打过去。"""
        try:
            requests.post("http://127.0.0.1:%d/interrupt" % self.local_port, timeout=5)
            return ["interrupt"]
        except Exception:
            return []


# ---------- 单例 ----------
_TUNNEL = None
_TLOCK = threading.Lock()


def shared(cfg, log=None):
    """同一份配置复用同一条隧道；配置变了就重建。"""
    global _TUNNEL
    with _TLOCK:
        t = _TUNNEL
        sig = (str((cfg or {}).get("host") or "").strip(),
               int((cfg or {}).get("ssh_port") or 22),
               str((cfg or {}).get("user") or "root").strip(),
               str((cfg or {}).get("key_path") or "").strip(),
               int((cfg or {}).get("remote_port") or 6006),
               int((cfg or {}).get("local_port") or 8189))
        if t and getattr(t, "sig", None) == sig and t.alive() and _http_ok(t.local_port):
            if log:
                t.log = log
            return t
        if t:
            t.stop()
        _TUNNEL = AutoDLTunnel(cfg, log=log).start()
        return _TUNNEL


def current():
    return _TUNNEL


def stop():
    global _TUNNEL
    with _TLOCK:
        if _TUNNEL:
            _TUNNEL.stop()
            _TUNNEL = None


def cancel_all():
    t = current()
    return t.cancel_all() if t else []


# ---------- 在实例上执行一条命令（清理 output 用） ----------
def _ssh_base(cfg, port_override=None):
    """拼 ssh 公共参数。隧道和一次性命令共用，免得两处密钥/端口设置不一致。"""
    cfg = cfg or {}
    argv = [
        _ssh_exe(), "-T",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "UserKnownHostsFile=%s" % KNOWN_HOSTS,
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15",
        "-o", "ServerAliveInterval=15",
    ]
    key = str(cfg.get("key_path") or "").strip()
    if key:
        argv += ["-i", key]
    argv += ["-p", str(int(cfg.get("ssh_port") or 22))]
    extra = str(cfg.get("extra") or "").strip()
    if extra:
        argv += extra.split()
    argv.append("%s@%s" % (str(cfg.get("user") or "root").strip(),
                           str(cfg.get("host") or "").strip()))
    return argv


def ssh_run(cfg, cmd, timeout=45):
    """在实例上跑一条命令，返回 (退出码, stdout+stderr)。不做任何转义加工。"""
    if not str((cfg or {}).get("host") or "").strip():
        return 1, "实例地址（host）没填"
    argv = _ssh_base(cfg) + [cmd]
    try:
        p = subprocess.run(argv, capture_output=True, timeout=timeout,
                           creationflags=_no_window())
    except subprocess.TimeoutExpired:
        return 1, "ssh 超时（%d 秒）" % timeout
    except Exception as e:
        return 1, "%s: %s" % (type(e).__name__, e)
    out = (p.stdout or b"").decode("utf-8", "replace") + (p.stderr or b"").decode("utf-8", "replace")
    return p.returncode, out.strip()


def clean_output(cfg):
    """清掉实例上 ComfyUI/output 里的媒体文件，返回释放了多少。

    只删 mp4/webp/png/gif：目录结构、input/、models/ 一个都不碰。ComfyUI 不用重启，
    它下次出片自己会重建年月子目录。
    """
    comfy = str((cfg or {}).get("remote_dir") or "/root/autodl-tmp/ComfyUI").strip().rstrip("/")
    out = comfy + "/output"
    cmd = (
        'D=%(out)s; '
        'if [ ! -d "$D" ]; then echo "NOOUT"; exit 0; fi; '
        'B=$(du -sk "$D" 2>/dev/null | cut -f1); '
        'find "$D" -type f \\( -name "*.mp4" -o -name "*.webp" -o -name "*.png" -o -name "*.gif" \\) -delete 2>/dev/null; '
        'find "$D" -mindepth 1 -type d -empty -delete 2>/dev/null; '
        'A=$(du -sk "$D" 2>/dev/null | cut -f1); '
        'echo "FREED ${B:-0} ${A:-0}"'
    ) % {"out": out}
    code, txt = ssh_run(cfg, cmd, timeout=60)
    if code != 0:
        return {"ok": False, "msg": "ssh 执行失败（%s）：%s" % (code, (txt or "")[-300:])}
    if "NOOUT" in txt:
        return {"ok": True, "detail": "实例上没有 output 目录，跳过"}
    freed = left = 0
    for line in (txt or "").splitlines():
        if line.startswith("FREED"):
            try:
                _f, _l = line.split()[1:3]
                freed, left = int(_f), int(_l)
            except Exception:
                pass
            break
    if freed < 1024:
        return {"ok": True, "detail": "清理 %dMB，剩 %dMB" % (freed, left)}
    return {"ok": True, "detail": "释放 %.1fG，剩 %.1fG" % (freed / 1048576.0, left / 1048576.0)}


def boot_comfy(cfg):
    """在实例上把 ComfyUI 拉起来（等价于在 JupyterLab 终端跑 restart_comfy.sh）。

    脚本是幂等的：已经在跑就只报告不重启；没在跑就启动并等到 6006 应答（最长 90 秒）。
    实例关机时 ssh 会先超时（30~60 秒），所以调用方要有耐心。
    """
    code, txt = ssh_run(cfg, "bash /root/autodl_deploy/restart_comfy.sh", timeout=200)
    txt = (txt or "").strip()
    if code != 0 and not txt:
        return {"ok": False, "log": "", "msg": "ssh 执行失败（退出码 %s）——实例是不是关机了？" % code}
    ok = "✅ ComfyUI 已就绪" in txt
    return {"ok": bool(ok), "log": txt[-4000:],
            "msg": ("已在跑，未重启" if ("已经在跑" in txt and ok) else
                    ("已启动并就绪" if ok else "没起来，看日志"))}


# ---------- 密钥 ----------
def _ssh_keygen():
    cands = [
        os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh-keygen.exe"),
        "/usr/bin/ssh-keygen", "/usr/local/bin/ssh-keygen",
    ]
    for c in cands:
        if os.path.isfile(c):
            return c
    return shutil.which("ssh-keygen") or "ssh-keygen"


def keygen(priv_path, comment="oubu-studio"):
    """生成 ed25519 密钥对（已存在就不覆盖）。返回公钥文本，供用户贴进 AutoDL。"""
    priv_path = os.path.abspath(priv_path)
    pub_path = priv_path + ".pub"
    d = os.path.dirname(priv_path)
    if d:
        os.makedirs(d, exist_ok=True)
    created = False
    if not (os.path.isfile(priv_path) and os.path.isfile(pub_path)):
        argv = [_ssh_keygen(), "-t", "ed25519", "-f", priv_path, "-N", "", "-C", comment]
        p = subprocess.run(argv, capture_output=True, creationflags=_no_window())
        if p.returncode != 0:
            raise RuntimeError((p.stderr or b"").decode("utf-8", "replace").strip() or "ssh-keygen 失败")
        created = True
        try:
            if os.name != "nt":
                os.chmod(priv_path, 0o600)
        except Exception:
            pass
    txt = open(pub_path, encoding="utf-8").read().strip()
    return {"ok": True, "created": created, "key_path": priv_path,
            "pubkey": txt,
            "msg": ("已生成新密钥，把公钥加到 AutoDL 控制台" if created else "密钥已存在，直接复制公钥")}


def pubkey_text():
    """当前配置用的公钥（若存在），前端用来一键复制。"""
    for p in (os.path.join(HERE, "..", "..", "config", "autodl_key.pub"),
              os.path.expanduser("~/.ssh/id_ed25519.pub"),
              os.path.expanduser("~/.ssh/id_rsa.pub")):
        try:
            p = os.path.abspath(p)
            if os.path.isfile(p):
                return open(p, encoding="utf-8").read().strip()
        except Exception:
            pass
    return ""


# ---------- 环境自检 ----------
def _object_info(port, cls=None, timeout=30):
    url = "http://127.0.0.1:%d/object_info" % int(port)
    if cls:
        url += "/" + cls
    r = requests.get(url, timeout=timeout)
    if r.status_code != 200:
        return None
    try:
        return r.json()
    except Exception:
        return None


def _pick(oi, cls, field):
    """从 object_info 里取某个 loader 的可选文件名列表。"""
    try:
        node = (oi or {}).get(cls) or {}
        req = (node.get("input") or {}).get("required") or {}
        return [str(x) for x in ((req.get(field) or [[]])[0] or [])]
    except Exception:
        return []


def probe(port=None, want=None):
    """环境自检：ComfyUI 在不在、缺哪些节点、缺哪些模型。

    want: {"unet": [...], "clip": [...], "vae": [...], "lora": [...]}
    返回结构直接喂给前端展示，ok=False 时 problems 里逐条写明缺什么。
    """
    t = current()
    port = int(port or (t.local_port if t else 0) or 0)
    if not port:
        return {"ok": False, "problems": ["没有可用的隧道端口（先启动隧道）"], "port": 0}
    out = {"ok": False, "port": port, "problems": [], "nodes_missing": [],
           "models_missing": {}, "system": {}, "models_present": {}, "notes": []}
    try:
        r = requests.get("http://127.0.0.1:%d/system_stats" % port, timeout=8)
        st = r.json() if r.status_code == 200 else {}
    except Exception as e:
        out["problems"].append("ComfyUI 不应答：%s" % e)
        return out
    sysd = st.get("system") or {}
    devs = st.get("devices") or []
    out["system"] = {
        "comfyui": sysd.get("comfyui_version") or "?",
        "python": sysd.get("python_version") or "?",
        "os": sysd.get("os") or "?",
        "device": [{"name": d.get("name"), "vram_gb": round((d.get("vram_total") or 0) / 1024 ** 3, 1)}
                   for d in devs],
    }
    oi = _object_info(port) or {}
    have = set(oi.keys())
    if not have:
        out["problems"].append("/object_info 返回空 —— 这个端口上跑的不是 ComfyUI")
        return out
    out["nodes_missing"] = [c for c in REQUIRED_NODES if c not in have]
    out["nodes_total"] = len(REQUIRED_NODES)
    out["nodes_ok"] = len(REQUIRED_NODES) - len(out["nodes_missing"])
    if out["nodes_missing"]:
        out["problems"].append("缺自定义节点：%s" % "、".join(out["nodes_missing"]))
    opt_missing = [c for c in OPTIONAL_NODES if c not in have]
    out["nodes_optional_missing"] = opt_missing
    if opt_missing:
        out["notes"].append(
            "云端没装 %s（属于 ComfyUI-Easy-Use）—— 它是纯透传节点，提交时会自动旁路，"
            "不影响出片；想彻底不旁路可在实例里装 Easy-Use。" % "、".join(opt_missing))
    # 模型：只比对象名，不比体积
    want = want or {}
    checks = (("unet", "UNETLoader", "unet_name"), ("clip", "CLIPLoader", "clip_name"),
              ("vae", "VAELoader", "vae_name"), ("lora", "LoraLoaderModelOnly", "lora_name"))
    for key, cls, field in checks:
        names = _pick(oi, cls, field)
        if not names and cls not in have:
            out["problems"].append("节点 %s 不存在，无法校验 %s" % (cls, key))
            continue
        base = {n.replace("\\", "/").split("/")[-1] for n in names}
        out["models_present"][key] = len(names)
        miss = []
        for w in (want.get(key) or []):
            if not w:
                continue
            if str(w).replace("\\", "/").split("/")[-1] not in base:
                miss.append(w)
        if miss:
            out["models_missing"][key] = miss
            out["problems"].append("缺模型 %s：%s" % (key, "、".join(miss)))
    out["ok"] = not out["problems"]
    return out

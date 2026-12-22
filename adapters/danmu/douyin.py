# -*- coding: utf-8 -*-
"""抖音弹幕源：**桥接**本地采集器，不做直连。

为什么不直连抖音：
- 网页版直播弹幕是 protobuf + `a_bogus` 签名的 WebSocket，签名算法随前端版本变，
  对方一改我们就断，且需要逆向维护 —— 这不是这个软件该背的债。
- 第三方采集器（开源弹幕助手、OBS 插件、手机端小工具）已经把这件事做了，
  它们能输出 JSON 行或起一个本地 WebSocket。我们只吃它们的输出。

两种接法（配置二选一）：
1. `cmd`：起一个子进程，逐行读它的 stdout，每行一条 JSON 或「昵称: 内容」。
   例：`cmd = python D:\\tools\\dy\\main.py --json`
2. `url`：连它的本地 WebSocket（需要 `pip install websocket-client`），每帧一条 JSON。

接不上时的态度：明确报错 + 告诉用户缺什么，绝不假装在跑。
"""
import json
import os
import re
import shlex
import subprocess
import time

from .base import DanmuSource

_TS = re.compile(r"^\[?\d{1,2}:\d{2}(:\d{2})?\]?\s*")


def parse_line(line):
    """把采集器的一行输出变成 (user, text)；认不出就返回 None。

    兼容三种最常见格式：
      {"user":"小鱼干","text":"你好"}
      {"nickname":"小鱼干","content":"你好","type":"chat"}
      小鱼干: 你好        /   [12:00:03] 小鱼干：你好
    """
    s = (line or "").strip()
    if not s:
        return None
    if s[0] == "{":
        try:
            d = json.loads(s)
        except Exception:
            return None
        if not isinstance(d, dict):
            return None
        t = str(d.get("type") or d.get("msg_type") or "chat").lower()
        if t not in ("chat", "comment", "danmaku", "message", "1", ""):
            return None                                   # 点赞/进场/礼物事件先不收
        user = d.get("user") or d.get("nickname") or d.get("nick") or d.get("uname") or "观众"
        text = d.get("text") or d.get("content") or d.get("msg") or d.get("danmaku") or ""
        return (str(user), str(text))
    s = _TS.sub("", s)
    m = re.match(r"^(.{1,20}?)\s*[:：]\s*(.+)$", s)
    if m:
        return (m.group(1), m.group(2))
    return ("观众", s)


class DouyinSource(DanmuSource):
    name = "douyin"
    label = "抖音桥"
    hint = ("接本地抖音采集器：配 cmd（读它 stdout 的 JSON 行）或 url（连它的本地 WebSocket）。"
            "不直连抖音——网页弹幕要 a_bogus 签名 + protobuf，随时会失效。")

    def open(self):
        self.cmd = str(self.cfg.get("cmd") or "").strip()
        self.url = str(self.cfg.get("url") or "").strip()
        self.room = str(self.cfg.get("room") or "").strip()
        self.encoding = str(self.cfg.get("encoding") or "utf-8")
        if not (self.cmd or self.url):
            raise RuntimeError(
                "还没配采集器。两种填法二选一：\n"
                "· cmd：本机采集器命令，它每行输出一条 {\"user\":..,\"text\":..} 或「昵称: 内容」\n"
                "· url：采集器的本地 WebSocket，如 ws://127.0.0.1:8800\n"
                "只想先看效果的话，把弹幕源切成「模拟回放」。")

    # ---------------- 子进程 ----------------
    def _run_cmd(self):
        # Windows 上默认走 shell：用户多半是把整条命令直接粘进来（带引号、带参数）。
        # 想精确控制参数就把 cfg 里的 shell 设成 false。
        use_shell = self.cfg.get("shell")
        if use_shell is None:
            use_shell = (os.name == "nt")
        args = self.cmd if use_shell else shlex.split(self.cmd, posix=False)
        kw = {"shell": True} if use_shell else {}
        p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding=self.encoding, errors="replace",
                             bufsize=1, **kw)
        self._proc = p
        try:
            while not self._stop.is_set():
                line = p.stdout.readline()
                if not line:
                    if p.poll() is not None:
                        err = ""
                        try:
                            err = (p.stderr.read() or "")[:200]
                        except Exception:
                            pass
                        raise RuntimeError("采集器退出了（code=%s）%s" % (p.returncode, err))
                    time.sleep(0.2)
                    continue
                got = parse_line(line)
                if got:
                    self.emit(got[0], got[1], room=self.room)
                else:
                    self.skipped += 1
        finally:
            try:
                if p.poll() is None:
                    p.terminate()
            except Exception:
                pass

    # ---------------- WebSocket ----------------
    def _run_ws(self):
        try:
            import websocket                                  # websocket-client
        except Exception:
            raise RuntimeError("连 WebSocket 需要 websocket-client：pip install websocket-client"
                               "（或者改用 cmd 模式）")
        ws = websocket.create_connection(self.url, timeout=5)
        self._ws = ws
        try:
            while not self._stop.is_set():
                try:
                    raw = ws.recv()
                except Exception as e:
                    if "timed out" in str(e).lower():
                        continue
                    raise RuntimeError("WebSocket 断了：%s" % str(e)[:120])
                if not raw:
                    continue
                got = parse_line(raw if isinstance(raw, str) else raw.decode("utf-8", "replace"))
                if got:
                    self.emit(got[0], got[1], room=self.room)
                else:
                    self.skipped += 1
        finally:
            try:
                ws.close()
            except Exception:
                pass

    def _run(self):
        if self.cmd:
            self._run_cmd()
        else:
            self._run_ws()

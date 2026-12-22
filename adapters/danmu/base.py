# -*- coding: utf-8 -*-
"""弹幕源基类。

契约只有三条：
1. `start()` 之后，每收到一条弹幕就调用 `self.emit(user, text, **extra)`。
2. `stop()` 必须尽快返回（线程里用 `self._stop.wait()`，不要用裸 sleep）。
3. 出错不要 raise 到外面，写进 `self.err`（`_wrap()` 会兜住未捕获异常）。

除此之外什么都别做：不排队、不合成语音、不碰 GPU —— 应答策略全部在 server.py 的
`_danmu_reply` 里，换弹幕源不用改一行业务代码。
"""
import threading
import time


class DanmuSource(object):
    #: 内部标识，也是 /api/live/danmu/start 的 source 参数
    name = "base"
    #: 界面上显示的名字
    label = "基类"
    #: True = 自己不起线程，弹幕由 HTTP 推进来（外部采集器）
    passive = False
    #: 界面上的一句话说明
    hint = ""

    def __init__(self, cfg=None, emit=None):
        self.cfg = dict(cfg or {})
        self._emit = emit if callable(emit) else (lambda m: None)
        self._stop = threading.Event()
        self._th = None
        self.started_at = 0.0
        self.count = 0          # 收到的条数
        self.skipped = 0        # 丢弃的条数（自己判定的无效行）
        self.last_msg = None
        self.err = ""

    # ---------------- 子类要实现的 ----------------
    def open(self):
        """校验配置。配置不对就 raise RuntimeError('人话说明')，start() 会把它变成界面提示。"""

    def _run(self):
        raise NotImplementedError

    # ---------------- 通用能力 ----------------
    def emit(self, user, text, **extra):
        user = " ".join(str(user or "").split())[:16] or "观众"
        text = " ".join(str(text or "").split())[:120]
        if not text:
            self.skipped += 1
            return None
        m = {"user": user, "text": text, "ts": time.time(), "src": self.name}
        for k, v in extra.items():
            if v not in (None, ""):
                m[k] = v
        self.count += 1
        self.last_msg = m
        try:
            self._emit(m)
        except Exception as e:                       # 业务侧出错不能把采集线程带死
            self.err = "回调出错 %s: %s" % (type(e).__name__, str(e)[:160])
        return m

    def start(self):
        self.err = ""
        self.open()
        self.started_at = time.time()
        if not self.passive:
            self._th = threading.Thread(target=self._wrap, name="danmu-" + self.name,
                                        daemon=True)
            self._th.start()
        return self

    def _wrap(self):
        try:
            self._run()
        except Exception as e:
            self.err = "%s: %s" % (type(e).__name__, str(e)[:200])
            self._stop.set()

    def stop(self, timeout=3.0):
        self._stop.set()
        th = self._th
        if th and th.is_alive():
            th.join(timeout)

    def alive(self):
        if self.passive:
            return self.started_at > 0 and not self._stop.is_set()
        return bool(self._th and self._th.is_alive() and not self._stop.is_set())

    def status(self):
        return {"source": self.name, "label": self.label, "passive": self.passive,
                "running": self.alive(), "started": self.started_at,
                "count": self.count, "skipped": self.skipped,
                "last": self.last_msg, "err": self.err, "hint": self.hint}

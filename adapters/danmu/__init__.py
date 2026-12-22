# -*- coding: utf-8 -*-
"""弹幕源注册表。加一个新平台 = 在这里加一个类，主程序不用改。"""
from .base import DanmuSource
from .mock import MockSource
from .push import PushSource
from .douyin import DouyinSource

#: name -> class
SOURCES = {c.name: c for c in (MockSource, PushSource, DouyinSource)}


def create(name, cfg=None, emit=None):
    cls = SOURCES.get(str(name or "").strip())
    if not cls:
        raise KeyError("没有这个弹幕源：%s（可选：%s）" % (name, ", ".join(sorted(SOURCES))))
    return cls(cfg, emit)


def describe():
    return [{"name": c.name, "label": c.label, "passive": c.passive, "hint": c.hint}
            for c in (MockSource, PushSource, DouyinSource)]

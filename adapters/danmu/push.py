# -*- coding: utf-8 -*-
"""外部推送源：任何能发 HTTP 的程序都能把弹幕送进来。

这是「万能接口」——抖音采集器、浏览器插件、手机里的小工具、Python 三行脚本，
只要能 POST，就能让主播开口。主程序那边开一个 `/api/live/danmu/push` 就够了：

    curl -X POST http://127.0.0.1:7879/api/live/danmu/push \
         -H "Content-Type: application/json" \
         -d '{"user":"小鱼干","text":"你好呀"}'

支持单条 dict 或数组（批量），字段：user/nickname/nick、text/content/msg，都可缺省。
可选 token：配了 `token` 之后必须带 `X-Danmu-Token` 头或 `?token=`，防止公网误推。
"""
from .base import DanmuSource


class PushSource(DanmuSource):
    name = "push"
    label = "外部推送"
    passive = True
    hint = "外部采集器/脚本 POST /api/live/danmu/push 推弹幕进来，适合接任何第三方弹幕工具。"

    def open(self):
        self.token = str(self.cfg.get("token") or "").strip()

    def check_token(self, got):
        return (not self.token) or (str(got or "") == self.token)

    def feed(self, items):
        """把一批原始条目转成标准弹幕。返回成功条数。"""
        n = 0
        for it in items or []:
            if not isinstance(it, dict):
                continue
            user = it.get("user") or it.get("nickname") or it.get("nick") or it.get("uname")
            text = it.get("text") or it.get("content") or it.get("msg") or it.get("danmaku")
            if self.emit(user, text, uid=it.get("uid"), room=it.get("room")):
                n += 1
        return n

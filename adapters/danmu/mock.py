# -*- coding: utf-8 -*-
"""模拟弹幕源：不连网、不开采集器，按间隔把内置台词一条条丢进来。

用途有两个：
1. 开发/演示：没有真实直播间时也能验证「弹幕 → 应答 → 开口」整条链路。
2. 回归测试：_local/verify/live_danmu_check.mjs 靠它跑，不依赖外部服务。

台词是刻意设计的：有关注、有点歌、有夸夸、有水弹幕（666）、有长句，
这样一眼就能看出哪些被答了、哪些被规则挡掉了。
"""
import json
import os
import random

from .base import DanmuSource

# (用户名, 弹幕内容)
POOL = [
    ("小鱼干", "你好呀，第一次来看你"),
    ("夜猫子", "点了关注啦，以后天天来"),
    ("阿七", "你的声音也太可爱了吧"),
    ("路人甲", "666"),
    ("小满", "点歌！小星星眨眼睛 挂在夜空亮晶晶"),
    ("橘子汽水", "主播在吗，今天播到几点呀"),
    ("清风", "送了一个小心心"),
    ("momo", "哈喽哈喽"),
    ("不困", "刚才那首歌叫什么名字呀，好好听"),
    ("糖葫芦", "关注了关注了，快唱歌给我听"),
    ("柚子", "你今天的衣服好好看"),
    ("wind", "来一首温柔一点的吧"),
    ("小鹿", "哈哈哈"),
    ("阿蓝", "我每天都蹲你直播，你都不知道"),
    ("奶油泡芙", "声音软软的好治愈"),
    ("石头", "能不能唱一首生日快乐，今天我生日"),
    ("南风", "你好可爱啊，想捏脸"),
    ("七七", "在吗在吗在吗"),
    ("海盐", "灯牌已点亮，记得我哦"),
    ("月初", "晚上的直播比白天好听多了"),
    ("小满", "点关注了，给我唱首歌呗"),
    ("云朵", "第一眼看成真的鱼了哈哈哈哈"),
    ("阿七", "问你个问题，你几岁啦"),
    ("夜猫子", "晚安，我明天还来"),
]


class MockSource(DanmuSource):
    name = "mock"
    label = "模拟回放"
    hint = "不连网，按间隔把内置台词丢进来。用来验证「弹幕→应答→开口」整条链路。"

    def open(self):
        try:
            self.interval = float(self.cfg.get("interval") or 4)
        except Exception:
            self.interval = 4.0
        self.interval = max(0.5, min(120.0, self.interval))
        self.loop = bool(self.cfg.get("loop", True))
        self.file = str(self.cfg.get("file") or "").strip()
        if self.file:
            if not os.path.isfile(self.file):
                raise RuntimeError("台词文件不存在：%s" % self.file)

    # ---------------- 台词来源 ----------------
    def _lines(self):
        if not self.file:
            return list(POOL)
        out = []
        with open(self.file, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                s = raw.strip()
                if not s or s.startswith("#"):
                    continue
                if s[0] == "{":
                    try:
                        d = json.loads(s)
                        out.append((d.get("user") or "观众", d.get("text") or d.get("content") or ""))
                        continue
                    except Exception:
                        pass
                if "|" in s:
                    u, t = s.split("|", 1)
                    out.append((u.strip() or "观众", t.strip()))
                else:
                    out.append(("观众", s))
        return [(u, t) for u, t in out if t]

    def _run(self):
        lines = self._lines()
        if not lines:
            raise RuntimeError("台词是空的")
        i = 0
        while not self._stop.is_set():
            if i >= len(lines):
                if not self.loop:
                    break
                i = 0
            user, text = lines[i]
            i += 1
            self.emit(user, text)
            # 抖动一下，别像机器（真实弹幕本来就不均匀）
            self._stop.wait(max(0.3, self.interval * random.uniform(0.7, 1.35)))

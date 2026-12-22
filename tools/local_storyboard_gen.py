# -*- coding: utf-8 -*-
"""命令行入口：python tools/local_storyboard_gen.py --novel <原文> --ep 99 --acts 4 --style 真人写实 --out <目录>
实际实现在 core/local_storyboard.py。"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "core"))

from core import local_storyboard as ls  # noqa: E402

if __name__ == "__main__":
    sys.exit(ls.main())

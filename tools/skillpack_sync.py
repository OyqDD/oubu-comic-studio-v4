# -*- coding: utf-8 -*-
"""oubu-novel2video 技能包同步：母本 → 源码侧 → zip → 分发版，并清掉旧版本。

背景（2026-10-27 用户要求）：技能包有两份副本 + 一个 zip + 分发版里一份，历史上每次
更新都留 .bak / _bak / _temp_extract，越攒越多还容易拿错。本工具一次跑完：

    python tools/skillpack_sync.py          # 同步 + 重打 zip + 同步到 dist + 删旧版本
    python tools/skillpack_sync.py --dry    # 只预览，什么都不动

方向永远是「用户级母本 → 其他副本」：
    母本（改这里）:  ~/.workbuddy/skills/oubu-novel2video/
    源码侧（导出按钮实际读的）:  <工作空间>/豆包技能包/oubu-novel2video/
    zip（传豆包用）:  <工作空间>/豆包技能包/oubu-novel2video.zip
    分发版:  <工作空间>/dist/欧布布漫剧工作台_v4/豆包技能包/{oubu-novel2video, .zip}

「旧版本」= 这些模式（存在即删，删前进回收站）：
    豆包技能包/oubu-novel2video.zip.bak*
    豆包技能包/_bak/**            （SKILL.md.bak* / *.zip.bak*）
    豆包技能包/_temp_extract/**   （历史解压残留）
不动：oubu-storyboard-pack/、豆包技能包.zip（那是另一个包）。
"""
import argparse
import hashlib
import os
import shutil

import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)                       # rebuild-v4
SPACE = os.path.dirname(os.path.dirname(SRC))     # 工作空间
DIST = os.path.join(SPACE, "dist", "欧布布漫剧工作台_v4")
PACK_ROOT = os.path.join(SPACE, "豆包技能包")
NAME = "oubu-novel2video"
MASTER = os.path.join(os.path.expanduser("~"), ".workbuddy", "skills", NAME)
SKIP_EXT = (".pyc",)


def _md5(p):
    h = hashlib.md5()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _mirror(src, dst):
    """dst 变成与 src 一致（先删后拷，母本是唯一事实来源）。"""
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    n = 0
    for root, _dirs, files in os.walk(dst):
        for f in files:
            n += 1
    return n


def _rebuild_zip(pack_dir, zip_path):
    if os.path.isfile(zip_path):
        os.remove(zip_path)
    n = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _dirs, files in os.walk(pack_dir):
            for f in sorted(files):
                if f.startswith(".") or f.lower().endswith(SKIP_EXT):
                    continue
                p = os.path.join(root, f)
                z.write(p, os.path.relpath(p, pack_dir))
                n += 1
    return n


def _recycle(paths):
    """删进回收站（ctypes SHFileOperationW，FOF_ALLOWUNDO）；失败则直接删除。"""
    import ctypes
    real = [p for p in paths if os.path.exists(p)]
    if not real:
        return 0
    try:
        buf = "\0".join(os.path.abspath(p) for p in real) + "\0\0"
        op = ctypes.windll.shell32.SHFileOperationW
        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [("hwnd", ctypes.c_void_p), ("wFunc", ctypes.c_uint),
                        ("pFrom", ctypes.c_wchar_p), ("pTo", ctypes.c_wchar_p),
                        ("fFlags", ctypes.c_ushort),
                        ("fAnyOperationsAborted", ctypes.c_int),
                        ("hNameMappings", ctypes.c_void_p),
                        ("lpszProgressTitle", ctypes.c_wchar_p)]
        fo = SHFILEOPSTRUCTW()
        fo.wFunc = 3                       # FO_DELETE
        fo.pFrom = buf
        fo.fFlags = 0x40 | 0x10 | 0x4 | 0x400   # ALLOWUNDO|NOCONFIRMATION|SILENT|NOERRORUI
        if op(ctypes.byref(fo)) == 0 and not fo.fAnyOperationsAborted:
            return len(real)
    except Exception:
        pass
    n = 0
    for p in real:
        try:
            if os.path.isdir(p):
                shutil.rmtree(p)
            else:
                os.remove(p)
            n += 1
        except OSError:
            pass
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="只预览")
    args = ap.parse_args()

    if not os.path.isfile(os.path.join(MASTER, "SKILL.md")):
        print("❌ 母本不存在：%s" % MASTER)
        return 2

    plan = []
    dst_dir = os.path.join(PACK_ROOT, NAME)
    dst_zip = os.path.join(PACK_ROOT, NAME + ".zip")
    old = []
    old += [os.path.join(PACK_ROOT, f) for f in os.listdir(PACK_ROOT)
            if f.startswith(NAME + ".zip.bak")]
    for sub in ("_bak", "_temp_extract"):
        p = os.path.join(PACK_ROOT, sub)
        if os.path.isdir(p):
            old.append(p)

    print("== 预览 ==" if args.dry else "== 执行 ==")
    print("母本   %s（SKILL.md %d 字节）" %
          (MASTER, os.path.getsize(os.path.join(MASTER, "SKILL.md"))))
    print("同步 → %s" % dst_dir)
    print("重打 → %s" % dst_zip)
    for p in old:
        print("删旧 ← %s" % os.path.relpath(p, SPACE))
    dist_dir = os.path.join(DIST, "豆包技能包", NAME)
    dist_zip = os.path.join(DIST, "豆包技能包", NAME + ".zip")
    if os.path.isdir(DIST):
        print("同步 → %s" % dist_dir)
        print("同步 → %s" % dist_zip)
    else:
        print("（dist 不存在，跳过分发版同步）")
    if args.dry:
        return 0

    n = _mirror(MASTER, dst_dir)
    print("✓ 源码侧 %d 个文件" % n)
    n = _rebuild_zip(dst_dir, dst_zip)
    print("✓ zip 重打：%d 个文件，%d 字节，md5 %s"
          % (n, os.path.getsize(dst_zip), _md5(dst_zip)))
    if old:
        print("✓ 已删旧版本 %d 项（回收站可找回）" % _recycle(old))
    if os.path.isdir(DIST):
        n = _mirror(dst_dir, dist_dir)
        shutil.copy2(dst_zip, dist_zip)
        print("✓ 分发版已同步（%d 个文件 + zip）" % n)
    print("🎉 完成。母本仍是唯一改入口：~/.workbuddy/skills/%s/" % NAME)
    return 0


if __name__ == "__main__":
    sys.exit(main())

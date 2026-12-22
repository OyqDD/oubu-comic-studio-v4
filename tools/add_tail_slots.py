# -*- coding: utf-8 -*-
"""出包后处理：给每幕 refs 末尾补一条「需补：上段尾帧」，让尾帧接力重新跑起来。

为什么需要这个脚本
------------------
豆包技能 v3.51 的 `SKILL.md` 第 10 条要求 refs 末尾留尾帧槽，但 `08-文戏提示词模板.md`
只给了 refs 排序表，没规定那条 refs 该写成什么字；`09-武戏提示词模板.md` 教的是
「refs 最后一格挂这张尾帧图，role=tailframe」——豆包产不出真实末帧，于是整条规则
在实际输出里被跳过（第八集 37 幕 / 第九集 42 幕，全是 0 槽）。

工作台这条链本身是完整的，只缺一个字符串：
  渲完 ACT-N → `_auto_tail` 抽末帧、清晰化 → `_fill_tail_slot` 原地写进 ACT-(N+1) 的槽
  → 渲 ACT-(N+1) 时 `_tail_img_for` 取到该文件 → 位置参数 32 `init_tail_frame_img`

所以本脚本的主功能只有一件事：把 `需补：上段尾帧` 追加到每幕 refs 末尾。
它不改提示词、不改资产、不改 server.py；工作台渲完会自动把这条替换成真实尾帧图，
并顺手补一句「首帧衔接：@图片N 是上一幕的最后一帧…」。

场景感知（2026-10-24 加，默认开启）
-----------------------------------
尾帧是**像素级**信号，它比场景图和正文都强势。跨场景时如果还接着尾帧，
上一场的人和背景会被当首帧带进新场景 —— 天眼风水师第一集 幕15 巷口 → 幕16
2003 考场闪回就踩了这个坑（首帧给的是巷口两人，正文却要求「考场空镜、空无一人」，
两个互斥指令，模型只能二选一）。

判据：取每幕 refs 里引用的 `type=scene` 资产编号集合，与**最近一个引用了场景的幕**比。
- 交集非空  → 同一场戏，补槽（正常接力）
- 零交集    → 换场景，**不补槽**（日志写明跟哪一幕断了）
- 任一侧为空 → 判不了（纯特写幕、老包没标 scene），保守按旧行为补槽

`--no-scene-aware` 可关掉，退回「除第一幕外全补」的老行为。

清理已补错的槽
--------------
场景感知只管新补的槽；老包里已经补错的槽，`_has_slot()` 一律跳过，碰不到。
所以另给一个 `--prune`：按同一套判据，把**换场景那几幕多出来的尾帧槽删掉**。

  python tools/add_tail_slots.py --prune --dry          # 先看会删哪些
  python tools/add_tail_slots.py --prune                # 真删（只删「需补」未填充的）

安全约束：
- 只删**位于 refs 末尾**的尾帧槽。不在末尾的一律警告不动 —— 删中间的槽会让后面整体前移，
  正文里的 `<Picture N>` 全部错位。
- 已填充成真实尾帧图（`图片N：上段尾帧（ACT-xx 末帧画面）`）的，默认不动，
  必须再加 `--prune-filled` 才删。因为这些幕多半已经出片，删槽会让指纹失效、触发重渲。

用法
----
  python tools/add_tail_slots.py                     # 处理当前打开的剧集（config/current_episode.json）
  python tools/add_tail_slots.py --ep "D:/.../第九集"
  python tools/add_tail_slots.py --zip "包.zip"       # 输出 <原名>_tailslot.zip，原包不动
  python tools/add_tail_slots.py --dry               # 只预览，不落盘
  python tools/add_tail_slots.py --prune --dry       # 预览要删哪些跨场景槽
  python tools/add_tail_slots.py --prune             # 删掉它们
  python tools/add_tail_slots.py --no-scene-aware    # 退回老行为（全补）

幂等：已经有「需补」或含尾帧/首帧/续接/上段/上一幕的条目一律跳过，重复跑无副作用。
安全：改前自动备份为 `<json>.bak-tailslot-<时间戳>`；refs 已满 9 槽的幕只警告不动。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
import zipfile

TAIL_WORDS = ("尾帧", "首帧", "续接", "上段", "上一幕")
MAX_REFS = 9
PENDING = "需补：上段尾帧"
HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)

_REF_NUM = re.compile(r"图片\s*(\d+)")


def _cfg_root() -> str | None:
    p = os.path.join(APP, "config", "current_episode.json")
    if not os.path.isfile(p):
        return None
    try:
        return json.load(open(p, encoding="utf-8")).get("root")
    except Exception:
        return None


def _has_slot(act: dict) -> bool:
    for r in act.get("refs") or []:
        s = str(r)
        if s.startswith("需补") or any(w in s for w in TAIL_WORDS):
            return True
    return False


def _is_tail(r) -> bool:
    s = str(r)
    return s.startswith("需补") or any(w in s for w in TAIL_WORDS)


def _scene_keys(data: dict) -> set[str]:
    """assets_meta 里 type=scene 的编号集合。dict 与 list 两种结构都吃。"""
    am = data.get("assets_meta") or {}
    out: set[str] = set()
    if isinstance(am, dict):
        for k, v in am.items():
            if isinstance(v, dict) and str(v.get("type")) == "scene":
                out.add(str(k))
    elif isinstance(am, list):
        for i, v in enumerate(am):
            if isinstance(v, dict) and str(v.get("type")) == "scene":
                out.add(str(v.get("key") or ("图片%d" % (i + 1))))
    return out


def _ref_pics(refs) -> set[str]:
    """refs 里出现的所有「图片N」编号。"""
    out: set[str] = set()
    for r in refs or []:
        m = _REF_NUM.search(str(r))
        if m:
            out.add("图片" + m.group(1))
    return out


def process_data(data: dict, dry: bool = False, mode: str = "add",
                 scene_aware: bool = True, prune_filled: bool = False
                 ) -> tuple[list[tuple[int, str, str]], bool]:
    """处理一部剧集的数据。返回 ([(幕号, 状态, 说明)], 是否有实际改动)。

    状态：add / drop / keep / skip / warn
      add  = 补了槽
      drop = 删了跨场景槽（仅 --prune）
      keep = 同场景，槽保留（仅 --prune，不算改动）
      skip = 有意跳过（链头、换场景不补、本来就没槽）
      warn = 想动但不敢动（槽满、槽不在末尾、已填充未授权）
    """
    acts = [a for a in (data.get("acts") or []) if isinstance(a, dict)]
    if not acts:
        return [], False
    order = sorted(acts, key=lambda a: int(a.get("no") or 0))
    head_no = int(order[0].get("no") or 0)
    scene_keys = _scene_keys(data) if scene_aware else set()

    rep: list[tuple[int, str, str]] = []
    changed = False
    last_scene: set[str] | None = None
    last_no = 0

    for a in order:
        no = int(a.get("no") or 0)
        refs = a.get("refs")
        if not isinstance(refs, list):
            rep.append((no, "skip", "没有 refs 数组"))
            continue

        cur = (_ref_pics(refs) & scene_keys) if scene_aware else set()
        # 只跟「最近一个引用了场景的幕」比：中间夹几幕纯特写不该算换场景
        switched = bool(scene_aware and cur and last_scene and not (cur & last_scene))

        if no == head_no:
            rep.append((no, "skip", "链头（全剧第一幕无上游）"))
            if cur:
                last_scene, last_no = cur, no
            continue

        if switched and mode == "add":
            rep.append((no, "skip", "换场景（与 ACT-%02d 场景零交集），不接尾帧" % last_no))
            if cur:
                last_scene, last_no = cur, no
            continue

        if mode == "prune":
            if not switched:
                rep.append((no, "keep", "同场景，保留"))
                if cur:
                    last_scene, last_no = cur, no
                continue
            idx = next((i for i, r in enumerate(refs) if _is_tail(r)), None)
            if idx is None:
                rep.append((no, "skip", "换场景，本来就没槽"))
                if cur:
                    last_scene, last_no = cur, no
                continue
            if idx != len(refs) - 1:
                rep.append((no, "warn",
                            "尾帧槽在第 %d 槽（不在末尾），删了会让后面错位，不动" % (idx + 1)))
                if cur:
                    last_scene, last_no = cur, no
                continue
            if not str(refs[idx]).startswith("需补") and not prune_filled:
                rep.append((no, "warn",
                            "已填充真实尾帧，删槽会触发重渲；要删加 --prune-filled"))
                if cur:
                    last_scene, last_no = cur, no
                continue
            if not dry:
                n0 = len(refs)
                refs.pop(idx)
                meta = a.get("refs_meta")
                if isinstance(meta, list) and len(meta) == n0:
                    meta.pop(idx)
                changed = True
            rep.append((no, "drop", "换场景（与 ACT-%02d 零交集）→ 删槽" % last_no))
            if cur:
                last_scene, last_no = cur, no
            continue

        # mode == "add"
        if _has_slot(a):
            rep.append((no, "skip", "已有尾帧槽"))
            if cur:
                last_scene, last_no = cur, no
            continue
        if len(refs) >= MAX_REFS:
            rep.append((no, "warn", "refs 已满 %d 槽，加不进去" % MAX_REFS))
            if cur:
                last_scene, last_no = cur, no
            continue
        n0 = len(refs)
        if not dry:
            refs.append(PENDING)
            meta = a.get("refs_meta")
            if isinstance(meta, list) and len(meta) == n0:
                meta.append({"slot": n0 + 1, "key": "需补",
                             "role": "tailframe", "note": "上段尾帧"})
            changed = True
        rep.append((no, "add", "%d 槽 → %d 槽" % (n0, n0 + 1)))
        if cur:
            last_scene, last_no = cur, no

    return rep, changed


def _dump(data: dict, crlf: bool = False) -> bytes:
    """与工作台导出的格式保持一致：1 空格缩进、中文不转义、结尾不带换行。

    `crlf` 沿用原文件的换行符——工作台导出的 JSON 是 CRLF，写成 LF 会让整文件 diff 全红，
    虽然语义不变，但以后想比对原始包或做版本回滚会很难看。
    """
    s = json.dumps(data, ensure_ascii=False, indent=1)
    if crlf:
        s = s.replace("\n", "\r\n")
    return s.encode("utf-8")


def _is_crlf(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return b"\r\n" in f.read(4096)
    except Exception:
        return False


def _print_report(name: str, rep: list[tuple[int, str, str]],
                  mode: str = "add") -> tuple[int, int, int]:
    """打印一份报告，返回 (add, drop, warn) 计数。"""
    add = [r for r in rep if r[1] == "add"]
    drop = [r for r in rep if r[1] == "drop"]
    warn = [r for r in rep if r[1] == "warn"]
    keep = [r for r in rep if r[1] == "keep"]
    skip_sw = [r for r in rep if r[1] == "skip" and "换场景" in r[2]]
    skip_has = [r for r in rep if r[1] == "skip" and "已有" in r[2]]
    skip_head = [r for r in rep if r[1] == "skip" and "链头" in r[2]]
    skip_rest = [r for r in rep if r[1] == "skip"
                 and "换场景" not in r[2] and "已有" not in r[2] and "链头" not in r[2]]

    print("  %s" % name)
    if add:
        print("    补槽 %d 幕：%s" % (
            len(add), ", ".join("ACT-%02d" % r[0] for r in add[:12]) +
            (" …" if len(add) > 12 else "")))
    if drop:
        print("    断尾帧 %d 幕：%s" % (
            len(drop), ", ".join("ACT-%02d" % r[0] for r in drop[:12]) +
            (" …" if len(drop) > 12 else "")))
    if skip_head:
        print("    链头 %d 幕（%s，无需上游）" % (
            len(skip_head), ", ".join("ACT-%02d" % r[0] for r in skip_head)))
    if skip_sw:
        print("    换场景跳过 %d 幕：%s" % (
            len(skip_sw), ", ".join("ACT-%02d" % r[0] for r in skip_sw[:12]) +
            (" …" if len(skip_sw) > 12 else "")))
    if mode == "prune" and keep:
        print("    同场景保留 %d 幕" % len(keep))
    if skip_has:
        print("    已有尾帧槽 %d 幕（跳过）" % len(skip_has))
    if skip_rest:
        for r in skip_rest:
            print("    · ACT-%02d 跳过：%s" % (r[0], r[2]))
    if warn:
        for r in warn:
            print("    ⚠ ACT-%02d %s" % (r[0], r[2]))
    return len(add), len(drop), len(warn)


def run_dir(ep: str, dry: bool, mode: str, scene_aware: bool,
            prune_filled: bool) -> tuple[int, int, int, int]:
    """返回 (补槽数, 删槽数, 警告数, 写入文件数)。"""
    if not os.path.isdir(ep):
        print("目录不存在：%s" % ep)
        return 0, 0, 0, 0
    jsons = []
    for fn in sorted(os.listdir(ep)):
        if not fn.lower().endswith(".json") or ".bak" in fn:
            continue
        jsons.append(os.path.join(ep, fn))
    if not jsons:
        print("目录里没有 .json：%s" % ep)
        return 0, 0, 0, 0
    tot_add = tot_drop = tot_warn = tot_file = 0
    stamp = time.strftime("%Y%m%d_%H%M%S")
    for p in jsons:
        try:
            data = json.load(open(p, encoding="utf-8-sig"))
        except Exception as e:
            print("  %s 读取失败：%s" % (os.path.basename(p), e))
            continue
        if not (data.get("acts") or []):
            continue
        rep, changed = process_data(data, dry=dry, mode=mode,
                                    scene_aware=scene_aware,
                                    prune_filled=prune_filled)
        a, d, w = _print_report(os.path.basename(p), rep, mode=mode)
        tot_add += a
        tot_drop += d
        tot_warn += w
        if changed and not dry:
            # 先取换行符与字节再开文件：`open(p, "wb")` 一进 with 就把文件截断了，
            # 如果写成 open(...).write(_dump(..., crlf=_is_crlf(p))) 会读到空文件、CRLF 判定失败。
            crlf = _is_crlf(p)
            blob = _dump(data, crlf=crlf)
            shutil.copy2(p, "%s.bak-tailslot-%s" % (p, stamp))
            with open(p, "wb") as f:
                f.write(blob)
            tot_file += 1
    return tot_add, tot_drop, tot_warn, tot_file


def _zip_name(info: zipfile.ZipInfo) -> str:
    n = info.filename
    if not info.flag_bits & 0x800:
        try:
            n = n.encode("cp437").decode("gbk")
        except Exception:
            pass
    return n


def run_zip(zpath: str, dry: bool, mode: str, scene_aware: bool,
            prune_filled: bool) -> tuple[int, int, int, int]:
    if not os.path.isfile(zpath):
        print("包不存在：%s" % zpath)
        return 0, 0, 0, 0
    with zipfile.ZipFile(zpath) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        payload: dict[str, bytes] = {}
        hits = 0
        tot_add = tot_drop = tot_warn = 0
        for info in infos:
            raw = zf.read(info)
            key = info.filename
            name = _zip_name(info)
            if not name.lower().endswith(".json"):
                payload[key] = raw
                continue
            try:
                data = json.loads(raw.decode("utf-8-sig"))
            except Exception:
                payload[key] = raw
                continue
            if not (data.get("acts") or []):
                payload[key] = raw
                continue
            rep, changed = process_data(data, dry=dry, mode=mode,
                                        scene_aware=scene_aware,
                                        prune_filled=prune_filled)
            a, d, w = _print_report(name, rep, mode=mode)
            tot_add += a
            tot_drop += d
            tot_warn += w
            if changed and not dry:
                payload[key] = _dump(data, crlf=b"\r\n" in raw[:4096])
                hits += 1
            else:
                payload[key] = raw
        if dry or not hits:
            return tot_add, tot_drop, tot_warn, 0
        dst = os.path.splitext(zpath)[0] + "_tailslot.zip"
        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as out:
            for info in infos:
                out.writestr(info, payload[info.filename])
        print("\n已写出：%s" % dst)
        print("原包未改动：%s" % zpath)
        return tot_add, tot_drop, tot_warn, hits


def main() -> int:
    ap = argparse.ArgumentParser(
        description="给分镜每幕 refs 末尾补「需补：上段尾帧」，恢复工作台尾帧接力；"
                    "默认按场景切换自动跳过（跨场景不接尾帧）")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--ep", help="剧集目录（含 *.json 与 assets/）")
    g.add_argument("--zip", help="分镜包 zip（输出 <原名>_tailslot.zip）")
    ap.add_argument("--dry", action="store_true", help="只预览，不改文件")
    ap.add_argument("--prune", action="store_true",
                    help="反向操作：删掉「跨场景却仍接尾帧」的多余槽（老包清理用）")
    ap.add_argument("--prune-filled", action="store_true",
                    help="配合 --prune：连已填充真实尾帧的槽也删（会触发重渲）")
    ap.add_argument("--no-scene-aware", action="store_true",
                    help="关闭场景感知，退回「除第一幕外全补」的老行为")
    args = ap.parse_args()

    mode = "prune" if args.prune else "add"
    scene_aware = not args.no_scene_aware

    target = args.ep
    if not args.zip and not target:
        target = _cfg_root()
        if target:
            print("当前剧集（config/current_episode.json）：%s" % target)
    if not args.zip and not target:
        print("没指定剧集，也读不到 config/current_episode.json 的 root。用 --ep 或 --zip 指定。")
        return 2

    print("模式：%s｜场景感知：%s\n" % (
        "预览（不落盘）" if args.dry else "写入",
        "开" if scene_aware else "关"))
    if args.zip:
        add, drop, warn, files = run_zip(args.zip, args.dry, mode,
                                         scene_aware, args.prune_filled)
    else:
        add, drop, warn, files = run_dir(target, args.dry, mode,
                                         scene_aware, args.prune_filled)

    if mode == "prune":
        print("\n汇总：删槽 %d 幕｜补槽 %d 幕｜警告 %d 幕｜写入 %d 个文件"
              % (drop, add, warn, files))
        if drop and not args.dry:
            print("\n删槽后注意：")
            print("  1) 这些幕的指纹会变（prompt 没动、refs 少了尾帧），已出片的会被判过期重渲")
            print("  2) 工作台里重开该剧集，让服务读到新 JSON")
            print("  3) 想回滚：把同目录的 *.bak-tailslot-<时间戳> 改名盖回去")
    else:
        print("\n汇总：补槽 %d 幕｜警告 %d 幕｜写入 %d 个文件" % (add, warn, files))
        if add and not args.dry:
            print("\n下一步：")
            print("  1) 跑校验：python tools/check_package.py \"<剧集目录或 zip>\"")
            print("     —— 「需补」开头的槽在「图↔词对照」里会被跳过，不会报「传了不引用」")
            print("  2) 工作台里重开该剧集（或在分段衔接设置里确认「尾帧接力」为开）")
            print("  3) 先渲两幕试：日志里应出现「🖼 ACT-01 末帧已刷新 → ACT-02 尾帧槽：图片N」")
    return 0


if __name__ == "__main__":
    sys.exit(main())

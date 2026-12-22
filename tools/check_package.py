# -*- coding: utf-8 -*-
"""出包校验：豆包产出的 zip / 目录，导入前先跑一遍。

用法：
    python tools/check_package.py "路径\\xxx.zip"
    python tools/check_package.py "路径\\测试分镜_功能自检_v1"

校验的是「JSON + assets」这一套，不再涉及 HTML。
ERROR 会让导入后渲染出错或不出片，必须修；WARN 建议修。
退出码：0 = 没有 ERROR，1 = 有 ERROR。
"""
import os
import re
import sys
import json
import zipfile
import tempfile
import shutil

IMG_EXT = (".png", ".jpg", ".jpeg", ".webp")
MAX_REFS = 9


def _tc(s):
    p = [int(x) for x in re.findall(r"\d+", str(s or ""))[:3]]
    while len(p) < 3:
        p.append(0)
    return p[0] * 60 + p[1] + p[2] / 1000.0


def _zh_ratio(s):
    s = s or ""
    if not s:
        return 0.0
    zh = len(re.findall(r"[\u4e00-\u9fff]", s))
    return zh / float(len(s))


def _split_shots(p):
    """按 [Shot N] / [镜头N] 切成 {镜头号: 文本}；镜头 0 = 开场块（Frame continuity 等）。

    两种标记都要认：英文提示词写 `[Shot 1]`，中文提示词写 `[镜头1]`。
    """
    blocks, cur = {}, 0
    for part in re.split(r"(\[(?:Shot|镜头)\s*\d+\])", p or ""):
        m = re.match(r"\s*\[(?:Shot|镜头)\s*(\d+)\]", part)
        if m:
            cur = int(m.group(1))
            blocks.setdefault(cur, "")
        else:
            blocks[cur] = blocks.get(cur, "") + part
    return blocks


def _subject_source(p):
    """{<Subject N> 的编号: 它定义行里的 <Picture X> 编号}（没有则为 None）。"""
    out = {}
    sd = re.search(r"subject_definitions:(.*?)(?:\n(?:summary|retention_analysis|"
                   r"detailed_description)\s*:|$)", p or "", re.S)
    if not sd:
        return out
    for line in sd.group(1).split("\n"):
        m = re.search(r"<Subject\s*(\d+)>", line)
        if not m:
            continue
        p2 = re.search(r"<Picture\s*(\d+)>", line)
        out[int(m.group(1))] = int(p2.group(1)) if p2 else None
    return out


def _subject_desc(p):
    """{<Subject N> 编号: 它在 subject_definitions 里的描述文本}（已去掉 `from <Picture X>`）。"""
    out = {}
    sd = re.search(r"subject_definitions:(.*?)(?:\n(?:summary|retention_analysis|"
                   r"detailed_description)\s*:|$)", p or "", re.S)
    if not sd:
        return out
    for line in sd.group(1).split("\n"):
        m = re.search(r"<Subject\s*(\d+)>", line)
        if not m:
            continue
        parts = re.split(r"<Subject\s*\d+>\s*:", line, 1)
        txt = parts[1] if len(parts) > 1 else ""
        txt = re.sub(r"[,，]?\s*from\s*<Picture\s*\d+>", "", txt, flags=re.I)
        txt = re.sub(r"^[-*]\s*", "", txt).strip()
        if txt:
            out[int(m.group(1))] = txt
    return out


def _slot_named(prompt, refs, n, slot=None):
    """`<Picture n>` 的描述里有没有点名 refs 第 `slot` 槽的用途（默认 slot=n）。

    refs 形如「图片4：林间空地」，用途名取冒号之后（去掉括号补充）。
    只看该标签所在的这一行（加前一行，防换行断句），并把 `<...>` 标签剥掉再比。
    用**二字片段交集**判相关，不要求整串相同 —— 实测分镜里有这些写法：
        refs 用途「战术背包」    上下文「从<Picture 2>军绿背包里摸出」 → 命中「背包」
        refs 用途「…双人同框关键帧」上下文「林间空地双人站位构图」      → 命中「双人」

    用途：本幕 refs 里恰好存在同名资产号时，用来区分「作者写的是槽位号」还是「资产号」，
    避免把正确写法误判成指错图（v3.51 里这种假 ERROR 有上百条）。

    `n` 与 `slot` 分开是为了做反向证据：`_slot_named(p, refs, 3, 1)` = 「写在 <Picture 3>
    那行的描述，是不是在说第 1 槽的东西」——是，就说明作者按资产号写的（资产3 在第1槽）。
    """
    slot = n if slot is None else slot
    if slot < 1 or slot > len(refs):
        return False
    name = str(refs[slot - 1]).split("：")[-1].split(":")[-1].strip()
    name = re.split(r"[（(]", name)[0].strip()
    if len(name) < 2:
        return False
    grams = {name[i:i + 2] for i in range(len(name) - 1)}
    lines = (prompt or "").split("\n")
    for i, ln in enumerate(lines):
        if re.search(r"<Picture\s*%d\s*>" % n, ln):
            ctx = re.sub(r"<[^>]*>", "", (lines[i - 1] if i else "") + "\n" + ln)
            cg = {ctx[j:j + 2] for j in range(len(ctx) - 1)}
            if grams & cg:
                return True
    return False


def _ref_map(act, prompt, assets):
    """一幕的「槽位 → 图片 → 提示词引用」对照表。

    兼容两套写法：英文 `<Picture N>` 与中文 `@图片N`，二者都按**槽位号**解释。
    返回 [ {slot, key, asset_no, file, usage, role, direct, subjects, desc, shots} ]
    """
    refs = act.get("refs") or []
    rmeta = act.get("refs_meta") or []
    p = prompt or ""
    if not refs:
        return []
    is_en = "<Picture" in p
    # 中文提示词常不写 [镜头N]，整幕就是一条连续镜头 —— 此时「出现在哪些镜头」无意义
    single = not re.search(r"\[(?:Shot|镜头)\s*\d+\]", p)
    shots = _split_shots(p)
    subj_src = _subject_source(p)
    subj_desc = _subject_desc(p)
    shot_hits = {}
    for n, txt in shots.items():
        shot_hits[n] = (
            set(int(x) for x in re.findall(r"<Picture\s*(\d+)>", txt)),
            set(int(x) for x in re.findall(r"<Subject\s*(\d+)>", txt)),
            set(int(x) for x in re.findall(r"@图片\s*(\d+)", txt)),
        )
    rows = []
    for idx, r in enumerate(refs):
        s = idx + 1
        r = str(r)
        if r.startswith("需补"):
            continue
        key = r.split("：")[0].split(":")[0].strip()
        usage = ""
        if "：" in r:
            usage = r.split("：", 1)[1].strip()
        elif ":" in r:
            usage = r.split(":", 1)[1].strip()
        m = re.match(r"\s*图片\s*(\d+)", key)
        asset_no = int(m.group(1)) if m else None
        role = ""
        if idx < len(rmeta) and isinstance(rmeta[idx], dict):
            role = str(rmeta[idx].get("role") or "")
            usage = usage or str(rmeta[idx].get("note") or "")
        # 尾帧槽：由 init_tail_frame_img（位置参数 32）单独喂给 H3，**不需要**在正文里写
        # <Picture N>。它填完后 refs 会变成「图片17：上段尾帧（ACT-01 末帧画面）」，
        # 不再以「需补」开头，会被当成普通槽 → 每幕必报一条「第N槽没有任何引用」的假 ERROR。
        is_tail = ("tail" in role.lower()) or any(
            w in (r + usage) for w in ("尾帧", "首帧", "续接", "上段", "上一幕"))
        direct = len(re.findall(r"<Picture\s*%d>" % s, p)) if is_en else \
            len(re.findall(r"@图片\s*%d\b" % s, p))
        subs = sorted(k for k, v in subj_src.items() if v == s)
        # 提示词把这个槽位描述成了什么 —— 与 refs 声明的用途对照，一眼看出错位
        desc = subj_desc.get(subs[0], "") if subs else ""
        if not desc:
            mz = re.search(r"@图片\s*%d\b[^。；\n]{0,30}" % s, p)
            if mz:
                desc = mz.group(0)
        in_shots = []
        for n in sorted(shots):
            if n == 0:
                continue
            ps, ss, zs = shot_hits[n]
            if (s in ps) or (s in zs) or any(k in ss for k in subs):
                in_shots.append(n)
        rows.append({"slot": s, "key": key, "asset_no": asset_no,
                     "file": assets.get(key) or "", "usage": usage,
                     "role": role, "direct": direct, "subjects": subs,
                     "desc": desc, "shots": in_shots, "single": single,
                     "tail": is_tail})
    return rows


def _read_zip(zpath, tmp):
    with zipfile.ZipFile(zpath) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            n = info.filename
            if not info.flag_bits & 0x800:
                try:
                    n = n.encode("cp437").decode("gbk")
                except Exception:
                    pass
            n = n.replace("\\", "/").lstrip("/")
            if n.startswith("__MACOSX") or "/__MACOSX/" in n or ".." in n.split("/"):
                continue
            dst = os.path.join(tmp, n)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with zf.open(info) as src, open(dst, "wb") as out:
                shutil.copyfileobj(src, out)
    entries = [e for e in os.listdir(tmp) if not e.startswith(".")]
    if len(entries) == 1 and os.path.isdir(os.path.join(tmp, entries[0])):
        return os.path.join(tmp, entries[0])
    return tmp


def _pick_json(root):
    best = None
    for dp, dirs, fs in os.walk(root):
        dirs[:] = [d for d in dirs if d.lower() not in ("backups", "__pycache__")]
        for f in fs:
            if not f.lower().endswith(".json") or ".bak" in f.lower():
                continue
            p = os.path.join(dp, f)
            try:
                d = json.load(open(p, encoding="utf-8"))
            except Exception:
                continue
            # acts 必须是数组才是分镜；导出包里 package.json 也有个 "acts": 40（整数），
            # 只判真值会把它当分镜，后面 enumerate(int) 直接崩
            if isinstance(d, dict) and isinstance(d.get("acts"), list) and d["acts"]:
                best = (p, d)
                break
        if best:
            break
    return best or (None, None)


def check(root):
    E, W = [], []
    jpath, data = _pick_json(root)
    if not data:
        return ["找不到含 acts 的分镜 JSON（包根目录或 assets 旁边都行）"], [], {}, None

    adir = os.path.join(os.path.dirname(jpath), "assets")
    if not os.path.isdir(adir):
        adir = os.path.join(root, "assets")
    files = {}
    if os.path.isdir(adir):
        for n in os.listdir(adir):
            if n.lower().endswith(IMG_EXT):
                files[n.lower()] = os.path.join(adir, n)
    else:
        E.append("没有 assets/ 目录（参考图只能靠它）")

    assets = data.get("assets") if isinstance(data.get("assets"), dict) else {}
    ameta = data.get("assets_meta") if isinstance(data.get("assets_meta"), dict) else {}
    if not assets:
        E.append("JSON 缺 assets 映射（key → 文件名）")
    for k, fn in assets.items():
        p = os.path.join(adir, str(fn))
        if not os.path.isfile(p):
            alt = files.get(str(fn).lower()) or files.get(
                (os.path.splitext(str(fn))[0] + ".png").lower())
            if alt:
                W.append("assets[%s]=%s 扩展名对不上，实际是 %s（导入会自动纠）"
                         % (k, fn, os.path.basename(alt)))
            else:
                E.append("assets[%s]=%s 文件不存在" % (k, fn))
    for k in ameta:
        if k not in assets:
            W.append("assets_meta 里的 %s 不在 assets 映射里" % k)

    # ---- 资产编号自洽：拆卡/插卡后最容易只改一半（见规格第八节）----
    _nums = []
    for k in assets:
        mk = re.match(r"^图片\s*(\d+)$", str(k).strip())
        if mk:
            _nums.append(int(mk.group(1)))
    if _nums and sorted(_nums) != list(range(min(_nums), max(_nums) + 1)):
        _miss = sorted(set(range(min(_nums), max(_nums) + 1)) - set(_nums))
        W.append("assets 的「图片N」编号不连续，缺 %s —— 拆卡/删图后重排过？"
                 "重排必须全剧重映射，否则各幕 refs 会指到别的资产"
                 % ("、".join("图片%d" % x for x in _miss[:6])))
    for k, fn in assets.items():
        mk = re.match(r"^图片\s*(\d+)$", str(k).strip())
        mf = re.match(r"^图片\s*(\d+)", os.path.basename(str(fn)).strip())
        if mk and mf and mk.group(1) != mf.group(1):
            E.append("assets[%s] 指向的文件是 %s —— 编号与文件名不一致，"
                     "说明重映射只改了一半（key 改了、文件没换）" % (k, fn))

    acts = data.get("acts") or []
    if not acts:
        E.append("acts 为空")

    nos, groups, bodies, refmaps = [], {}, {}, []
    for i, a in enumerate(acts):
        no = a.get("no")
        tag = "第%d个幕" % (i + 1) if no in (None, "") else "ACT-%02d" % int(no)
        if not isinstance(no, int):
            E.append("%s 缺整数 no" % tag)
        else:
            nos.append(no)

        p = (a.get("prompt") or "").strip()
        if not p:
            E.append("%s 提示词为空" % tag)
        # 不再要求中文：H3 的文本编码器是 qwen3vl_32b，英文提示词实测可用，
        # 之前的「中文占比」规则会把一整套英文分镜刷出几十条无意义 WARN。
        body = re.sub(r"^【[^】]*】", "", p)
        body = re.sub(r"\s+", "", body)
        if body:
            bodies.setdefault(body, []).append(tag)

        st, en = _tc(a.get("start")), _tc(a.get("end"))
        d = en - st
        if d <= 0:
            E.append("%s 时间码无效（end 必须大于 start）" % tag)

        # ---- 排版与新规检查（2026-10-23 加）----
        # 1. 斜杠并列：中文提示词里 A/B/C 应写成 A、B、C。
        #    技术标记（<Picture 1> / <Subject 1>）、URL、路径不算。
        for _ln in p.split("\n"):
            if "/" not in _ln or re.search(r"<\s*(Picture|Subject)|https?://|[A-Za-z]:\\", _ln):
                continue
            if re.search(r"[\u4e00-\u9fa5][^\s]{0,14}/[^\s]{0,14}[\u4e00-\u9fa5]", _ln):
                W.append("%s 提示词里用斜杠并列，应改用顿号「、」：%s"
                         % (tag, _ln.strip()[:56]))
                break

        # 2. 镜头数：5 秒幕文戏要 4 个 [Shot]，武戏要 5 个时间片。
        #    武戏判据是【运镜规格】/【状态锁定】或「N—N 秒：」时间片写法。
        if d > 0:
            _wu = bool(re.search(r"【运镜规格】|【状态锁定】", p)) or \
                  bool(re.search(r"\d+\.?\d*\s*[—\-~～]\s*\d+\.?\d*\s*秒\s*[：:]", p))
            if _wu:
                _slots = len(re.findall(r"\d+\.?\d*\s*[—\-~～]\s*\d+\.?\d*\s*秒\s*[：:]", p))
                _need = 5 if d <= 6.5 else (6 if d <= 12.5 else 7)
                if _slots < _need:
                    W.append("%s 武戏只有 %d 个时间片，%.0f 秒幕至少要 %d 个"
                             "（0—1 起势、1—2 接触、2—3 反制、3—4 位移破坏、4—5 收束）"
                             % (tag, _slots, d, _need))
            else:
                _shots = len(re.findall(r"\[Shot\s*\d+\]", p))
                _need = 4 if d <= 6.5 else (5 if d <= 9.5 else (6 if d <= 12.5 else 7))
                if _shots < _need:
                    W.append("%s 只有 %d 个 [Shot]，%.0f 秒幕至少要 %d 个"
                             "（每镜约 1.2–1.5 秒，带台词的镜不得短于 1.5 秒）"
                             % (tag, _shots, d, _need))
        elif d > 30:
            # 时长由 132 Float(Duration) 注入，任意秒数都能出片；
            # 只是超过 30 秒单幕耗时极长（15 秒约 15 分钟），提醒一下
            W.append("%s 时长 %.1fs，单幕偏长（15 秒约 15 分钟，30 秒以上建议拆幕）" % (tag, d))

        # 3. 尾帧槽必须在正文里有落点（2026-10-25 加）
        #    本地工作流 config/minimax_api_workflow.json 没有首帧通道，尾帧图只是
        #    第 N 张 ref_image。正文不引用它，模型就在没有位置约束的情况下把它画到
        #    运动收敛的结尾 —— 表现为「每条视频末尾重现同一张尾帧图」。
        _tail_slot = 0
        for _i, _r in enumerate(a.get("refs") or [], 1):
            if "尾帧" in str(_r):
                _tail_slot = _i
        if _tail_slot:
            _pic_hit = re.search(r"<\s*Picture\s*%d\s*>" % _tail_slot, p)
            _at_hit = re.search(r"@\s*图片\s*%d(?!\d)" % _tail_slot, p)
            if not (_pic_hit or _at_hit):
                W.append("%s 尾帧在第 %d 槽，但正文既没有 <Picture %d> 也没有 @图片%d 指向它"
                         "（会变成无约束参考图，被画到片尾）"
                         % (tag, _tail_slot, _tail_slot, _tail_slot))
            if "末帧保持" in p:
                W.append("%s 有尾帧槽又写了「末帧保持」，结尾容易把尾帧图定格重现；"
                         "建议只在本段最后一幕保留" % tag)

        g = a.get("group")
        if not isinstance(g, int):
            W.append("%s 缺 group（导入会按【组N】前缀或每 4 幕一段兜底）" % tag)
        else:
            groups[g] = groups.get(g, 0) + 1

        refs = a.get("refs") or []
        if len(refs) > MAX_REFS:
            E.append("%s 参考图 %d 张，超过渲染上限 %d" % (tag, len(refs), MAX_REFS))
        for r in refs:
            r = str(r)
            if r.startswith("需补"):
                continue
            if "：" not in r and ":" not in r:
                W.append("%s 参考图「%s」没写成分隔格式「图片N：用途说明」" % (tag, r[:16]))
                continue
            k = r.split("：")[0].split(":")[0].strip()
            if k not in assets:
                E.append("%s 引用了 %s，但 assets 里没有这个 key" % (tag, k))
            elif i == 0 and k not in ameta:
                W.append("assets_meta 缺 %s 的类型（character/scene/prop）" % k)

        # ---- 编号自洽：refs / refs_meta / <Picture N> 三处必须对得上 ----
        # 拆卡会让槽位号整体后移，只改其中一处就是静默错位（人脸串、图白传）。
        rmeta = a.get("refs_meta") or []
        if rmeta:
            if len(rmeta) != len(refs):
                W.append("%s refs_meta %d 项、refs %d 项，长度不等 —— "
                         "拆卡后 refs 加了项、refs_meta 没跟着加？"
                         % (tag, len(rmeta), len(refs)))
            for _i, _m in enumerate(rmeta):
                if not isinstance(_m, dict):
                    continue
                _s = _m.get("slot")
                if isinstance(_s, int) and _s != _i + 1:
                    W.append("%s refs_meta 第%d项 slot=%d（应为 %d）—— 槽位没按顺序重编"
                             % (tag, _i + 1, _s, _i + 1))
                if _i < len(refs):
                    _rk = str(refs[_i]).split("：")[0].split(":")[0].strip()
                    _mk = str(_m.get("key") or "").strip()
                    if _mk and not _rk.startswith("需补") and _mk != _rk:
                        E.append("%s refs_meta 第%d项 key=%s，但 refs 同位置是 %s —— "
                                 "槽位映射错位，这幕会拿错图" % (tag, _i + 1, _mk, _rk))
        # 注：`<Picture N>` 越界由下面「六段结构」里的「悬空」WARN 负责，这里不重复报。

        # ---- 图↔词对照：每个槽位（1..N，上限 9）都必须在提示词里被点名 ----
        # 只查「提示词确实在用 <Picture N> / @图片N」的幕；整幕一处引用都没有的，
        # 由下面的 WARN 统一提示，避免逐槽刷屏。
        if refs and p:
            rows = _ref_map(a, p, assets)
            refmaps.append((tag, rows))
            if rows:
                touched = [r for r in rows if r["direct"] > 0 or r["subjects"]]
                if not touched:
                    W.append("%s 传了 %d 张参考图，但提示词里一处 <Picture N> / @图片N 都没有"
                             "——全部白传，且它们的背景会污染成片" % (tag, len(rows)))
                else:
                    for r in rows:
                        if r["direct"] == 0 and not r["subjects"]:
                            if r.get("tail"):
                                # 尾帧槽走位置参数 32，正文写不写 <Picture N> 都不影响它生效
                                continue
                            E.append("%s 第%d槽（%s·%s）在提示词里没有任何引用："
                                     "subject_definitions 没写 `from <Picture %d>`，正文也没出现"
                                     " <Picture %d>。传了不引用 = 白传，且它的背景"
                                     "（白底/影棚底）会被带进成片"
                                     % (tag, r["slot"], r["key"],
                                        (r["usage"] or "无用途说明")[:14], r["slot"], r["slot"]))

        if a.get("dialogue"):
            dl = a["dialogue"]
            if not isinstance(dl, list):
                E.append("%s dialogue 必须是数组" % tag)
            else:
                for x in dl:
                    if isinstance(x, dict) and not x.get("speaker"):
                        W.append("%s 有台词没写说话人" % tag)

        # ---- 提示词结构检查（官方 Ref2VA 六段，英文格式才查）----
        if re.search(r"subject_definitions|<Subject\s*\d+>", p):
            sd = re.search(r"subject_definitions:(.*?)(?:\n(?:summary|retention_analysis|detailed_description)\s*:|$)",
                           p, re.S)
            if sd:
                defs_txt = sd.group(1)
            else:
                # 中文分镜常直接以 <Subject1>… 开头，压根没有 subject_definitions: 这个段名。
                # 旧逻辑这时拿到空串 → defined 为空 → 把正文用到的每个 Subject 都报成"未定义"，
                # v3.51 一次报出上百条假 ERROR。定义区按「第一个 [Shot / 人物站位 / 【禁止项】 之前」取。
                _cut = len(p)
                for _mark in ("[Shot", "[Shot ", "人物站位", "【禁止项】"):
                    _i = p.find(_mark)
                    if _i > 0:
                        _cut = min(_cut, _i)
                defs_txt = p[:_cut]
            defined = set(int(x) for x in re.findall(r"<Subject\s*(\d+)>", defs_txt))
            # 判据放宽：中文分镜常把最后一个 Subject 的介绍写在 [Shot] 之后
            # （实测 ACT-10 的 <Subject 5> 定义在第 15 行，位于 Shot 之后），
            # 只要「提到 Subject N 的某一行有实打实的描述（剥掉标签后 ≥12 字）」就算定义过，
            # 否则这条会把正常写法成片地报成"未定义"。
            for _ln in p.split("\n"):
                for _n in re.findall(r"<Subject\s*(\d+)>", _ln):
                    if len(re.sub(r"<[^>]*>", "", _ln).strip()) >= 12:
                        defined.add(int(_n))
            used = set(int(x) for x in re.findall(r"<Subject\s*(\d+)>", p))
            # 1. 正文用了没定义的 Subject
            for n in sorted(used - defined):
                E.append("%s 正文用了 <Subject %d> 但 subject_definitions 里没定义" % (tag, n))
            # 2. 定义了没用的 Subject（传了白传，还会反向污染——白底产品图会把影棚底带进成片）
            for n in sorted(defined - used):
                W.append("%s <Subject %d> 定义了但正文从没引用（这张参考图白传；"
                         "白底/产品图还会把它的背景带进成片）" % (tag, n))
            # 3. retention_analysis 必须是逐标签保留声明，不是剧情摘要
            ra = re.search(r"retention_analysis:(.*?)(?:\n(?:detailed_description|overall_soundscape)\s*:|$)",
                           p, re.S)
            ra_txt = ra.group(1) if ra else ""
            if defined and not re.search(r"fully_preserved|partially_preserved|attribute_transfer|weak_reference",
                                         ra_txt):
                W.append("%s retention_analysis 没有四级标记（fully_preserved/partially_preserved/"
                         "attribute_transfer/weak_reference）——写成剧情摘要等于这整段零信息量" % tag)
            # 4. <Picture N> 编号口径：工作台对「界内」编号按槽位号解释，只有越界才按资产号兜底
            #    → 稀疏 refs 下沿用资产号会张冠李戴（实例：refs=[图片1,图片2,图片4,图片5]，
            #      写 <Picture 4> 想指枪，实际落进槽位 4 = 森林图）
            pic_nums = [int(x) for x in re.findall(r"<Picture\s*(\d+)>", p)]
            if pic_nums and refs:
                slot_of = {}
                for idx, r in enumerate(refs):
                    m = re.match(r"\s*图片\s*(\d+)", str(r))
                    if m:
                        slot_of[int(m.group(1))] = idx + 1
                for n in sorted(set(pic_nums)):
                    if n in slot_of and slot_of[n] != n:
                        # 本幕 refs 里恰好有个同名资产号，不代表作者写的是资产号。
                        # 判据分三条，越往后越保守 —— 假 ERROR 比漏报更伤：
                        #  ① 描述里点名「第 n 槽」的用途 → 按槽位写的，正确
                        #  ② 描述里点名「资产 n 所在那一槽」的用途 → 确凿的资产号写法，报错
                        #  ③ 两边都对不上 → 无法判定，不报。
                        #     （refs 写中文名「陆胜男角色卡」、提示词写英文名「Lu Shengnan」时
                        #      必然两边都对不上，旧版在这里给整套分镜刷 26 条假 ERROR。）
                        if n <= len(refs) and _slot_named(p, refs, n):
                            continue
                        if n <= len(refs):
                            if _slot_named(p, refs, n, slot_of[n]):
                                E.append("%s <Picture %d> 是资产号写法：本幕第 %d 槽才是图片%d。"
                                         "工作台只对越界编号按资产号纠错，界内按槽位号解释 → 这个引用会指错图"
                                         % (tag, n, slot_of[n], n))
                        else:
                            W.append("%s <Picture %d> 用了资产号（本幕第 %d 槽），"
                                     "靠越界兜底纠正才蒙对——按槽位号写才稳"
                                     % (tag, n, slot_of[n]))
                    elif n not in slot_of and n > len(refs):
                        W.append("%s <Picture %d> 悬空：本幕 refs 里没有图片%d，也没有第 %d 槽"
                                 % (tag, n, n, n))

    if nos:
        if len(set(nos)) != len(nos):
            E.append("幕编号重复（no 必须唯一）")
        s = sorted(set(nos))
        if s != list(range(s[0], s[0] + len(s))):
            W.append("幕编号不连续：%s（能跑，但尾帧衔接按幕表顺序取上一幕）" % s)

    for b, where in bodies.items():
        if len(where) > 1:
            E.append("提示词正文完全重复：%s" % "、".join(where))

    if groups:
        cnt = sorted(set(groups.values()))
        if len(cnt) > 1:
            W.append("各段幕数不一致：%s" % dict(sorted(groups.items())))
        if sorted(groups.keys()) != list(range(1, len(groups) + 1)):
            W.append("段号不连续：%s" % sorted(groups.keys()))

    total = round(sum(max(0.0, _tc(a.get("end")) - _tc(a.get("start"))) for a in acts), 1)
    info = {"json": os.path.basename(jpath), "acts": len(acts),
            "segs": len(groups) or "-", "assets": len(assets), "total_sec": total,
            "assets_dir": adir, "refmaps": refmaps}
    return E, W, info, data


def _print_refmap(refmaps):
    """打印「槽位 → 图片 → 提示词引用」对照表，导入前肉眼核对用。"""
    if not refmaps:
        return
    print("\n== 图↔词对照（槽位 = 本幕 refs 的上传顺序，上限 9）==")
    print("  对照列：槽位 | 资产 | 文件 | 类型 | 对应 Subject | 出现在哪些镜头")
    print("  核对法：refs 用途 与 提示词描述 说的不一致 = 图和词对不上，必翻车")
    for tag, rows in refmaps:
        if not rows:
            continue
        print("\n  %s  %d 槽" % (tag, len(rows)))
        for r in rows:
            ok = (r["direct"] > 0 or r["subjects"])
            flag = "OK " if ok else "❌ "
            subj = "".join("<S%d>" % s for s in r["subjects"]) if r["subjects"] else "—"
            if r["shots"]:
                where = "Shot " + ",".join(str(x) for x in r["shots"])
            else:
                where = "单镜头" if r.get("single") else "—"
            print("    %s槽%-2d %-6s %-22s %-6s %-10s %s"
                  % (flag, r["slot"], r["key"], (r["file"] or "?")[:20],
                     r["role"] or "—", subj, where))
            if r["usage"]:
                print("        refs用途  ：%s" % r["usage"][:56])
            if r["desc"]:
                print("        提示词描述：%s" % r["desc"][:56])


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 0
    src = sys.argv[1]
    if not os.path.exists(src):
        print("路径不存在：%s" % src)
        return 1
    tmp = None
    try:
        root = src
        if os.path.isfile(src) and src.lower().endswith(".zip"):
            tmp = tempfile.mkdtemp(prefix="chk_pkg_")
            root = _read_zip(src, tmp)
        E, W, info, _ = check(root)
        print("== 出包校验 ==")
        if info:
            print("JSON      : %s" % info["json"])
            print("结构      : %s 段 / %s 幕 / %s 张资产 / 共 %ss"
                  % (info["segs"], info["acts"], info["assets"], info["total_sec"]))
            print("资产目录  : %s" % info["assets_dir"])
            _print_refmap(info.get("refmaps"))
        print("\nERROR %d / WARN %d" % (len(E), len(W)))
        for x in E:
            print("  [ERROR]", x)
        for x in W:
            print("  [WARN ]", x)
        if not E:
            print("\n✅ 可以导入")
        else:
            print("\n❌ 先修 ERROR 再导入")
        return 0 if not E else 1
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())

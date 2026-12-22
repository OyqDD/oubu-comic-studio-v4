# -*- coding: utf-8 -*-
"""造第二个测试包：2 段 × 3 幕 = 6 幕 / 30 秒（结构与 12 幕包完全不同）"""
import os, json, shutil, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "剧集", "测试分镜_功能自检_v1", "assets")
OUT = os.path.join(HERE, "..", "剧集")
NAME = "测试分镜_结构变更B"

data = {
    "meta": {"title": "测试分镜_结构变更B", "episode": 0, "acts": 6, "granularity": "5s"},
    "assets": {"图片%d" % i: "图片%d.png" % i for i in range(1, 5)},
    "assets_meta": {
        "图片1": {"name": "角色甲", "type": "character", "desc": "测试角色"},
        "图片2": {"name": "场景", "type": "scene", "desc": "测试场景"},
        "图片3": {"name": "道具", "type": "prop", "desc": "测试道具"},
        "图片4": {"name": "角色乙", "type": "character", "desc": "测试角色"},
    },
    "acts": [],
}

plan = [
    (1, "开场定场", ["图片2：场景环境定调", "图片1：角色甲站立在画面左侧"], "他推开门，屋里没开灯。", []),
    (1, "递进推近", ["图片1：角色甲手部特写", "图片3：道具被拿起"], "指尖停在半空。", []),
    (1, "情绪反转", ["图片1：角色甲面部近景", "图片2：窗外光影"], "他忽然笑了。", []),
    (2, "冲突起手", ["图片1：角色甲出拳", "图片4：角色乙格挡"], "", []),
    (2, "攻防交错", ["图片4：角色乙反击", "图片1：角色甲闪避", "需补：上段尾帧"], "", []),
    (2, "收束定格", ["图片1：角色甲定格", "图片2：场景全景"], "画面停在这一刻。", []),
]

for i, (g, title, refs, dlg, _x) in enumerate(plan):
    no = i + 1
    st = i * 5
    data["acts"].append({
        "no": no,
        "group": g,
        "title": "【组%02d·第%d/3幕】%s" % (g, i % 3 + 1, title),
        "start": "00:%02d.000" % st,
        "end": "00:%02d.000" % (st + 5),
        "prompt": "【组%02d·第%d/3幕·5s】%s。%s，画面稳定、光线连续、人物身份与服装与参考图一致。"
                  % (g, i % 3 + 1, title, dlg or "动作连贯"),
        "dialogue": ([{"speaker": "角色甲", "text": dlg}] if dlg else []),
        "refs": refs,
        "shots": [{"no": 1, "size": "中景", "angle": "平视", "move": "缓推"}],
    })

dest = os.path.join(OUT, NAME)
if os.path.exists(dest):
    shutil.rmtree(dest)
adir = os.path.join(dest, "assets")
os.makedirs(adir, exist_ok=True)
for n in sorted(os.listdir(SRC))[:4]:
    shutil.copy2(os.path.join(SRC, n), os.path.join(adir, n))

jpath = os.path.join(dest, "分镜圣经_结构变更B.json")
with open(jpath, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=1)

zpath = os.path.join(OUT, NAME + ".zip")
if os.path.exists(zpath):
    os.remove(zpath)
with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
    zf.write(jpath, os.path.join(NAME, os.path.basename(jpath)))
    for fn in sorted(os.listdir(adir)):
        zf.write(os.path.join(adir, fn), os.path.join(NAME, "assets", fn))

print("ZIP :", zpath)
print("幕数:", len(data["acts"]), "| 段:", 2, "| 资产:", len(data["assets"]))

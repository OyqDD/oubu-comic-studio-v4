# -*- coding: utf-8 -*-
"""tela 渲染桥 —— 与 ComfyUI 完全独立的第二条出片通道。

为什么单独写一套：
  ComfyUI 那条链是「整段工作流节点图 + /prompt + 轮询 /history」，工艺全在
  payload 里（双采、EasyCache、分采 LoRA 强度、首帧锚定钩子）。tela 是裸金属
  单二进制，CLI 一次出整段，参数是命令行开关，两边没有可复用的中间层。
  硬塞进 build_final_workflow 只会两边都坏。所以独立成 bridge。

与 ComfyUI 路线的差异（有意为之，不是缺陷）：
  · 单采。tela 没有「二采 denoise 0.2 细化」这个概念，一采就是成片。
  · LoRA 单一全局强度。没有一采/二采分强度。
  · 默认挂 Pika 6 步蒸馏 LoRA，6 步 lcm 采样，官方固定配方。
  · 8GB 卡必须 --vram-budget 流式，系统内存要够，spill 落 NVMe。

调用方式：tela render 一次一段，读 stdout 里 `render · ... · 5.2 s` 那行拿耗时。
"""
import os
import re
import json
import shutil
import subprocess
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)                       # redesign/rebuild-v4
CFG_PATH = os.path.join(ROOT, "config", "tela.json")

_TELA_HOME = os.path.join(ROOT, "tela")
DEFAULT = {
    # tela 安装根（bin/tela.exe 在其下）；可在 config/tela.json 或设置页覆盖
    "home": _TELA_HOME,
    # 模型根：tela 主根 + ComfyUI 只读回退
    "models": os.path.join(_TELA_HOME, "models"),
    "comfy_models": os.environ.get("COMFYUI_MODELS", ""),
    # 缓存与溢出
    "cache": os.path.join(_TELA_HOME, "cache"),
    "spill": os.path.join(_TELA_HOME, "spill"),
    "tmp": os.path.join(_TELA_HOME, "tmp"),
    "work": os.path.join(_TELA_HOME, "work"),
    "out_dir": os.path.join(_TELA_HOME, "out"),
    # 底模（裸文件名，走模型根解析）
    "checkpoint": "minimax-h3-ref2va-int4.safetensors",
    # 文本编码器（裸文件名，空/auto = tela 自动按底模挑 int8_convrot）。
    # 例：qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors（15.7GB；sm_86 无原生 FP4 会 dequant 到 bf16 回退）
    "text_encoder": "",
    # LoRA 链：按顺序串联，w 为全局强度
    "loras": [
        {"file": "pika_h3_flex_ref2va_v1_bf16.safetensors", "w": 1.0, "enabled": True},
    ],
    # 采样：Pika 官方固定配方
    "sampler": "lcm",
    "knots": "1.0,0.972973,0.923077,0.8,0.571429,0.333333,0.0",
    "steps": 6,
    "cfg": 1.0,
    # 量化：sm_86 只收 int8 / w4a8。auto = 不传 --quant，让 tela 按权重自动选
    # （INT8 底模 → int8，INT4 底模 → w4a8），这样换底模不用改这里。
    "quant_dit": "auto",
    "quant_attn": "int8",
    # 显存/内存预算
    "vram_budget": "6gb",
    # 主机内存预算：tela 用它决定多少权重块常驻内存、多少要落 NVMe。写成固定 8gb
    # 会把 32G 内存的机器硬压到 8G（日志里 reason=tight_host_ram → nvme_stream 就是它），
    # auto = 由 tela 按物理内存自己留余量。
    "ram_budget": "auto",
    # 按幕复用主链时的强度折算。1.0/2.0 = 完全照搬 ComfyUI 面板数值；
    # 默认 0.8/1.3 是 6 步蒸馏下的保守档（全强度叠加会冲掉蒸馏特性）。
    # 加速件单独封顶，Pika 面板值优先于链里的值。
    "combat_scale": 0.8,
    "combat_cap": 1.3,
    "accel_cap": 1.6,
    # 二采细化：一采成片当 --canvas，低 denoise 重采样一遍，audio 直接沿用一采片。
    # 不做 --mask/--facefix：工作台没有 mask 生成器，硬接只会出局部噪点。
    # 代价：DiT 跑满 6 步，单幕耗时接近翻倍；只对定稿幕开。
    "refine": False,
    # 二采 denoise：官方建议 0.55–0.75 保留 canvas 结构。实测 1 步 + 0.6 会出重影，
    # 二采至少 2 步（见 refine_steps）；denoise 取区间下沿更稳。
    "refine_denoise": 0.55,
    # 二采像素量（MP）：0 = 与一采相同；>0 时先把一采片 ffmpeg 放大到该像素量当 canvas，
    # 再以该尺寸二次采样（「低像素一采出结构 + 高像素二采补细节」）。
    "refine_mp": 1.0,
    # 二采步数：0 = 与一采相同；>0 时二采用独立步数（knots 按步数重采样，见 knots_for_steps）。
    # 1 步在 6 步 LCM 蒸馏模型上跳得太远（重影/糊），稳定档是 2 步。
    "refine_steps": 2,
    # 首/尾帧锚定（--first-frame / --last-frame）：由 server 在每次出片前临时塞进
    # cfg 副本，不持久化。路径必须是纯 ASCII（tela 读不了中文路径）。
    # first_frame = 上一幕末帧抽的锚定图，把第 0 帧钉死；last_frame 暂未接。
    "first_frame": "",
    "last_frame": "",
    # 多帧 keyframe 钉帧（--pins，latent 片段续接）：给每张 --ref 一个帧号（none = 不钉），
    # 逗号分隔、个数必须与最终 --ref 数量一一对应。由 server 在出片前临时塞进 cfg 副本：
    # 上一幕末 K 帧追加在真实参考图后面，对应帧号 0..K-1，等价于把整段末 K 帧编码成
    # 逐帧 keyframe latent。pins 含 0 号帧时不能同时传 --first-frame（tela 会拒）。
    "pins": "",
    # 出片后自动超分（Real-ESRGAN，见 core/video_sr.py）。默认关。
    #   sr_mode x2 = RealESRGAN_x2plus（0.6MP→2176x1216，实测 0.88s/帧，5s 段约 2 分钟）
    #           x4 = RealESRGAN_x4plus（→4352x2432，约 6.7s/帧 ≈ 14 分钟/段，慎用）
    # 只放大像素、不加细节；要真细节走 mp=1.5 原生生成。先二采、再超分。
    "sr": False,
    "sr_mode": "x2",
    # 可选覆盖（空 = 自动探测：环境变量 COMFYUI_MODELS / 常见 ComfyUI 安装目录）
    "sr_python": "",
    "sr_model_x2": "",
    "sr_model_x4": "",
    # 输出
    "crf": 18,
    "mp": 0.5,            # 一采像素量（MP），0.5 = 960x544 档
    "frames_per_sec": 24,
    # 音频：generate = 按 prompt 里的 <d>[Chinese]…</d> 与音色定义现场合成（H3 原生立体声）
    #       none = 静音。forced 只在有参考视频、要沿用其音轨时用，Ref2VA 无视频时不可用。
    "audio": "generate",
    # 可选：把参考图先复制成 ASCII 名（tela 读中文路径会失败）
    "ascii_refs": True,
}


def _load_cfg():
    cfg = dict(DEFAULT)
    try:
        if os.path.isfile(CFG_PATH):
            with open(CFG_PATH, encoding="utf-8") as f:
                raw = json.load(f) or {}
            for k, v in raw.items():
                if k in ("loras",) and not isinstance(v, list):
                    continue
                cfg[k] = v
    except Exception:
        pass
    return cfg


def _save_cfg(patch):
    cfg = _load_cfg()
    for k, v in (patch or {}).items():
        if k in DEFAULT:
            cfg[k] = v
    try:
        os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
        return cfg, ""
    except Exception as e:
        return cfg, str(e)


def tela_exe(cfg=None):
    cfg = cfg or _load_cfg()
    home = (cfg.get("home") or "").strip()
    for cand in (os.path.join(home, "bin", "tela.exe"),
                 os.path.join(home, "bin", "bin", "tela.exe"),
                 os.path.join(home, "tela.exe")):
        if os.path.isfile(cand):
            return cand
    p = shutil.which("tela")
    return p or ""


def _env(cfg):
    e = dict(os.environ)
    # Windows 上缺 SystemRoot/windir 时，子进程会无声无息地起不来（rc=5、零输出）。
    # 服务是以 nohup/后台方式拉起的，env 可能被裁剪，这里兜一层。
    tmpdir = (cfg.get("tmp") or os.path.join(cfg.get("home") or _TELA_HOME, "tmp")).replace("/", "\\")
    try:
        os.makedirs(tmpdir, exist_ok=True)
    except Exception:
        pass
    for k, dv in (("SystemRoot", r"C:\Windows"), ("windir", r"C:\Windows"),
                  ("TEMP", tmpdir), ("TMP", tmpdir)):
        if not e.get(k):
            e[k] = dv
    # 临时目录强制指到专属目录：系统 %TEMP% 被占满/无权限时，tela 起 ffmpeg
    # 会报 "media: ffprobe failed (status 5)"（5 = 拒绝访问），且日志里看不出原因。
    e["TEMP"] = tmpdir
    e["TMP"] = tmpdir
    e["TELA_OUTPUT_DIR"] = (cfg.get("out_dir") or os.path.join(cfg.get("home") or _TELA_HOME, "out")).replace("/", "\\")
    e["TELA_OVERWRITE"] = "1"
    # tela 用 env 而不是每次传 --models，才能同时吃到 tela 根和 ComfyUI 只读回退
    e["TELA_MODELS"] = (cfg.get("models") or "").replace("/", "\\")
    cm = (cfg.get("comfy_models") or "").strip()
    if cm:
        e["COMFYUI_MODELS"] = cm.replace("/", "\\")
    e["TELA_CACHE"] = (cfg.get("cache") or "").replace("/", "\\")
    return e


def probe(cfg=None, timeout=120):
    """跑 tela doctor，拿到 GPU/权重/ffmpeg 状态。返回 (ok, info)。

    必须用 `doctor --json`：纯文本 HUD 是走控制台设备写的，服务进程（无控制台、
    stdout 重定向到日志）里跑会一个字节都收不到，解析出来全是空。JSON 走 stdout。
    """
    cfg = cfg or _load_cfg()
    exe = tela_exe(cfg)
    if not exe:
        return False, {"why": "找不到 tela.exe，检查 config/tela.json 的 home"}
    try:
        r = subprocess.run([exe, "doctor", "--json"], capture_output=True, timeout=timeout,
                           env=_env(cfg))
    except Exception as e:
        return False, {"why": "doctor 执行失败：%s" % e}
    raw = (r.stdout or b"").decode("utf-8", "replace")
    info = {"raw": raw[:4000], "gpu": "", "supported": False,
            "checkpoints": [], "ffmpeg": False}
    try:
        d = json.loads(raw)
    except Exception:
        # JSON 解析不了就退回文本解析（交互式终端里能到这一步）
        out = raw + (r.stderr or b"").decode("utf-8", "replace")
        m = re.search(r"gpu\s+(.+?)\|\s*(\S+)\s*\|\s*(\S+)", out)
        if m:
            info["gpu"] = m.group(1).strip()
            info["supported"] = m.group(3) == "supported"
        info["ffmpeg"] = "ffmpeg=ok" in out
        info["ok"] = bool(info["supported"] and info["ffmpeg"])
        info["why"] = "" if info["ok"] else "doctor 输出无法解析"
        return info["ok"], info

    g = d.get("gpu") or {}
    info["gpu"] = "%s (sm_%s)" % (g.get("name") or "?", g.get("cc") or "?")
    info["supported"] = bool(g.get("ok")) and str(g.get("support", "")).startswith("sup")
    info["driver"] = g.get("driver_version")
    media = d.get("media") or {}
    info["ffmpeg"] = bool(media.get("ffmpeg"))
    for w in ((d.get("models") or {}).get("checkpoints") or []):
        nm = w.get("name") or ""
        if nm and nm not in info["checkpoints"]:
            info["checkpoints"].append(nm)
    # doctor 只报它自己索引到的模型；重启后偶发只报 1 个。这里直接扫两个模型根的
    # diffusion_models/ 把 .safetensors 并进候选（排前面 = tela 主根优先）。
    try:
        _extra = []
        for _k in ("models", "comfy_models"):
            _d = str(cfg.get(_k) or "").replace("/", os.sep).strip()
            if not _d:
                continue
            _dd = os.path.join(_d, "diffusion_models")
            try:
                for _fn in sorted(os.listdir(_dd)):
                    if _fn.lower().endswith(".safetensors") and os.path.isfile(os.path.join(_dd, _fn)):
                        if _fn not in info["checkpoints"] and _fn not in _extra:
                            _extra.append(_fn)
            except Exception:
                pass
        if _extra:
            info["checkpoints"] = _extra + [x for x in info["checkpoints"] if x not in _extra]
    except Exception:
        pass
    info["models_dir"] = ((d.get("models") or {}).get("write")
                          or (d.get("models") or {}).get("root") or "")
    info["ok"] = bool(info["supported"] and info["ffmpeg"])
    info["why"] = "" if info["ok"] else "GPU 不受支持或 ffmpeg 不可用"
    return info["ok"], info


def _gpu_free_mib():
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                           capture_output=True, timeout=15, text=True)
        return int((r.stdout or "0").strip().splitlines()[0])
    except Exception:
        return 0


def _budget_mib(spec):
    """'6gb' / '5500mb' → MiB。"""
    s = str(spec or "6gb").strip().lower()
    try:
        if s.endswith("mb") or s.endswith("mib"):
            return int(float(s[:-2]))
        if s.endswith("gb") or s.endswith("gib"):
            return int(float(s[:-2]) * 1024)
        return int(float(s))
    except Exception:
        return 6144


def _gpu_total_mib():
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                           capture_output=True, timeout=15, text=True)
        return int((r.stdout or "0").strip().splitlines()[0])
    except Exception:
        return 0


def plan_budget(cfg, log=None):
    """算出这次实际可用的显存预算，返回 (预算串, 需求MiB, 是否可行)。

    为什么不能照抄用户填的预算：8GB 卡上填 8gb，加上 512 MiB 余量后需求被钳成
    总显存-256=7936 MiB，而桌面常驻 1.5–4GB，空闲根本到不了 → 每一幕都被守卫拦下、
    整批作废（真出现过：连续 7 幕全报「显存不足」）。

    所以改成自适应：
      1) 够 → 直接用用户预算；
      2) 不够 → 先让 ComfyUI /free，再等最多 3×4 秒（上一幕的 tela 进程可能还在退）；
      3) 仍不够 → 按当前空闲往下取档（256 MiB 对齐，下限 3072），让这一批能跑完。
    """
    total = _gpu_total_mib()
    cap = (total - 256) if total > 512 else 0
    req = _budget_mib(cfg.get("vram_budget")) + 512
    need = min(req, cap) if cap else req
    free = _gpu_free_mib()
    if free >= need:
        return str(cfg.get("vram_budget") or "6gb"), need, True

    free = _free_comfy_vram(cfg, log=log)
    if free >= need:
        return str(cfg.get("vram_budget") or "6gb"), need, True

    # 结构性不可达（预算本身超过物理显存）→ 立刻降档，绝不干等。
    # 之前这里不区分，一律轮询 90 秒，结果每幕之间硬生生卡 1.5 分钟，
    # 用户看到的就是「渲完一段要等 1–2 分钟才开下一段」。
    structural = (req > cap) if cap else False
    if not structural:
        # 上一幕还没退干净：空闲被读成 0 时是真的还在占卡，得多等；否则短等即可。
        wait_s = 90 if free < 512 else 20
        t_end = time.time() + wait_s
        while free < need and time.time() < t_end:
            time.sleep(2)
            free = _gpu_free_mib()
            if free >= need:
                break
        if free >= need:
            return str(cfg.get("vram_budget") or "6gb"), need, True

    # 降档：留 320 MiB 给桌面合成，256 对齐
    sub = (free - 320) // 256 * 256
    if cap:
        sub = min(sub, cap)
    if sub < 3072:
        return "", need, False
    if log:
        log("📉 预算自适应 %s → %dmb（空闲 %d MiB，原需求 %d%s）"
            % (cfg.get("vram_budget"), sub, free, need,
               "，超物理显存" if structural else ""))
    return "%dmb" % sub, sub, True


def _free_comfy_vram(cfg, log=None):
    """让 ComfyUI 卸载驻留模型并返回之后查到的空闲显存（MiB）。"""
    before = _gpu_free_mib()
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:8188/free",
            data=json.dumps({"unload_models": True, "free_memory": True}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=20).read()
        time.sleep(3)
    except Exception:
        return before          # ComfyUI 没开／端口不对，那就没东西可让
    after = _gpu_free_mib()
    if log and after > before:
        log("🧹 让 ComfyUI 卸载模型，释放 %d MiB（空闲 %d → %d）"
            % (after - before, before, after))
    return after


def free_vram_if_needed(cfg, need_margin=512, log=None):
    """开渲前把显存让出来，并在仍不够时直接返回不足量。

    tela 的 preflight 要求「空闲显存 ≥ 预算 + 余量」，桌面（Edge/微信/豆包/
    NVIDIA Overlay）常吃 3–5GB，8GB 卡很容易卡在 3–5GB 空闲 → preflight 拒绝。
    而它这条报错在无控制台的服务进程里写不出来，表现就是**rc=5、日志 0 字节**，
    完全看不出原因。所以这里提前算好：够就起，不够就带数字返回，别让它闷着退。
    返回 (free_mib, need_mib, ok)。
    """
    need = _budget_mib(cfg.get("vram_budget")) + need_margin
    # 8GB 卡上把预算填成 8gb，加上余量就超过物理显存，永远满足不了 → 直接钳到
    # 总显存 - 256MB（留给桌面合成），否则用户会一直看到「显存不足」却不知道是预算填大了。
    total = _gpu_total_mib()
    if total > 512:
        need = min(need, total - 256)
    free = _gpu_free_mib()
    if free <= 0 or free >= need:
        return free, need, True
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:8188/free",
            data=json.dumps({"unload_models": True, "free_memory": True}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30).read()
        time.sleep(3)
        free2 = _gpu_free_mib()
        if log:
            log("🧹 显存不足（%d / 需要 %d MiB）→ 让 ComfyUI 卸载模型，现 %d MiB"
                % (free, need, free2))
        free = free2
    except Exception:
        pass
    return free, need, free >= need


def knots_for_steps(steps, base=None):
    """按步数重采样 knots（sigma 序列）。基准 knots 是 6 步的
    `1.0,0.972973,0.923077,0.8,0.571429,0.333333,0.0`，这里把它看成归一化时间
    上的等距采样（t=0..1，sigma 递减），目标 N 步在 t=j/N 上插值取 sigma：
      1 步 → "1.0,0.0"；2 步 → "1.0,0.8,0.0"；步数与基准相同原样返回。
    tela 要求 knots 严格递减、至少 2 个点（`steps must be >= 1`）。
    """
    n_steps = max(1, int(steps or 0))
    try:
        base_vals = [float(x) for x in str(base or "").split(",") if x.strip() != ""]
    except Exception:
        base_vals = []
    if not base_vals:
        return ""
    if n_steps == len(base_vals) - 1:
        return ",".join("%.6f" % v for v in base_vals)
    n = len(base_vals) - 1
    out = []
    for j in range(n_steps + 1):
        pos = (j / float(n_steps)) * n
        i = min(int(pos), n - 1)
        f = pos - i
        out.append(base_vals[i] + (base_vals[i + 1] - base_vals[i]) * f)
    # 浮点兜底：保证严格递减（重复值会让 tela 报 knots must strictly decrease）
    for k in range(1, len(out)):
        if out[k] >= out[k - 1]:
            out[k] = max(0.0, out[k - 1] - 1e-6)
    return ",".join("%.6f" % v for v in out)


def _mp_size(mp, ratio=16 / 9.0, multiple=32):
    """像素量 → (w,h)。对齐 32，与工作台的 _mp_size 同口径。"""
    try:
        mp = float(mp)
    except Exception:
        mp = 0.5
    total = mp * 1024 * 1024
    h = int(round((total / ratio) ** 0.5 / multiple)) * multiple
    w = int(round(h * ratio / multiple)) * multiple
    return max(multiple, w), max(multiple, h)


def _is_w4_ckpt(cfg):
    """底模是不是 4-bit / W4A8 自包含权重（运行时 LoRA 只能 :branch）。

    官方口径：只有 INT8/BF16 底模能用 :fold（0 ms 开销、保留 quant_norm 等融合内核）；
    INT4 / W4A4 / NVFP4 / W4A8 底模必须 :branch。:fold 拼在 4-bit 底模上会被 tela 拒
    或者错配。单条 LoRA 的显式 "fold" 字段优先于这里（需要强制指定时写配置即可）。
    """
    s = (str(cfg.get("checkpoint") or "") + " " + str(cfg.get("quant_dit") or "")).lower()
    return any(k in s for k in ("int4", "w4a4", "w4a8", "nvfp4", "4bit", "4-bit"))


def prepare_refs(paths, cfg, work_dir):
    """把参考图复制成 ASCII 文件名，绕开 tela 读中文路径失败。

    tela 的 --ref 走 C 运行时 fopen，Windows 下非 ASCII 路径直接 No such file。
    复制成本很低（几 MB × 几张），比改 tela 源码现实。
    """
    out = []
    os.makedirs(work_dir, exist_ok=True)
    for i, p in enumerate(paths or [], 1):
        if not p or not os.path.isfile(p):
            continue
        if (cfg.get("ascii_refs", True)):
            dst = os.path.join(work_dir, "ref%02d%s" % (i, os.path.splitext(p)[1].lower() or ".png"))
            try:
                shutil.copyfile(p, dst)
                out.append(dst)
                continue
            except Exception:
                pass
        out.append(p)
    return out


def build_cmd(prompt_path, refs, out_path, cfg, seconds, seed=0, size=None):
    """拼 tela render 命令行。refs 需已 ASCII 化。"""
    exe = tela_exe(cfg)
    w, h = size or _mp_size(cfg.get("mp", 0.5))
    fps = int(cfg.get("frames_per_sec") or 24)
    # tela 的帧数是 17k+5 形状；按秒换算后向上取到该形状
    want = max(5, int(round(float(seconds) * fps)))
    frames = int((want - 5 + 16) // 17) * 17 + 5 if want > 5 else 5
    args = [exe, "render",
            "--checkpoint", str(cfg.get("checkpoint") or ""),
            "--vram-budget", str(cfg.get("vram_budget") or "6gb"),
            "--ram-budget", str(cfg.get("ram_budget") or "8gb"),
            "--spill-dir", str(cfg.get("spill") or "").replace("/", "\\")]
    # 文本编码器：显式指定时走 --text-encoder（裸文件名由 tela 在模型根下解析）；空/auto = 不传，tela 自动挑
    _te = str(cfg.get("text_encoder") or "").strip()
    if _te and _te.lower() not in ("auto", "off", "none"):
        args += ["--text-encoder", _te]
    # auto = 交给 tela 按权重自动挑（INT4 权重 → w4a8）
    if str(cfg.get("quant_dit") or "auto").lower() not in ("", "auto"):
        args += ["--quant", "dit=%s" % cfg.get("quant_dit")]
    if str(cfg.get("quant_attn") or "auto").lower() not in ("", "auto"):
        args += ["--quant", "attn=%s" % cfg.get("quant_attn")]
    # 二采：把一采成片当 canvas，在 latent 空间低 denoise 重采样。
    # CLI 硬规则：--denoise <1.0 必须配 --canvas；不传 --mask = 全片重噪（不是局部重绘）。
    # audio 在二采时传一采片路径，tela 会原样保留音轨，不会重新生成语音。
    _canvas = str(cfg.get("canvas") or "").strip()
    if _canvas:
        args += ["--canvas", _canvas]
        try:
            _dn = float(cfg.get("denoise") or 0)
        except Exception:
            _dn = 0.0
        if 0 < _dn < 1:
            args += ["--denoise", "%.2f" % _dn]
    # 首帧/尾帧锚定（keyframe latent）：把上一幕末帧钉成本段第 0 帧，段间衔接靠它。
    # 路径必须是 ASCII（tela 读不了中文路径），调用方负责先复制到 ASCII 目录。
    # 二采（--canvas）不回灌锚定：一采已钉过，denoise 低时第 0 帧本就保住了。
    _ff = str(cfg.get("first_frame") or "").strip()
    _lf = str(cfg.get("last_frame") or "").strip()
    # 多帧钉帧（--pins，latent 片段续接）：逐张参考图给帧号，none = 不钉。
    # 硬规则：--pins 条目数必须 == --ref 张数；全 none 不能传（tela 会报错）；
    # 帧号 0 与 --first-frame 冲突 → 用 pins 钉第 0 帧时把 --first-frame 让位。
    _pin_list = [x.strip().lower() for x in str(cfg.get("pins") or "").split(",") if x.strip() != ""]
    _pins = ""
    if _pin_list and len(_pin_list) == len(refs) and any(x != "none" for x in _pin_list):
        _pins = ",".join(_pin_list)
        if "0" in _pin_list:
            _ff = ""
    if _ff and os.path.isfile(_ff):
        args += ["--first-frame", _ff]
    if _lf and os.path.isfile(_lf):
        args += ["--last-frame", _lf]
    if _pins:
        args += ["--pins", _pins]
    args += ["--sampler", str(cfg.get("sampler") or "lcm")]
    # --steps 与 --knots 互斥：以前两个都传，tela 走 `--steps + --shift` 自算 schedule，
    # 把 Pika 蒸馏 LoRA 的 6 步 knots 整个丢掉（日志 source=--steps + --shift，
    # s1=(0.9836,0.9375) 而不是 0.9730,0.9000）——去噪分布不对是重影的头号嫌疑。
    # 现在：knots 非空只传 --knots（步数 = knots 点数-1）；knots 为空才传 --steps。
    _steps = int(cfg.get("steps") or 6)
    _knots = str(cfg.get("knots") or "").strip()
    if _knots:
        _kn = [x for x in _knots.split(",") if x.strip() != ""]
        if len(_kn) - 1 != _steps and _steps > 0:
            # 步数与 knots 点数不一致（例如设置里改了 steps）：按步数重采样，
            # 免得只传 --knots 时步数被固定成点数-1、用户设的步数被无声忽略。
            _knots = knots_for_steps(_steps, _knots) or _knots
        args += ["--knots", _knots]
    else:
        args += ["--steps", str(_steps)]
    args += [
            "--cfg", str(float(cfg.get("cfg") or 1.0)),
            "--size", "%dx%d" % (w, h),
            "--frames", str(frames),
            "--seed", str(int(seed or 0)),
            "--prompt", "@" + prompt_path,
            "--audio", str(cfg.get("audio") or "generate"),
            "--preview", "off",
            "--crf", str(int(cfg.get("crf") or 18)),
            "-o", out_path]

    for l in (cfg.get("loras") or []):
        if not l or not l.get("enabled", True):
            continue
        f = str(l.get("file") or "").strip()
        if not f:
            continue
        wv = float(l.get("w", 1.0))
        # 预量化的 W4A4 底模是自包含的，LoRA 只能走 :branch 分支旁挂；
        # 对它用 :fold 会被拒（tela 直接报 cannot be applied）。INT8/BF16 才用 :fold。
        lf = str(l.get("fold") or "").strip() or ("branch" if _is_w4_ckpt(cfg) else "fold")
        args += ["--lora", "%s:%s:%s" % (f, wv, lf)]
    for r in refs:
        args += ["--ref", r + ":%.2fmp" % float(cfg.get("mp", 0.5))]
    return args, frames, w, h


_PROG = re.compile(r"(\d+(?:\.\d+)?)%")


def run_one(prompt_path, refs, out_path, cfg, seconds, seed=0, size=None,
            on_log=None, on_progress=None, stop_flag=None):
    """跑一段。返回 {ok, out, seconds, frames, w, h, elapsed, err, cmd}。

    输出走文件而不是管道：tela 内部会再起 ffmpeg 子进程写 mp4，如果在服务器
    进程里把父进程 stdout 设成 PIPE，ffmpeg 会继承这个管道句柄，写帧时抛
    `WriteFile failed (win32 error 109)`（管道已断）。改成普通文件句柄就没这问题，
    代价是进度得靠 tail 日志文件，不能用 readline 实时读。
    """
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    # 预算自适应：不够就自动降档/等上一幕退干净，而不是整批作废
    budget, need, ok = plan_budget(cfg, log=on_log)
    if not ok:
        return {"ok": False, "rc": -1, "elapsed": 0.0, "cmd": [], "log": "",
                "err": ("显存不足：当前空闲 %d MiB，tela 至少需要约 3072 MiB。\n"
                        "关掉 Edge／豆包／NVIDIA Overlay 等占显存的程序后重试。"
                        % _gpu_free_mib())}
    cfg = dict(cfg)
    cfg["vram_budget"] = budget
    args, frames, w, h = build_cmd(prompt_path, refs, out_path, cfg, seconds, seed, size)
    t0 = time.time()
    logf = out_path + ".log"
    try:
        fh = open(logf, "w", encoding="utf-8", errors="replace", buffering=1)
    except Exception as e:
        return {"ok": False, "err": "无法写日志：%s" % e, "cmd": args}
    try:
        # 直接起 tela，stdout 接普通文件；同时给一个隐藏的新控制台。
        # 两个条件缺一不可（都是实测出来的）：
        #   · 有控制台 → tela 内部的 ffmpeg 才活；没有就 `WriteFile failed 109`（封装整段作废）
        #   · stdout 给文件 → 日志才回得来；走 .bat+cmd 重定向反而会让封装失败
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0          # SW_HIDE
        p = subprocess.Popen(args, stdout=fh, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, env=_env(cfg),
                             startupinfo=si,
                             creationflags=subprocess.CREATE_NEW_CONSOLE)
    except Exception as e:
        try:
            fh.close()
        except Exception:
            pass
        return {"ok": False, "err": "启动 tela 失败：%s" % e, "cmd": args}

    pos = 0
    last_pct = -1
    buf = ""
    while True:
        time.sleep(1.0)
        try:
            with open(logf, "r", encoding="utf-8", errors="replace") as rf:
                rf.seek(pos)
                chunk = rf.read()
                pos = rf.tell()
        except Exception:
            chunk = ""
        if chunk:
            buf += chunk
            lines = buf.split("\n")
            buf = lines.pop()
            for line in lines:
                line = line.rstrip()
                if not line:
                    continue
                if on_log and any(k in line for k in ("render ·", "[tela:perf]", "out of memory",
                                                      "tela:", "stages", "model ", "WriteFile",
                                                      "schedule ", "LoRAs ")):
                    on_log(line)
                m = _PROG.search(line)
                if m and on_progress:
                    pct = int(float(m.group(1)))
                    if pct != last_pct:
                        last_pct = pct
                        on_progress(pct)
        if stop_flag is not None and stop_flag():
            try:
                p.terminate()
            except Exception:
                pass
            break
        if p.poll() is not None:
            break
    rc = p.wait()
    try:
        fh.close()
    except Exception:
        pass
    el = time.time() - t0
    ok = rc == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 10000
    # 偶发：tela 刚拉起就退（rc=5、日志 0 字节），重试一次即可，多见于上一次
    # 渲染刚释放显存/溢出目录还没落定的瞬间。真错（OOM、路径非法）日志非空，不重试。
    try:
        empty_log = os.path.getsize(logf) < 100
    except Exception:
        empty_log = False
    # 两种偶发都要给一次重试：
    #   ① 空日志 rc=5（进程没起来，多见于上一幕刚释放显存的瞬间）
    #   ② `ffmpeg WriteFile failed 109`（画面已渲完，只是封装断了，整段白跑）
    try:
        _blob = ""
        if not empty_log:
            with open(logf, "r", encoding="utf-8", errors="replace") as _rf:
                _blob = _rf.read()[-4000:]
        mux_died = ("WriteFile failed" in _blob) or ("win32 error 109" in _blob)
    except Exception:
        mux_died = False
    if not ok and (empty_log or mux_died) and rc not in (0,) and not (stop_flag and stop_flag()):
        # 先等显存真正放干净再重试。上一版这里只 sleep 5 秒，进程还在退时重启会拿到
        # 空日志 rc=5，等于白重试一次（ACT-01 实测就是这么废掉的）。
        _need = _budget_mib(cfg.get("vram_budget")) + 256
        _t_end = time.time() + 60
        while time.time() < _t_end and _gpu_free_mib() < _need:
            time.sleep(3)
        time.sleep(2)
        try:
            logf2 = logf.replace(".log", ".retry.log")
            fh2 = open(logf2, "w", encoding="utf-8", errors="replace", buffering=1)
            si2 = subprocess.STARTUPINFO()
            si2.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si2.wShowWindow = 0
            p2 = subprocess.Popen(args, stdout=fh2, stderr=subprocess.STDOUT,
                                  stdin=subprocess.DEVNULL, env=_env(cfg),
                                  startupinfo=si2,
                                  creationflags=subprocess.CREATE_NEW_CONSOLE)
            rc2 = p2.wait()
            fh2.close()
            if rc2 == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 10000:
                return {"ok": True, "out": out_path, "seconds": seconds, "frames": frames,
                        "w": w, "h": h, "elapsed": time.time() - t0, "err": "",
                        "rc": 0, "cmd": args, "log": logf2, "retried": True}
            rc = rc2
        except Exception:
            pass
    err = ""
    if not ok:
        tail = []
        try:
            with open(logf, "r", encoding="utf-8", errors="replace") as rf:
                tail = [l.rstrip() for l in rf.readlines() if l.strip()][-8:]
        except Exception:
            pass
        err = "\n".join(tail) or ("tela 退出码 %s" % rc)
        blob = "\n".join(tail)
        if "out of memory" in blob:
            err = ("显存不足：tela 需要约 6.5 GB 空闲显存，当前不够。"
                   "关掉 Edge／豆包／NVIDIA Overlay 等占显存的程序后重试，"
                   "或改用本地 ComfyUI 主链。\n" + err)
    return {"ok": ok, "out": out_path if ok else "", "seconds": seconds,
            "frames": frames, "w": w, "h": h, "elapsed": el, "err": err,
            "rc": rc, "cmd": args, "log": logf}
    return {"ok": ok, "out": out_path if ok else "", "seconds": seconds,
            "frames": frames, "w": w, "h": h, "elapsed": el, "err": err,
            "rc": rc, "cmd": args}


def est_seconds(mp, seconds, per_mp_sec=250.0):
    """粗估耗时（用于前端提示）：0.5MP / 5s 实测约 124s。"""
    try:
        return per_mp_sec * float(seconds) / 5.0 * (float(mp) / 0.5) * 0.5 + 20
    except Exception:
        return 180

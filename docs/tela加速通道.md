# tela 加速通道（与 ComfyUI 主链并行）

2026-12-10 接入。工作台设置页「② 视频渲染后端」多了第 6 个按钮：**⚡ tela 加速通道**。

## 它是什么

tela 是 sfumato 出的裸金属单二进制引擎（C++/CUDA，v0.5.18，零 Python），直接吃 MiniMax-H3 权重。
工作台把它接成**独立后端**，跟本地 ComfyUI 主链完全分开：两条路共用同一份分镜 JSON、同一套成片
归档目录与审查视图，只是 worker 不同，互不调用。

## 两条路的差异（有意为之）

| | 本地 ComfyUI（主链） | tela 通道 |
|---|---|---|
| 采样 | 双采 14+4 步，二采 denoise 0.2 细化 | 6 步 lcm（Pika 官方配方）；**可选二采细化**：成片回灌当 `--canvas`，低 denoise 重采样，音轨沿用 |
| LoRA | 三链串联，一采/二采分强度 | 按幕复用同一套文武戏链；取一采强度，Pika 保持 1.0，非加速件 ×0.8 且封顶 1.3 |
| 缓存 | EasyCache 178/231 | 无（Pika 6 步本身够短） |
| 首帧锚定 | AddGuide 钩子 | `--first-frame`（钉第 0 帧单张） |
| latent 片段续接 | AddGuide 多帧 batch | `--pins` 逐帧钉住（末 K 帧追加在 refs 后，钉到第 0..K-1 帧） |
| 5 秒段耗时 | 562–628 秒 | **130–190 秒**（约快 4 倍） |
| 画质 | 高（有三链＋二采） | 中（够草稿/试镜/批量验构图） |

结论：**草稿、试镜、批量验构图走 tela；定稿回本地 ComfyUI。**

## 整片视频规格（2026-12-22 接入）

剧集结构页的 `16:9 / 9:16 / 1:1 / 4:3 / 3:4` 按钮写 `config/aspect.json`（`POST /api/render/aspect`）。
整片 tela worker 启动时 `_aspect_of_params(req.params)` 取规格，换算 `_mp_size(mp, ratio=…)` 得到画幅：
- 一采 `run_one(..., size=(_w,_h))` → CLI `--size` 如 `480x864`（9:16 · 0.4MP）
- 二采 `refine_mp` 的 canvas 放大目标与 `run_one(size=…)` 同画幅
- 超分尺寸核对与跑马灯参数/阶段文案（`比例9:16`、`480x864`）同源
- 断点续传：旧成片画幅比例与当前规格相差 >8% 时不跳过，自动按新规格重渲并写日志

ComfyUI 整片 worker 同源：`_comfy_params_aspect()` 把 `res1_aspect/res2_aspect` 写成
`9:16 (Portrait Widescreen)` 等节点选项（与 `workflow_registry.json` 枚举一致）。

## 安装位置（2026-12-10 迁到 模型目录）

```
D:\tela\bin\bin\tela.exe        二进制（约 800MB，留在 D）
D:\tela\
  models\diffusion_models\minimax-h3-ref2va-int4.safetensors  11.8G（主用 INT4）
  models\vae\minimax_h3_video_vae_int8_convrot.safetensors    2.7G（**必须随模型根一起搬**）
  models\loras\pika_h3_flex_ref2va_v1_bf16.safetensors        1.9G
  models\calibration\h3-act-scales.safetensors                3.1M
  cache\  spill\  tmp\  work\<ep_hash>\  out\
```

文本编码器 / 音频 VAE / INT8 底模仍走 `COMFYUI_MODELS=D:\ComfyUI\models` 只读回退：
- 文本编码器 `qwen3vl_32b_minimax_h3_int8_convrot.safetensors`（25.3G）
- 音频 VAE `minimax_h3_audio_vae_fp32.safetensors`
- INT8 底模 `minimax_h3_ref2va_pruned_int8_convrot.safetensors`（19.5G，备用）

**迁移坑**：模型根切到 F 之后，如果 `vae/` 没跟着搬，tela 报
`video VAE decoder not found`，并以 **rc=5、日志 0 字节** 静默退出（无控制台时错误写不出来）。

## INT4 底模（主用）

tela 官方 W4A4 自包含权重：`sfumato-ai/MiniMax-H3-INT4` → `dit/minimax-h3-ref2va-int4.safetensors`
（11.77 GB，sha256 前缀 `158ea7d687b3d91a`）。

- **获取方式：走代理直连 HF**，实测 105 MB/s、113 秒下完。hf-mirror 的 CAS 通道只有 3 MB/s，
  魔搭没有这个仓。下载后必须校验 sha256——多实例并发写同一文件、断点续传重叠都会让内容错乱。
- **LoRA 必须 `:branch`**：预量化 W4A4 自包含，`:fold` 会被拒
  （`cannot be applied to pre-quantized self-contained W4A4 checkpoint`）。
  bridge 的 `_is_w4_ckpt()` 会按底模名自动选 fold/branch。
- `quant_dit: "auto"` = 不传 `--quant dit`，让 tela 按权重自选（INT4 → w4a8）。

实测（EP24 ACT-08，0.4MP，6 步）：INT4 **123s**，INT8 同档约 150s；
DiT 常驻块 INT4 15/50、INT8 8/50。

## 三个必须知道的坑

1. **中文路径 tela 读不了**。C 运行时走 ANSI 路径，父目录带中文就报 `Illegal byte sequence`。
   所以工作目录/参考图/输出全放 `D:\tela\work\<哈希>\`（纯 ASCII），渲完再复制回
   `D:\Oubu\成片输出\<中文剧集>\`。不要试图把 work 目录放回成片目录下。

2. **prompt 必须转成 `<Picture N>`**。tela 不认 `【图片N】`。分支里调了工作台现成的
   `_norm_pic_alias()` + `_remap_picture_numbers()`，跟 ComfyUI 同口径。漏这一步的后果是
   **人物全部消失、只剩场景**（实测 ACT-05 出空殿就是这个原因）。

3. **stdout 不能走管道**。tela 内部再起 ffmpeg 写 mp4，父进程 stdout 若是 PIPE，ffmpeg 继承句柄后
   写帧会抛 `WriteFile failed (win32 error 109)`。bridge 改成把 stdout 接普通文件，再 tail 该文件
   取进度。另有偶发「刚拉起就退（rc=5、日志 0 字节）」，已加一次自动重试。

4. **开音频必须给专属 TEMP**。`--audio generate` 时 tela 会调 ffprobe 探测编码器能力，若继承系统
   `%TEMP%`（被占满/无权限），报 `media: ffprobe failed (status 5)`（5 = 拒绝访问），日志里看不出
   原因。`_env()` 现在强制把子进程 `TEMP`/`TMP` 指到 `D:\tela\tmp`，并设
   `TELA_OUTPUT_DIR` / `TELA_OVERWRITE=1`。这是「出片没声音」排查到最后的真根因。

5. **子进程 cwd 必须是服务工作目录，不能指到 work 目录**。tela 按 cwd 解析 `presets/`、`assets/`，
   cwd 指到 work 目录会**零输出、rc=5 静默退出**。所以 `Popen` 不再传 `cwd`。

6. **必须给 tela 一个新控制台（隐藏窗口）**。服务是 nohup 后台拉起的、本身没有控制台，
   tela 内部的 ffmpeg 子进程在无控制台环境里会静默死掉，表现是
   `ffmpeg: WriteFile failed (win32 error 109)`——整段渲染作废、只差封装。
   修法：`startupinfo=SW_HIDE` + `creationflags=CREATE_NEW_CONSOLE`。

7. **rc=5 + 日志 0 字节 = 显存 preflight 不够**。无控制台时 tela 连这条报错都写不出来。
   已加前置守卫 `free_vram_if_needed()`：按「预算 + 512MB」算需求 → 不够先让 ComfyUI `/free`
   → 仍不够就直接返回带数字的中文提示，不再盲起进程。需求还会被钳到「总显存 − 256MB」，
   否则 8GB 卡上填 8gb 预算永远满足不了。

8. **归档前必须建目录**。新剧集第一次渲染时 `成片输出\<剧集>` 还不存在，
   `copy2` 会 `WinError 3`。worker 里先 `os.makedirs(_out_dir(), exist_ok=True)`；
   万一仍失败，会把 `RENDER["video"]` 指向 work 里的原始文件，不会出现「完成」却找不到片。

## 勾选与断点续传

- **勾选某几段**：前端把选中的幕以 `acts: ["ACT-03", …]` 发到 `/api/render/start`，tela worker
  按列表过滤，只渲这些段。日志第一行会打出「tela 通道：N 幕」。
- **跳过已渲**：每段开渲前调 `_tela_skip_if_done()`，判据与主链一致——`_act_fresh()` 先比内容指纹
  （prompt+refs 的 md5，记在 `config/act_sigs.json`），没有指纹才看 mtime。命中则打印
  「⏩ ACT-xx 已有成片，跳过（断点续传 · 内容未变）」。
- **强制重渲**：请求带 `force: true`（前端「强制重渲」按钮）即绕过跳过。
- **进度登记**：渲完写 `_sig_put()` + `_progress_mark()`，前端「已渲」标记与下次跳过都认。
  注意 `modules/render_progress.json` 是**顶层 ACT 字典**格式（`ACT-01 → {video…}`），没有 `done`
  节点——写进度必须写顶层，自建 `done` 会把已有记录全挡掉。

## 声音

默认 `audio: "generate"`，H3 原生同步立体声（AAC 32kHz 2ch）。语音来自 prompt 里的
`<d>[Chinese]…</d>` 与音色定义，环境音来自「全片环境音」段。实测能正确念出台词。
要静音就把设置页「音频」切到「静音」（`--audio none`）。`forced` 只在有参考视频、要沿用其
原声时用，Ref2VA 无视频时不可用。

## 显存与内存

3060 Ti 8GB，桌面（微信/Edge/NVIDIA Overlay）常占 1.2–4 GB。
- `--vram-budget 6gb` 是 960×544 的可用档；低于 3.8G 空闲时 tela preflight 直接拒绝。
- 显存不够就先让 ComfyUI 卸载模型：`POST http://127.0.0.1:8188/free {"unload_models":true,"free_memory":true}`
- 系统内存 31.9G，`--ram-budget 8gb` 会触发 NVMe 溢出（`weight_spill`），`spill` 目录要留 20–30G。

## 配置

`config/tela.json`（按 mtime 读，改完刷新页面生效）：

```json
{
 "home": "D:/tela",
 "models": "D:/tela/models",
 "comfy_models": "D:/ComfyUI/models",
 "checkpoint": "minimax-h3-ref2va-int4.safetensors",
 "loras": [{"file":"pika_h3_flex_ref2va_v1_bf16.safetensors","w":1,"enabled":true}],
 "sampler":"lcm", "knots":"1.0,0.972973,0.923077,0.8,0.571429,0.333333,0.0",
 "steps":6, "cfg":1.0, "quant_dit":"auto", "quant_attn":"int8",
 "vram_budget":"6gb", "ram_budget":"auto",
 "combat_scale":0.8, "combat_cap":1.3, "accel_cap":1.6,
 "crf":18, "mp":0.8
}
```

`loras` 是兜底链；正常渲染时 worker 会按幕从主链的文武戏判定结果重新映射：

- 文戏：`Motion_Repair_V2 0.24 + Pika 1.00`（0.30 ×0.8）。
- 武戏：Combat / KinetiX / Motion_Repair 按主链筛选后 ×`combat_scale`、封顶 `combat_cap`；默认 0.8/1.3。
- 加速件（Pika）封顶 `accel_cap`，且**设置页的 Pika 强度覆盖链里的值**（原来只写不生效，已修）。
- 路径解析只看裸文件名，文件不在 `D:\tela\models\loras` 或 `D:\ComfyUI\models\loras` 就丢掉，不让整幕因缺一条 LoRA 失败。
- INT4/W4 权重全部走 `:branch`，不能 `:fold`。

### 参数在哪调

两条路线**共用「⑤ LoRA 链」面板**，那里决定各条 LoRA 的基础强度（Combat / Motion / KinetiX / Pika）和文武戏判定。tela 设置页多三个专属折算参数：

| 参数 | 默认 | 含义 |
|---|---:|---|
| 武戏倍率 `combat_scale` | 0.8 | 非加速件的统一折减。6 步蒸馏下全强度叠加会冲掉蒸馏特性、动作变散 |
| 武戏上限 `combat_cap` | 1.3 | 非加速件的强度天花板。想让 KinetiX 上到 1.6，这里必须抬 |
| 加速上限 `accel_cap` | 1.6 | 加速件天花板，Pika 面板值也受它约束 |

**要把 tela 调成和 ComfyUI 面板数值完全一致**：武戏倍率 `1.0`、武戏上限 `2.0`，再去 ⑤ 面板改各条 w。日志首行会打出 `（武戏×1.0≤2.0／加速≤1.6）`，每幕会打实际链，据此确认改没改生效。

### 二采细化（可选，默认关）

> 2026-12-22 调优：`DEFAULT` 二采默认值改为 `refine_denoise 0.55 / refine_mp 1.0 / refine_steps 2`（用户 `config/tela.json` 现有值不自动改）。原因：官方建议 denoise 0.55–0.75 保留 canvas 结构；1 步在 6 步 LCM 蒸馏模型上跳太远会出重影，2 步才稳。
> **同时修了一个关键 bug：`build_cmd` 以前同时传 `--steps` 和 `--knots`，tela 会丢弃 `--knots` 走 `--steps + --shift` 自算 schedule（日志 `source=--steps + --shift`，s1=(0.9836,0.9375) 而不是 Pika 配方的 0.9730,0.9000）——去噪分布不对是重影的头号嫌疑。现在 `--steps` 与 `--knots` 互斥：knots 非空只传 `--knots`（点数-1 必须等于步数，不等则先按 `knots_for_steps` 重采样），knots 为空才传 `--steps`。日志核对：`schedule source=explicit --knots …`。**

设置页「二采细化」开关 + `refine_denoise`（默认 0.55）。打开后每幕跑两遍：

1. 一采照常 6 步出片；
2. 把一采成片当 `--canvas`，`--denoise 0.2` 在 latent 空间重采样一遍，`--audio` 直接传一采片路径 → **音轨沿用，不重新合成**。同一份 prompt / refs / seed，不挂 `--mask`（全片细化）。

CLI 硬规则：`--denoise < 1.0` 必须配 `--canvas`；不加 `--mask` 就是全片重采样。tela 没有 ComfyUI 那种"加 4 步低 denoise 轻量细化"——denoise 再低，DiT 仍跑满 6 步全片，**耗时接近翻倍**（实测约 240–280 秒/幕）。

- 二采失败不会废掉整幕：退回一采片归档，日志标 `⚠️ 二采失败 … 退回一采片`。
- 断点续传指纹记在最终归档片上；开关二采后要重跑旧幕，得勾选强制重渲。
- 没接 `--mask` / `--facefix`：工作台没有 mask 生成器，硬接只会出局部噪点。要局部修脸，走 ComfyUI 的 FaceFix 节点。

### 二采像素量 / 二采步数（2026-12-22 实测：能跑，但补不出细节）

设置页二采行新增 `refine_mp`（二采像素量，0 = 与一采相同）与 `refine_steps`（二采步数，0 = 与一采相同）。
`refine_mp > 0` 时 worker 先用 ffmpeg lanczos 把一采片放大到目标像素量当 canvas（tela 的 `--canvas` 与 `--size` 同尺寸），二采以该 `mp` 重采；`refine_steps > 0` 时二采独立步数，`tela_bridge.knots_for_steps()` 重采样 knots（1 步 → `1.0,0.0`）。`--knots` 为空时不传。

实测（EP36 ACT-01，2 张参考图，Motion 0.18 + Pika 1.0，seed=13，5.2s/124 帧）：

| 路线 | 时间 | 输出 | 清晰度 Laplacian var（t=0.5s / 2.5s / 4.0s，统一缩到 1664×928 测） |
|---|---|---|---|
| 基线：1.5MP 一采 6 步 | 611s | 1664×928 | 86.0 / 13.2 / 15.5 |
| 0.4MP 一采 6 步 | 121s（DiT 87s） | 864×480 | 52.5 / 16.0 / 7.1 |
| ↑ 放大 1.5MP 当 canvas（lanczos） | — | 1664×928 | 30.3 / 8.7 / 7.0 |
| 二采 1 步 denoise 0.30 | 199s（DiT 104s） | 1664×928 | 27.5 / 7.9 / 7.8 |
| 二采 1 步 denoise 0.60 | 208s（DiT 108s） | 1664×928 | 25.3 / 9.3 / 7.5 |
| 二采 2 步 denoise 0.60 | 296s（DiT 197s） | 1664×928 | 26.1 / 8.9 / 7.3 |
| **0.4MP 一采 + Real-ESRGAN ×2** | **216s（超分 95s）** | 1728×960 | **85.3 / 15.9 / 6.3** |

结论：少步（1–2 步）高像素二采输出与「放大的低清 canvas」几乎一样（平均绝对差 4–6/255，清晰度不升反降）——denoise ≤0.6 时模型只是把噪声去回去，不会凭空补出高频细节。要「低像素出高像素」走 **Real-ESRGAN ×2**：0.4MP 一采 121s + 超分 95s = 216s，锐度与 1.5MP 6 步 611s 持平（代价是 GAN 放大可能带涂抹/伪影，需人眼过一遍）。`refine_mp/refine_steps` 保留但默认 0（=旧行为），别用 1–2 步二采提速。

**判断**：二采能把形变/细节再修一遍，但 tela 仍是单模型单链，补不回 ComfyUI 双采 + 三链的完整工艺。只给定稿幕开；草稿/试镜一律关。

### 幕间续接：首帧 `--first-frame` / latent 片段 `--pins`（2026-12-21）

全局开关在设置页 `#contBox`，读写 `config/continuity.json`（`/api/continuity` GET/POST，`core/continuity.py`）。两条通道都生效：

- **首帧锚定**：`--first-frame <png>`，把上一幕首帧钉到本幕第 0 帧（单张）。
- **latent 片段续接（优先于首帧）**：tela CLI 的隐藏入口 `--pins`——给每张 `--ref` 一个帧号（`none` = 不钉），逗号分隔、**条目数必须 == 最终 `--ref` 张数**。工作台的做法：上一幕末 K 帧（K = `latent_frames`，只收 5 / 22）经 `_make_clip` 抽成 PNG，追加到真实参考图之后 `refs = 真实refs + clip`，`pins = "none,...(真实refs张数),0,1,...,K-1"`。tela 据此把这 K 帧编成逐帧 keyframe latent 钉到第 0..K-1 帧（实测：5 张差异明显的图 `--pins 0,1,2,3,4` 后，输出 f01..f05 各自最小灰度差对应各自 ref，`keyframe_ms≈160`；混排 `none,none,0..4` 同样钉住；无 pins 基线无匹配、`keyframe_ms=0`）。
- 约束：`pins` 含 `0` 时与 `--first-frame` 冲突（`--pins index 0 collides with --first-frame`）→ `build_cmd` 自动丢弃 `--first-frame`；`--facefix` 与首尾帧/pins 互斥；`--pins` 需 `--frames >= 5`；`f0`/`-1` 被拒（整数 ≥0 或 `none`）。
- 二采细化：`cfg_ref.pop("pins")`，只喂真实参考图，不带片段帧（canvas 回灌不需要重复钉）。
- 判定同 ComfyUI 侧：首幕/跨场景/换主主体/上一幕无成片或指纹不符则不接；latent 失败退回单帧首帧，仍不行本幕不续接。
- 已排除的假入口：`--shots @json` 只是把多个 shot 拼成一个 mp4（两镜之间无自动衔接，帧差 37、颜色直方图相关≈0）；`--guides` 是 `--ref` 别名而非文件格式（`--guide`/`--sheet` 同理）；窗口 `carry` 只是 MultiDiffusion 窗口内帧传递（`carry_frames >= 5`、首窗不得带 pin，不是跨任务续接）。

## 接口

- `GET  /api/engine/tela` — 状态、GPU、权重、当前参数、耗时估算
- `POST /api/engine/tela` — 保存配置（可同时切后端）
- `POST /api/engine/tela/test` — 跑一次 `tela doctor`
- 渲染仍走 `POST /api/render/start`，后端为 `tela` 时自动分流到 `_render_worker_tela`

## 首次接入实测（2026-12-10）

| 段 | 内容 | 参考图 | 耗时 | 结果 |
|---|---|---|---|---|
| EP23 ACT-05 | 岁月流转意象（仅场景） | 2 | 174s | ✅ |
| EP23 ACT-01 | 内殿依偎取名（娘亲＋父亲＋蛋） | 4 | 190s | ✅ 人物全部正确进场 |

对照：同段 ComfyUI 双采 562–628 秒。tela 单采 6 步约 130–190 秒，**约 3–4 倍速**。

## 第三方 INT8 权重接入（2026-12-18 01:58 实测）

ComfyUI 生态下载的 H3 INT8 权重（如 Star Ultimate Model Converter 导出的 `*_int8_convrot_pruned.safetensors`）**不能直接给 tela**：tela 只认每个 linear 旁的 `*.comfy_quant` U8 标记（72 字节，内容 `{"format": "int8_tensorwise", "convrot": true, "convrot_groupsize": 256}`）来识别 ConvRot-256 INT8；只写 header `_quantization_metadata` 的 ComfyUI 包会被当普通权重读 I8 失败。

转换脚本：`<工作空间>/_av/make_tela_cobijada.py`（不重算权重、不重编码，只复制 21GB 数据区 + 改 header）：
- 去掉 `model.diffusion_model.` 前缀，对齐官方 `minimax_h3_ref2va_pruned_int8_convrot.safetensors` 命名；
- 给 200 个 I8 linear 追加 `*.comfy_quant`（72B, U8）标记；
- 保留原有 200×`weight_scale` F32 与 BF16 小张量（官方 F16→BF16 无碍）。

实测产物：`D:/tela/models/diffusion_models/minimax-h3-ref2va-int4.safetensors`（20,970,379,368 字节，932 tensors＝732 原始 + 200 comfy_quant，无前缀）。`tela render --checkpoint minimax-h3-ref2va-int4.safetensors` 5 帧 320×192 实测成功：`int8.base`、19.4 GB streamed (7/50)、22.8s、h264 mp4 可出（日志 `_verify/tela_cobijada/cob_test.log`）。`config/tela.json` 的 `checkpoint` 改成该文件名即可启用；INT8 下 LoRA 仍走 `:fold`。

## 文本编码器切换（2026-12-18 02:33）

- 配置键：`config/tela.json` 的 `"text_encoder"`（裸文件名，空/`auto` = 不传 `--text-encoder`，tela 按底模自动挑 `qwen3vl_32b_minimax_h3_int8_convrot.safetensors`）。
- 界面：设置 → 引擎 → tela 面板 →「文本编码器（tela）」下拉，保存即写回 `config/tela.json`；下一幕渲染读取新值，**不用重启服务**（改 `core/tela_bridge.py` / `server.py` 代码才需重启）。
- 已切到 `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors`（15.7GB，`D:/ComfyUI/models/text_encoders/`）。
- 3060 Ti（sm_86）实测：tela 日志 `text_nvfp4 layout=comfy_awq host=pageable gb=14.91` + `text_nvfp4_bf16_fallback reason=non_blackwell_sm_86`——无原生 FP4，反量化到 bf16 跑；首次冷加载建缓存约 42.5s，热缓存后 load 9.6s / encode 11.6s（与 int8 的 11.6s 持平），常驻内存从 int8 的 25.6GB 降到 14.9GB。缓存键 `qwen3vl_32b_minimax_h3_nvfp4_awq_nvfp4_v1_*_vis_pre.bin`（`D:/tela/cache`）。
- 回退：把下拉改回「自动（int8_convrot）」或 `text_encoder: ""` 保存即可。

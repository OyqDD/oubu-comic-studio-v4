# 本地出图：Qwen-Image 2.1 GGUF Q4 + Edit（本机 ComfyUI）

> 结论：3060 Ti 8GB 实测可跑。1024×1024 / 8 步：首图 47s，热态 29–30s，编辑 42s。t2i 出单人正面全身质量很好；**三视图多格母版不是一次 t2i 就能稳定出的**（见 §5）。

## 1. 已装权重（D:/ComfyUI/models，共约 11.5GB；F 剩 14GB）

| 文件 | 大小 | 来源 |
|---|---|---|
| `diffusion_models/qwen-image-2.1-Q4_K_M.gguf` | 4.20GB | `unsloth/Qwen-Image-2.1-GGUF` |
| `text_encoders/qwen3vl_8b_w4a8.safetensors` | 6.31GB | `Comfy-Org/Qwen-Image-2.1` |
| `vae/qwen_image_2.1_vae_bf16.safetensors` | 0.68GB | 同上 |
| `loras/p_q_image_2.1_8_steps_v0.1_comfyui_bf16.safetensors` | 0.34GB | 同上（8 步 Turbo，cfg 1.0） |

## 2. ComfyUI 改动（装有 ComfyUI 的位置）

- 安装目录：`D:/ComfyUI/ComfyUI-Installs/ComfyUI (1)\ComfyUI`（版本 0.37.0，原生含 `TextEncodeQwenImage21` / `QwenImage21Cache`）
- 新增插件 `custom_nodes/ComfyUI-GGUF`（city96），并在 `.venv` 里 `pip install gguf`
- 打了一个小补丁：`custom_nodes/ComfyUI-GGUF/loader.py` —— unsloth 的 2.1 GGUF 没写 `general.architecture`，`detect_arch` 认不出（报 `Unknown model architecture!`）。补丁在 arch 为空时按张量特征（`txt_in.` + `img_mlp` + `transformer_blocks.`）识别为 `qwen_image`。**更新该插件后需重新打**（备份：`_local/verify/ComfyUI-GGUF-loader.py_bak`）。
- 启动：双击 `<工作台目录>/启动_Comfy出图.bat`（= `.venv\Scripts\python.exe main.py --listen 127.0.0.1 --port 8188 --lowvram`）。不要用 standalone-env 的 python（没 torch）。

## 3. 工作流（API 格式，已启用）

`config/workflows/qwen_image_2_1_t2i.json`：
`UnetLoaderGGUF → QwenImage21Cache(auto/default) → LoraLoaderModelOnly(8步LoRA) → KSampler(8步,cfg1,euler/simple) → VAEDecode → SaveImage`
+ `CLIPLoader(qwen3vl_8b_w4a8, type=qwen_image)` + `TextEncodeQwenImage21` + `VAELoader` + `EmptyLatentImage`。

`config/workflows/qwen_image_2_1_edit.json`：同一套 loader；`LoadImage 61` → `TextEncodeQwenImage21.images.image_1`，其 `latent`（第 3 个输出）直接进 `KSampler.latent_image`（不出 EmptyLatent）。需要第二张参考图时由接口动态补 `LoadImage 62` + `images.image_2`。

`config/studio_workflows.json`：两条 workflow 已 `enabled:true`，`local_qwen_image` 供应商已启用（`base_url=http://127.0.0.1:8188`，`workflow_id=qwen_image_2_1_t2i`）。

## 4. 接口与界面

- `POST /api/workflow/run` `{id, values, base_url?}`：槽位回填 → 提交 ComfyUI `/prompt` → 轮询 → 图片存 `uploads/wf_out/<prompt_id>/`，返回 `images[].url=/api/workflow/out?name=...`
- `POST /api/asset/local_gen` `{key, mode:"t2i"|"edit", prompt?, negative_prompt?, width, height, steps?, cfg?, seed?, ref_key?}`
  - 自动套提示词模板（角色=无头三视图+特写母版描述、场景=三向板、道具=设定图）；`mode=edit` 会把当前主图上传 ComfyUI 作 `ref_image_1`（可再给 `ref_key` 作第二参考）。
  - 结果直接 `ac.add_candidate` 进当前剧集 `asset_candidates/`（`source=local_qwen`），到「资产抽卡」里对比「设为主图」。
  - 渲染进行中会拒绝（显存冲突）。
- 界面：🧰 工坊 → 资产抽卡 → 选资产 → `🏠 本机出图`（prompt 可留空=自动） / `🩹 本机编辑`（必填改图指令，以主图为参考）。

## 5. 实测（2026-12-19 23:1x，Strata 同时驻留）

| 测试 | 耗时 | 结果 |
|---|---|---|
| t2i「十五岁清瘦少年粗麻短褐湿透…正面全身」1024²/8步 | 46.98s | 单人正面全身写实全身白底，服装/湿发/赤脚细节到位；`_local/_test_qwen21_t2i.png` |
| edit「外衣改素白交领长袍，脸/发型/站姿/背景不变」 | 42.34s | 脸/发型/姿态/背景保持，外衣换成白色；`_local/_test_qwen21_edit.png` |
| `POST /api/asset/local_gen {key:图片1,mode:t2i}` | 30.2s（热态） | 写入候选池 `asset_candidates/图片1/c20261219_231656_gctt.png`（1024×1024，source=local_qwen） |

**没验证/边界**：
- t2i 一张只出一个正面全身（没有左侧无头三视图 + 右侧双脸特写那套多格母版）——要母版：① 提示词要求版面分格＋抽卡；② 或 t2i 出正面 → edit 改「侧面无头/背面无头」→ 后期拼版；③ 或等专门的 reference-sheet 工作流/LoRA。别把单张正面卡当 `h3_multi_view` 母版。
- 群像板 / 场景三向板同类：单次 t2i 做不到稳定多视角，需要 edit 逐张补+拼。
- 和 Strata 同时跑实测能出图（RAM 32G：Strata ~15G + ComfyUI；VRAM 8G：Q4 4.2G+offload）；同时 H3 渲染仍必须错开（`/api/render/start` 有 Strata 拦截，ComfyUI 自身被占用时渲染也会排队/冲突）。
- 首次启动/首次 load 模型慢一些；`QwenImage21Cache` 用 auto/default（显存紧时可改 cpu/int8）。

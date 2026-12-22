# VoxCPM2 本地配音：worker 丢失 → 已重建

## 症状（2026-12-20 01:34）
配音台顶栏「TTS 在线」但「本地音色 未安装」；点预热/本地音色报：
`VoxCPM2 未就绪（缺 D:/ComfyUI/…/.venv/Scripts/python.exe / D:/示例项目/_tools/tts_voxcpm_worker.py / D:/ComfyUI/…/models/TTS/VoxCPM2）`

## 原因
- 「TTS 在线」= edge-tts 内置音色，没坏。
- 本地克隆（VoxCPM2）三件套里 **只有 worker 脚本不在**：`D:/示例项目/` 整个目录已不存在 → `_tools/tts_voxcpm_worker.py` 跟着没了。
- 另两件都在：ComfyUI venv python ✓；`models/TTS/VoxCPM2`（model.safetensors 4.58GB + audiovae + tokenizer 共 7 文件）✓。
- `_vox_ok()` 三缺一 → `installed=false` → 界面「本地音色 未安装」。

## 修复
1. 重建 `redesign/rebuild-v4/tools/tts_voxcpm_worker.py`（旧版协议见 memory 2026-11-18；推理仍用 GJJ 自带 `custom_nodes/ComfyUI_GJJ_Nodes/vendor/voxcpm`，不装 pip 包，跑在 ComfyUI `.venv`）：
   - 协议独立 fd（`os.dup(1)`，模型 print 改 stderr），stdin/stdout 逐行 JSON；启动先发 `{ready:false}`（无 id）。
   - `cmd=load` → `VoxCPM(voxcpm_model_path=…, optimize=False)` → `{ok,loaded,sr:48000}`。
   - `cmd=say`：参考音频 ffmpeg→16k 单声道；`ref + ref_text` → **prompt_wav_path + prompt_text**（终极克隆），缺 ref_text 才退回 `reference_wav_path`；`cfg_value/inference_timesteps/seed` 照传；括号描述不参与（VoxCPM2 无 instruct）。
   - 变速：VoxCPM2 无 speed → `speed = min( max(用户语速, 原始/目标), max(用户语速, max_speedup) )`，ffmpeg `atempo`（>2 自动串链）写 `out`；回 `{wav,sr,raw,secs,speed,overflow}`。
2. `server.py`：`VOX_WORKER = os.path.join(HERE, "tools", "tts_voxcpm_worker.py")`（原 D 盘旧路径已废）。其余 `_vox_ok/_vox_start/_vox_call/_vox_say/_dub_*` 原样复用。

## 验证（2026-12-20 01:4x）
- 直连 worker：load 106s（首次冷加载）→ `sr=48000`；无参考 say 14.1s → 1.92s wav。
- 经工作台 API：`GET /api/dub/vox` → `installed:true`；`?warm=1` → `ready:true, sr:48000`（二次热加载 12s）；`POST /api/dub/say`（engine=vox，ref=预设/女青年普通话配音.wav + ref_text，cfg3/steps16/seed12345/target3.2/max1.5）→ **7.8s，1.76s wav 48k，overflow 0**，路径 `assets_dub/vox_c8bcaf8bc266418a7a58.wav`。
- 测完重启工作台释放 worker（VoxCPM2 常驻会占一块显存；要在 tela 渲染前建议重启工作台或等它不在，界面顶栏「本地音色」刷新后显示已安装，预热时点一下即可）。

## 提醒
- 首次预热（冷加载）约 100s，热了以后单句 2–8s；`config/dub_refs/预设/` 20 条预设仍在。
- 旧目录 `D:/示例项目` 若以后找回原 worker，也不用换回：现路径在 `tools/` 下更稳，server 已指过来。

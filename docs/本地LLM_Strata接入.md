# 本地 LLM 接入：本机 Strata（Qwen4-35B-A3B）

> 定位：把工作台里「✨ 布欧 Agent」的模型从智谱 / DeepSeek 换成本机 Strata 的 Qwen4-35B-A3B（IQ4_XS）。
> 作用范围：**只替工作台内已有的 LLM 功能**（单幕改写、批量转中文、长视频导演计划）——也就是原先调云端 Key 的那几处。
> 不包含：「小说 → 分镜包」从零生成。工作台没有这个入口，那段仍是外部 AI + 技能。

## 1. 本机环境（已确认）

| 项 | 值 |
|---|---|
| 程序 | `C:\Strata\strata-desktop.exe`（Strata Terminal 0.1.79） |
| 模型 | `C:\StrataModel\Qwen4-35B-A3B-UD-IQ4_XS-0000{1,2}.gguf` + `mmproj-BF16.gguf`（35B MoE，激活约 3B，131072 上下文，可看图） |
| 推理入口 | Strata 每次启动端口会变，当前 `http://127.0.0.1:<port>/v1`（OpenAI 兼容 `/v1/chat/completions`、`/v1/models`） |
| 鉴权 | Strata 的实例配置里自带 64 位 `api_key`（`~/.strata/data/native-instances/*.json`） |
| 实测速度 | 约 20–35 字/秒；`thinking` 开着（先出 reasoning 再出正文） |

## 2. 工作台怎么接的（代码改在哪）

- `server.py`：
  - `LLM_PROVIDERS` 新增 `"strata"`（`local: True`，base 运行时填）。
  - `_strata_discover()`：读 `config/strata_llm.json`（可选手动覆盖 `base_url/api_key/model`）→ 否则按 mtime 扫 `~/.strata/data/native-instances/*.json`，逐个用 `/v1/models` 探活（1.5s 超时），缓存 10 秒。
  - `AGENT_MODELS` 新增 `"qwen4-local"`（显示名「本机 Qwen4-35B」）。
  - `_agent_key` / `_agent_key_state`：`strata` 未配 Key 时自动读实例 Key，来源显示「本机 Strata 自动读取」。
  - `_llm_chat`：`provider == "strata"` 时用发现的 base/key，并把模型名换成实例真实 `model_name`；超时下限 900 秒（本地慢）。
- `static/index.html`：
  - 「布欧 Agent」顶栏多一个 **🏠 本机** 档位按钮；
  - ⚙ 设置 → ③ 布欧 Agent 下新增「本机 Strata（免配置 Key，自动读实例）」状态 + **🔌 测本机** 按钮；
  - 前端自动渲染，不需要再填 Key（想手动指定也可 `POST /api/agent/key {provider:"strata", key:"..."}`）。

## 3. 怎么用

1. 先开 Strata 桌面端，确认模型已加载（`GET :<port>/health` 返回 `"loaded": true`；`_strata_discover` 会自动找到它）。
2. 启动工作台 `启动.bat` → `http://127.0.0.1:7879` → **✨ 布欧 Agent** → 顶栏点 **🏠 本机**。
3. 正常用：单幕「✨ 生成改写」「⚡ 批量转中文」、想法的「长视频导演」都会走本机模型；设置页「🔌 测本机」可验证连通。
4. 换回云端：点顶栏 `⚡ Flash` / `💠 Flash` 等即可；选择保存在 `config/gen_settings.json → agent_model`。

**可选手动配置** `config/strata_llm.json`（一般不建）：
```json
{"base_url": "http://127.0.0.1:18500/v1", "api_key": "", "model": ""}
```
留空的字段仍走自动发现。

## 4. 实测结论（ACT-01，真实调用）

- `/api/agent/key/test` → `ok:true`，`本机 Strata / qwen4-local 可用`。
- `/api/agent/rewrite`（ACT-01，「保持全部信息不变，改写成中文六段」）→ 46.6 秒返回，`ok:true, tokens 2161`，六段结构齐全。
- **质量警告**：35B-A3B（激活 3B、IQ4_XS）对严格分镜规则明显不如云端：
  - 把主体名写串成「蛆傲天单人身份卡」，把母版词「白蛇单人卡色母版」混进正文；
  - 出现「不给主角正面大师兄单人卡」这类拼接语病；台词是在改写中被补出来的，不是原幕台词。
  - 结论：**本机模型适合做初稿/简单改写/批量统一语气，定稿仍要人过或切回云端**；不要指望它一次就把 `check_package.py` 的 ERROR 压到 0。

## 5. 还没做的（别误解）

- **不能替代豆包/我写分镜包**：工作台内没有「小说 → 分镜圣经 JSON + assets」入口。要全本地做这件事，需要新建一个「本地生成分镜包」入口（读 `~/.workbuddy/skills/oubu-novel2video/SKILL.md` + 参数 → 本地模型 → JSON → 自动跑 `check_package.py`）。目前未建。
- **不能替代出图**：Strata 是纯文本 LLM（`image_generation:false`），角色卡/场景图仍需豆包或本地生图模型（ComfyUI + Qwen-Image 级权重）。
- 本机模型跑在 3060 Ti + 32GB 内存上，生成时显存/内存占用高（strata.exe 常驻约 16GB），同时开 ComfyUI/tela 渲染会争资源；出片前建议先停模型或错开。

---

## 6. 与本地渲染错开（已加硬闸）

- `server.py` 新增 `_strata_proc_mem()`：读 `tasklist` 里 `strata.exe` 的常驻内存。
- `POST /api/render/start`：当渲染后端是 `tela` 或 `local`（真正吃本机显存/内存的两条）且 `strata.exe` 占用 ≥1GB 时，**默认拒绝启动渲染**并返回：
  `本机 Strata 正在运行（PID xxxx，占用约 14.6GB 内存）… 请先停止模型或退出桌面端；确实要一起跑传 ignore_strata=true`。
- `RenderReq` 新增 `ignore_strata: bool = False`（仅接口层可传；界面没有开关，防误触）。
- 云端后端（`rhtv`/`runninghub`/`custom` 等）不受影响。实测：Strata 在跑时 POST `/api/render/start` 被拦，返回 `ok:false` + 上述提示。

## 7. 本机试出包（小说片段 → 分镜包草稿 → 自动校验）

**入口（三选一）**
- 界面：✨ 布欧 Agent → 底栏 **🧪 本机试出包** → 依次填小说片段 / 集号 / 幕数(4) / 画风 → 等待 1–5 分钟，底栏显示 `ERROR/WARN`。
- 接口：`POST /api/agent/storyboard_gen` `{novel, ep, acts, style, out_dir?, max_tokens?}`（同步返回；单锁，同一时间只跑一个）。
- 命令行：`python tools/local_storyboard_gen.py --novel <原文.txt> --ep 99 --acts 4 --style 真人写实 --out <目录>`。

**它做什么**（`core/local_storyboard.py`）
1. 用内置的 06-六段全中文版式系统提示词 + 你的片段调本机 Strata（`reasoning_budget_tokens=1200`、`max_tokens=16000`）。
2. 解析 JSON（去围栏/尾逗号兜底）→ `_normalize` 补齐：幕号/时间轴/group/缺失字段、refs↔refs_meta↔assets 对齐、assets_meta 数组转字典、文件名与编号对齐、自动给主体/场景/道具定义行补「只取…」「机位以正文为准」「第1格」（`_fix_view_guards`）；每个修复都记在 `fixes`。
3. 给每个资产写 256×256 灰底 **占位 PNG**（不是真图）。
4. 落盘 `分镜圣经_第N集.json` + `_gen_prompt.txt` / `_gen_raw.txt` / `_gen_report.json`（默认目录 `工作空间/_local/local_gen/ep{N}_trial/`）。
5. 自动跑 `tools/check_package.py` 与 `~/.workbuddy/skills/oubu-storyboard/scripts/check_storyboard.py`，结果写进报告。

**试跑结果（2026-12-19 22:2x，城隍庙白狐 284 字原创片段，4 幕，真人写实，qwen4-35b-a3b-ud-iq4_xs）**
- 耗时 217.8s；usage: prompt 1401 / completion 7214（含 reasoning 1217，`finish_reason=stop`）。
- 首跑失败（max_tokens=8000）：思考吃掉 6017 → 正文被截在 ACT-02 中途 → 非合法 JSON。**必须单独传 `reasoning_budget_tokens` 并给足 answer 空间**。
- 第二次：JSON 合法，4 幕 3 镜时间片齐全，台词原文只用了一句（家丁甲喊话）；`check_package` **ERROR 0 / WARN 8**（8 条全是旧口径提醒：没写 `[Shot N]`、正文没写 `<Picture N>/@图片N` 只在主体定义用【图片N】——06 版式自带，非致命）。
- `check_storyboard`：**原始 13 ERROR**（4× `SUBJECT_VIEW_GUARD` 缺「只取」＋ 9× `MULTI_VIEW_CELL_MISSING` 场景 `ref_usage=h3_scene_sheet` 没写取格）；离线经 `_normalize`（补「只取…」「第1格」「机位以正文为准」＋ assets_meta 数组映射）后 **ERROR 0 / WARN 0**。
- 结论：35B-A3B 一轮能撑起 4 幕的草稿框架（分镜拆解、时间片、承接句、道具/场景抽取、台词引用都成形）；**翻车点主要是死格式细节（限定词、资产元数据形状），可以靠确定性后处理兜住；但细节文学性/规则完整度仍明显不如云端，只适合草稿，不能直接出包成片**。每幕仍是 3 个时间片而非 4 个 [Shot]，是 06 版式与旧判据的口径差，不是模型问题。

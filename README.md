# 欧布布漫剧工作台 v4 · 导演暗房（开源版）

把「分镜包（JSON + 角色/场景资产图）」排成漫剧成片的本地工作台：**剧集结构管理 → 一键出片（ComfyUI 或 tela）→ 成片审查 → 配音 → 无限画布 → 导出剪映草稿**，全部跑在自己机器上，服务只监听 `127.0.0.1:7879`，单页前端，无外部账号依赖。

> **第一次用先看 [使用须知.md](使用须知.md)**，跟着 [教程/01_快速开始.md](教程/01_快速开始.md) 走一遍。
> 环境与模型下载见 [环境与模型下载.md](环境与模型下载.md)；架构与实现见 [制作原理.md](制作原理.md)。

## 能做什么

- **剧集结构**：读取分镜包（`分镜圣经_*.json` + `assets/`），按幕/段展示；可改提示词、参考图槽位、时间轴；断点续传（成片指纹 + 画幅校验）。
- **两条出片通道**
  - **ComfyUI 双采**：经 `127.0.0.1:8188` 提交节点图工作流，一采 + 二采细化，支持 LoRA 链（武戏三链 / 文戏 Motion_Repair）、首帧锚定、latent 片段续接。
  - **tela 单采**（可选）：调用独立的 [tela](https://github.com/sfumato-ai/tela) 命令行二进制，裸金属单采 6 步 LCM，支持二采细化、Real-ESRGAN 超分、幕间续接。
  - 两条通道共用 5 种整片视频规格：`16:9 / 9:16 / 1:1 / 4:3 / 3:4`。
- **成片审查 / 合集拼接 / 剪映草稿导出**（工坊）。
- **配音台**：台词汇总、按角色配 TTS 音色（edge 免费音色 / 本地 VoxCPM2 参考音频克隆，可选）。
- **无限画布**：节点式自由出片（图 / 视频），任务队列、连线引用、画布级断点，本地或线上后端代理。
- **资产库**：剧集资产图、全局资产库、素材候选抽卡（多候选对比选主图）。
- **音乐工坊**：BGM / 人声歌曲生成（ComfyUI 音乐工作流，可选）。
- **在线接口 / 云端**：自定义 API、RunningHub、AutoDL SSH 隧道、本地模型自动启停（均为可选，不配不影响本地出片）。
- **本地 Agent 网关**：`tools/wb_cli.py`、`tools/wb_mcp_server.py`（MCP over stdio），让外部 AI 调用工作台工具。

## 快速开始

1. **准备环境**：Windows 10/11 x64、Python **3.12**（`modules/` 下渲染管线是 3.12 字节码）、ffmpeg/ffprobe 在 PATH。
2. **装依赖**：
   ```bat
   python -m pip install -r requirements.txt
   ```
3. **启动**：双击 `启动.bat`（或命令行 `python server.py`），打开 <http://127.0.0.1:7879>。
   - 端口可用环境变量 `MMR_PORT` 改；手机访问设 `MMR_HOST=0.0.0.0`（默认只监听回环）。
4. **放剧集**：把分镜包目录放进 `剧集/`（一个子目录 = 一集，里面放 `*.json` 和 `assets/`）；或在左侧「分镜源」里导入 zip。
5. **配模型与后端**：ComfyUI 在 `127.0.0.1:8188` 启动并装好权重后，页面右上角可探测存活；tela 通道在 `config/tela.json`（或设置页）填二进制与权重路径。
6. **出片**：剧集结构页选段 → 点渲染；跑马灯会显示当前路线、阶段、参数。

**不想装环境**：可自行用 PyInstaller 或绿色版打包（`启动.bat` 会优先使用 `runtime\python\python.exe` 与 `runtime\ffmpeg\bin`，存在即自动启用）。本仓库不内置 Python 运行时与任何模型权重。

## 目录结构

```
server.py                  FastAPI 单服务（路由 + 渲染 worker + 管线编排，约 1.5 万行）
static/index.html          单页前端（五个工作区全部在这一个文件里）
core/                      出片桥与扩展：tela_bridge / video_sr / continuity / studio_ext / novel_pipeline ...
modules/core/*.py          本地存储与外部接口：custom_api / rh_bridge / rhtv_bridge / autodl_bridge
modules/core/*.pyc         编译模块（资产库/渲染管线/工作流注册表等，Python 3.12 字节码，见「第三方声明」）
modules/core/license.py    开源版授权占位（一律通过）
modules/ui/layout.pyc      渲染编排管线（batch_render_pipeline 等，Python 3.12 字节码，需 gradio）
adapters/danmu/            弹幕来源适配（虚拟主播用，可选）
tools/                     命令行工具：分镜校验/出包/体检/CLI/MCP/剪映/VoxCPM2 worker ...
config/                    全部配置（模板已脱敏；运行时生成的密钥/本机配置被 .gitignore 忽略）
config/workflows/          ComfyUI 工作流 JSON（图 / 视频 / 音乐 / 语音）
config/workflow_registry.json  声明式「节点 → 语义槽位」契约（换工作流只改这里）
docs/                      分主题参考文档（tela、画布、云端、分镜书写、配音等）
教程/                      上手教程
剧集/ 成片输出/ logs/ ...  运行期目录（空目录附 说明.txt）
```

## 配置与隐私（重要：请读完）

**先看结论：GitHub 上的这个仓库里没有任何真实密钥、账号或私人素材。**

- 仓库**不包含**：API Key、JWT、SSH 私钥、云主机地址、账号密码、参考音频、剧集素材、成片、本机绝对路径、作者剧名与角色名。
- `config/` 下的 json 全部是**空 Key 模板**：`gen_settings.json` 的 `keys` 是 `{}`、`runninghub.api_key` 是空串、`rhtv.jwt` 是空串；`custom_api.json` 的接口全部 `enabled: false`、`auth.key` 是空串；`autodl.json` 的 host/key_path 为空；`dub_presets.json` 的 `presets` 是 `{}`；`dub_refs/`（参考音频）、`*_参考音色.wav` 没有进仓库。
- 哪些文件不会上传：`.gitignore` 已排除 `剧集/`、`成片输出/`、`logs/`、`thumb_cache/`、`canvas_out/`、`uploads/`、`review_marks/`、`音乐库/`、`runtime/`、`config/dub_refs/`、`*_参考音色.wav`、`autodl_key*`、`*.pem`、`*.key`、`license.json`、`act_sigs.json`、`current_episode.json`。

### 你填过 Key 之后要注意

你在界面「设置 / 接口配置」里填完 Key，程序会把它写进本机的 `config/gen_settings.json`、`config/custom_api.json` 等文件。这时它们就**不再是空模板**了——你自己再提交、推送时不要把改动提交上去。两个办法：

```bash
# 办法一（推荐）：让 git 永远忽略这些文件的本地修改
git update-index --skip-worktree config/gen_settings.json config/custom_api.json config/autodl.json config/tela.json config/paths.json config/dub_settings.json config/dub_presets.json config/local_power.json

# 办法二：提交前先检查有没有改到它们
git status
git diff -- config/        # 应该没有输出，或者只有你确实想公开的非密钥改动
```

不小心把 Key 提交并推上去了怎么办：**立刻去服务商后台吊销/重置那个 Key**，然后改写历史或删库重建——只删文件不够，旧提交里还留着。

### 本机绝对路径

用环境变量覆盖，不必改代码：`OUBU_APP_HOME`、`COMFYUI_MODELS`、`COMFYUI_DIR`、`SR_PYTHON`、`VOX_PY`、`VOX_MODEL`、`OUBU_EP_ROOT`、`MMR_PORT`、`MMR_HOST`。

## 把仓库上传到你自己的 GitHub（仅维护者/二次分发需要）

> 普通用户**不需要**看这一节：直接下载或 `git clone` 本仓库使用即可。这是给「Fork 后想同步到自己仓库」或「二次分发」的人看的。

```bash
git clone https://github.com/oyq13808483731-del/oubu-comic-studio-v4.git
cd oubu-comic-studio-v4
# 改完代码后
git add .
git status          # 确认 config/*.json 仍是空 Key 模板，没有 dub_refs/、logs/、剧集/、成片输出/
git commit -m "描述你的改动"
git push
```

如果要推到**你自己的**新仓库：先在 GitHub 网页建一个空仓库（不要勾 README/.gitignore/license），然后 `git remote set-url origin https://github.com/<你的账号>/<仓库名>.git` 再 `git push -u origin main`。

## 许可

- 本仓库代码采用 **MIT** 许可，见 [LICENSE](LICENSE)。
- **模型权重不随仓库分发**。MiniMax-H3 及其 LoRA、Pika H3 Flex、Real-ESRGAN 等各有自己的许可（例如 MiniMax H3 为 *MiniMax H3 Community License Agreement*），使用前请阅读对应模型卡，见 [环境与模型下载.md](环境与模型下载.md) 与 [第三方声明.md](第三方声明.md)。
- `modules/` 下的 `.pyc` 为二进制编译模块（上游渲染编排依赖），其来源与可替换性见 [第三方声明.md](第三方声明.md)。

## 文档索引

| 文档 | 内容 |
|---|---|
| [使用须知.md](使用须知.md) | 安装、启动、数据放哪、常见报错、已知限制 |
| [环境与模型下载.md](环境与模型下载.md) | Python/ffmpeg/ComfyUI/tela、各权重下载链接与放置目录、许可 |
| [制作原理.md](制作原理.md) | 架构、请求流、两条出片管线、参考图槽位、续接、状态机、关键源码地图 |
| [教程/01_快速开始.md](教程/01_快速开始.md) | 从分镜包到第一段成片 |
| [教程/02_分镜包格式与渲染参数.md](教程/02_分镜包格式与渲染参数.md) | JSON 契约、refs 口径、LoRA/二采/SR/续接/规格 |
| [教程/03_无限画布_配音_工坊.md](教程/03_无限画布_配音_工坊.md) | 画布节点、配音台、工坊、剪映导出、CLI/MCP |
| [教程/04_从小说到分镜包.md](教程/04_从小说到分镜包.md) | 内置小说→分镜管线、校验工具与外部出包流程 |
| [docs/](docs/) | 专题参考：tela 加速通道、无限画布说明、云端渲染、分镜书写对照、自定义接口等 |

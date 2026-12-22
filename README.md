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

## 配置与隐私

- **仓库不含任何 API Key、JWT、SSH 私钥、账号信息、参考音频或剧集素材。** `config/*.json` 均为模板，Key 留空、第三方接口默认禁用。
- 仓库里的 `config/gen_settings.json`、`config/custom_api.json` 等是**空 Key 模板**；你在界面「设置 / 接口配置」里填完 Key 之后，它们就成了含密钥的本机文件——自己维护仓库时别把改动提交（可用 `git update-index --skip-worktree config/gen_settings.json config/custom_api.json` 让 git 忽略本地修改）。`config/dub_refs/`、`*_参考音色.wav`、密钥文件、`剧集/`、`成片输出/`、`logs/` 已在 `.gitignore` 中排除。
- 本机绝对路径用环境变量覆盖：`OUBU_APP_HOME`、`COMFYUI_MODELS`、`COMFYUI_DIR`、`SR_PYTHON`、`VOX_PY`、`VOX_MODEL`、`OUBU_EP_ROOT`、`MMR_PORT`、`MMR_HOST`。

## 上传到 GitHub

仓库目录已带 `.gitignore`，在仓库根目录执行：

```bash
git init
git add .
git status          # 确认没有 dub_refs/、logs/、剧集/、成片输出/ 等被误加入；config/*.json 应为空 Key 模板
git commit -m "chore: opensource workbench v4"
git branch -M main
git remote add origin https://github.com/<你的账号>/<仓库名>.git
git push -u origin main
```

建议第一次先建 **Private** 仓库，在 GitHub 网页端把文件列表过一遍再切 Public。若历史里提交过真实 Key，请立刻在服务商后台吊销并改写历史（`git filter-repo` 或删库重建）。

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

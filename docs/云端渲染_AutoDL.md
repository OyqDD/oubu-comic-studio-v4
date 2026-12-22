# 云端渲染 · AutoDL

> 一句话：租一台 AutoDL 显卡，在上面跑**和你本机一模一样**的 ComfyUI，工作台用 SSH 隧道直连。
> 首帧锚定、打斗 LoRA、种子钩子、提示词探针全部照常生效 —— 因为在远端跑的就是同一套工作流。

---

## 一、先搞清它跟 RunningHub 的区别

| | RunningHub / rhTV | AutoDL |
|---|---|---|
| 云端跑的是什么 | 平台的 H3 服务，只认任务 API | **你自己装的 ComfyUI** |
| 工作台怎么接 | 本地起代理，把 ComfyUI 协议翻译成平台接口 | 一条 `ssh -L` 隧道，端口原样搬过来 |
| 工作流节点 ID | 由平台决定，本地钩子未必对得上 | 与本地完全一致，钩子 100% 生效 |
| 计费 | 按次 / 按时段 | 按小时租卡（4090 约 2~3 元/时，A100-40G 约 5~8 元/时） |
| 你要负责的 | 只填 Key | 装 ComfyUI + 节点 + 拉 40GB 模型 |

代价说清楚：**AutoDL 不是填个 Key 就能用**。省下的钱要用「一次性部署」换。

好消息是这 40G 只有 148M 要你自己传 —— 其余 39.5G 云端能直接下（见下面第 3 步）。

---

## 二、云端部署（三条命令，40G 由云端自己下）

### 1. 租实例

- 显存 **≥24GB**。H3 的 UNET 20GB + qwen3vl 32B 编码器，24G 会大量 offload，40G（A100-40G）才顺畅。
- **显卡必须是 Ampere（sm_80）或更新**：4090/5090（Ada/Blackwell）、L20/A6000（48G）、A100/A800、H20。
  **V100 不行** —— 它是 Volta sm_70，而 PyTorch 官方支持矩阵里 cu130 只覆盖 sm_75 及以上，
  CUDA 13 还把 Volta 的离线编译和库（cuFFT、cuSPARSE）一并移除。
  表现是：装得上、`import torch` 也过，一跑 kernel 就 `no kernel image is available for execution on the device`。
  `setup.sh` 会读 `get_device_capability()` 在这条上直接拦下，不让白跑。
- 内存（host RAM）**≥50GB 更稳**，25GB 那档加载 20G UNET 时很紧。
- 数据盘 **≥50GB，建议 100GB**：模型 39.5G + ComfyUI 及依赖约 6G，50G 只剩 4G 给出片。
- 镜像：**PyTorch 2.8+ / CUDA 12.8 以上**（工作台本机是 `torch 2.12.1+cu130`，按它对齐最稳）。
  主模型是 `int8_convrot` 量化版，需要新版 CUDA 的量化算子 —— **torch 2.4 / cu121 那批老镜像会在采样时报「算子不存在」**，
  而且是在跑了几分钟之后才炸。`setup.sh` 会先报 torch 版本并在这条上提醒你。
  装了 ComfyUI 的社区镜像更省事（省几分钟），没装的话部署脚本会自己 clone。
- ComfyUI 版本必须 **≥ 0.30.0**（MiniMax H3 节点从这版起内置）；`PT_H3ConcatAVLatent` 还额外依赖 `comfy.nested_tensor`，工作台是在 **0.37.0** 上验证通过的。
- 数据盘用 `/root/autodl-tmp`，模型都放这里（系统盘只有 30G，装不下）。
- 实例要能 **SSH 登录**，端口在控制台「登录指令」里（形如 `-p 22910`，每台不同）。

### 2. 本机只传 300M（部署包 + 三链 LoRA）

在工作台根目录（`工作台目录`）跑：

```powershell
powershell -ExecutionPolicy Bypass -File redesign\rebuild-v4\deploy\autodl\upload.ps1 `
  -Server connect.westc.seetacloud.com -Port 22910 -LoraOnly
```

`-Server` 是控制台「登录指令」里 `root@` 后面那串；`-Port` 是 `-p` 后面的数字。
想免输密码就加 `-Key <私钥路径>`（工作台设置里「生成密钥」得到的那个私钥）。

**`-LoraOnly` 是关键**：不加它脚本会老老实实推 40G。加了以后只传：

- `setup.sh` + `fetch_models.sh` + `nodes.tar.gz`（共 1.3M）
- 三链 LoRA 三条（共约 300M，公开仓库没有，只能本机传）：
  `H3_Combat_V2`（148M）、`Motion_Repair_V2`（148M）、`KinetiX_act_weapon_speed_h3_v1`（3.2M）
- 旧单链的 `Bunny_weapon_combatV1`（148M）—— 本机有就顺带传，没有就跳过，三链用不到它

剩下 4 个共 39.5G 的留给云端自己下（第 3 步）。

> 每个文件先比对云端字节数，一致就跳过，断了直接重跑。
> 之后云端要是被重置了，再跑一次即可，已传的不会重传。

### 3. 云端直下 39.5G 模型（几分钟）

```bash
cd /root/autodl_deploy && bash fetch_models.sh
```

五个模型里，只有最后一个是公开仓库没有的。其余四个云端直接拉：

| 云端 `<ComfyUI>/models/` | 体积 | 字节数（校验用） | 从哪下 |
|---|---|---|---|
| `diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors` | 20G | 20970382008 | HF 镜像 `Winnougan/社区合并版_Minimax-H3_Hybrid_Pruned_ComfyUI` |
| `text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` | 15G | 15687142551 | ModelScope `Comfy-Org/MiniMax-H3` |
| `vae/minimax_h3_video_vae_fp16.safetensors` | 4.9G | 5207808496 | ModelScope `Comfy-Org/MiniMax-H3` |
| `vae/minimax_h3_audio_vae_fp32.safetensors` | 578M | 605254808 | ModelScope `Comfy-Org/MiniMax-H3` |
| `loras/H3_Combat_V2.safetensors` | 148M | 155110280 | **只能本机传**（三链·武戏一） |
| `loras/Motion_Repair_V2.safetensors` | 148M | 155110272 | **只能本机传**（三链·武戏二＋文戏唯一） |
| `loras/KinetiX_act_weapon_speed_h3_v1.safetensors` | 3.2M | 3321992 | **只能本机传**（三链·武戏三） |

**文件名必须一字不差** —— 工作台按名字硬编码提交，改名就报「缺模型」。这 5 个名字取自
`config/render_defaults.json` 与 `config/combat_lora.json`，就是你现在实际在跑的那套。

脚本按**字节数**校验，不按文件名也不按哈希：上表那几个数字是从本机正在跑的文件上量出来的，
云端下完必须一模一样，差一个字节就删掉重下。同名不同版（int8 / fp8 / bf16）光看名字分辨不出来，
但出片效果会不一样，只有字节数能挡住这个。

> 主模型 20G 走 HF。AutoDL 上如果拉不动，先 `source /etc/network_turbo` 再跑一次；
> 脚本支持断点续传，重跑只补没下完的那部分。
> 之后换实例不用重下：把模型放进 AutoDL 的**文件存储/网盘**，新实例挂载后 `ln -s` 到 `models/` 下即可。

### 4. 云端部署（一条命令）

```bash
cd /root/autodl_deploy && bash setup.sh
```

它按顺序做，缺什么补什么，**可以反复跑**：

| 步骤 | 干什么 |
|---|---|
| 0 | 报显卡型号、剩余空间，有学术加速就开（GitHub 拉得动） |
| 1 | 找 ComfyUI（找不到就 clone），校验版本 ≥0.30 与 `comfy/nested_tensor` 是否存在 |
| 2 | 解 `nodes.tar.gz` 装 4 个第三方节点包，装 pip 依赖 |
| 3 | 核对 5 个模型，缺哪个就列出来并给上传命令 |
| 4 | 后台拉起 ComfyUI（`--listen 0.0.0.0 --port 6006`），120 秒探活，失败自动打日志尾 |
| 5 | 拉 `/object_info` 自检 13 个关键节点，缺哪个报哪个 |

参数：`--no-start`（只装不启动）、`--force`（节点包已存在也覆盖）。
它还会打印 `models/...` 缺失清单，补完再跑一次就行。

### 5. 附：手动做法（不想用脚本时）

**节点只有 4 个包要装，不是 13 个。** 工作台自检会查 13 个节点，但其中 8 个是 ComfyUI
≥0.30 自带的（`comfy_extras/` 里），真正要装的是这 5 个节点 / 4 个包：

| 节点 | 来自 | 说明 |
|---|---|---|
| `PT_H3ConcatAVLatent` | `ComfyUI-PT_H3ConcatAVLatent` | **没有公开仓库**，只能用工作台带的 `nodes.tar.gz` |
| `VHS_VideoCombine` | `ComfyUI-VideoHelperSuite` | `git clone https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite` |
| `ImageResizeKJv2`、`INTConstant` | `ComfyUI-KJNodes` | `git clone https://github.com/kijai/ComfyUI-KJNodes` |
| `ReservedVRAMSetter` | `ComfyUI-ReservedVRAM` | `git clone https://github.com/Windecay/ComfyUI-ReservedVRAM` |

自带的这 8 个不用管：`MiniMaxH3ReferenceToVideo`、`MiniMaxH3AddGuide`、`EasyCache`、
`ModelAttentionBackend`、`ComfyMathExpression`、`ResolutionSelector`、`PrimitiveFloat`、
`PrimitiveStringMultiline`。

装法（`$C` 是 ComfyUI 目录）：

```bash
mkdir -p $C/custom_nodes && tar -xzf nodes.tar.gz -C $C/custom_nodes
pip install -r $C/requirements.txt
pip install -r $C/custom_nodes/comfyui-kjnodes/requirements.txt
pip install -r $C/custom_nodes/comfyui-videohelpersuite/requirements.txt
```

**启动**（端口必须是 6006，AutoDL 容器对外只开这一个，SSH 隧道转发的也是它）：

```bash
cd /root/autodl-tmp/ComfyUI && mkdir -p logs
nohup python -u main.py --listen 0.0.0.0 --port 6006 --disable-auto-launch > logs/comfyui.log 2>&1 &
tail -f logs/comfyui.log
```

---

## 三、本机接入（5 分钟）

1. ⚙ 设置 → **② 视频渲染后端** → 点 **🟢 AutoDL 云显卡（自己租机）**
2. 点 **🔑 生成密钥** → 下方框里出现一行 `ssh-ed25519 AAAA...`
3. 复制那一整行 → AutoDL 控制台 → 实例卡片 → **SSH 公钥** → 粘贴添加
4. 填 **实例登录地址**（控制台「登录指令」里 `root@` 后面那串，形如 `connect.westc.seetacloud.com`）
   和 **SSH 端口**（登录指令里 `-p` 后面的数字，每台不同，关机重开可能变）
5. 点 **🔗 连隧道** → 出现 `✅ AutoDL 隧道已通：127.0.0.1:8189`
6. 点 **🩺 环境自检** → 确认节点和模型齐备
7. 点 **保存**

之后出片就走云端，日志里会显示：

```
🟢 云端渲染：AutoDL 实例（隧道 127.0.0.1:8189 → connect.westc.seetacloud.com:22910 · 远端 ComfyUI 6006）
```

想切回本机：点「🖥 本地 ComfyUI」保存。隧道不用管，它不会干扰本机 8188。

---

## 四、环境自检怎么读

**全绿**说明可以直接出片：

```
✅ 环境齐备，可以直接出片
🖥 ComfyUI 0.37.0 · NVIDIA GeForce RTX 4090 24.0GB
✅ 节点齐备（13 项关键节点全在）
✅ 模型齐备
```

**报错**时它逐条列出来，照着补：

```
❌ 缺自定义节点：MiniMaxH3AddGuide、ReservedVRAMSetter
❌ 缺模型 unet：minimax_h3_ref2va_pruned_int8_convrot.safetensors
```

注意「缺模型」只比文件名，不比哈希。同名不同版（比如你本地是 int8、云端放了 fp8）它看不出来，
但出片效果会不一样 —— 这种问题只能靠对文件大小。

自检里还会出现一条 `ℹ️` 开头的说明：云端没装 `easy clearCacheAll`（属于 ComfyUI-Easy-Use）时，
它只是「纯透传」节点，提交前会被自动旁路（下游直接接上游，画面完全等价），所以不算问题。

---

## 四·前、三链 LoRA 怎么同步到云端

工作台的 LoRA 从 2026-11-22 起是**两条链**（配置在 `config/combat_lora.json`）：

| 幕标题前缀 | 挂哪几条 | 强度 |
|---|---|---|
| `武戏 X` | H3_Combat_V2 + Motion_Repair_V2 + KinetiX | 0.65 / 0.30 / 1.50 |
| `文戏 X` | 只留 Motion_Repair_V2 | 0.18（二采 0.13） |

云端要跑同一套，就三个前置条件：**文件在、名字对、ComfyUI 认得到**。
少任何一条都不是「少挂一个」，而是整条链变形 —— 少 `Motion_Repair_V2` 时文戏链直接空掉。

### 一键同步（推荐）

只补 LoRA，不动大模型，传完顺手在云端自检：

```powershell
powershell -ExecutionPolicy Bypass -File redesign\rebuild-v4\deploy\autodl\sync_lora.ps1 `
  -Server connect.westc.seetacloud.com -Port <SSH端口> `
  -Key <工作台目录>\config\autodl_key
```

先看差什么、不占上行带宽：

```powershell
... sync_lora.ps1 -Server <地址> -Port <端口> -Key <私钥> -Verify
```

它会做四件事：

1. 按**字节数**比对云端三个文件（不看名字不看哈希 —— 同名不同版本挡不住）
2. 缺哪个传哪个，合计约 300M，断了重跑只补没传完的
3. 把 `check_lora.sh` 推上去，在云端核一遍文件 + ComfyUI 名单 + 注入锚点
4. 传完提示你回设置页刷新名单

**KinetiX 那条的位置不一样**：本机它是走 ComfyUI 的 `extra_model_paths`，
不在 `D:\ComfyUI\models\loras` 下，默认在
`D:\ComfyUI\models\loras\KinetiX_act_weapon_speed_h3_v1.safetensors`。
脚本会自己按这几个常见位置找；换过地方就加 `-KinetixSrc <目录>`。
云端不用管这个 —— 三个文件统一放 `<ComfyUI>/models/loras/` 就能被认出（工作台按 basename 匹配子目录）。

### 在云端手动核（不进工作台也能看）

```bash
bash /root/autodl_deploy/check_lora.sh
```

输出三段：文件字节数、ComfyUI 名单里能不能读到、`EasyCache`/`BasicGuider`/`LoraLoaderModelOnly`
三个节点在不在（前两个是 LoRA 注入的锚点，缺了会**静默不挂**，不报错）。

### 回工作台确认

⚙ 设置 → ⑤ LoRA 链 → 点「刷新名单」：

- 三行都显示「已找到」→ 云端三链就绪
- 显示「未在线」但云端明明开着 → 后端没选 AutoDL，或者隧道没连
- 文件在、名单里没有 → ComfyUI 的目录缓存，`bash /root/autodl_deploy/restart_comfy.sh --force`

> 2026-11-23 修：以前这个页面查名单写死 `:8188`，选云端时显示的是**本机**的结果
> （本机没开就整片「未在线」，本机开着而云端缺文件却显示「已找到」）。现在按后端取端口，
> 云端走隧道 `:8189`，返回值里也带上 `port` 和 `backend` 两个字段。
> 渲染本身一直是按实际提交 URL 的端口走的，没受影响。

---

## 四·补、出片落地与云端清理

云端渲出来的片子是「下载回来」的，所以它单独落一个文件夹，不跟本机成片混：

- 默认 `D:\云端出片\<剧集目录名>\`。可改 `config/paths.json` 的 `cloud_out_dir`，
  也可以直接在 设置 → ② 视频渲染后端 → AutoDL 那格里的「云端出片存到本机哪个目录」填。
- 只有渲染后端 = AutoDL 时才走这个目录；切回本机 ComfyUI 自动回到 `out_dir`（`D:\Oubu\成片输出`）。
- 「成片库 / 成片审查 / 任务日志」三个界面会把**两个根都列出来**，所以中途换后端不会「片子不见了」。

**出片后自动清理云端 output**（设置里的勾，对应 `config/autodl.json` 的 `clean_output`）：
每一幕落到本机并抽完首帧锚定图之后，立刻 ssh 过去删掉实例 `ComfyUI/output` 里的 mp4/webp/png。

- 为什么需要：云端数据盘 50G，五个模型占 40G，只剩 11G；一条 5 秒片子 10~30MB，
  一整季几十幕加临时图很容易写满。写满的表现不是报错，而是「渲到一半忽然连不上」或
  「保存失败」，比直接报错更难查。
- 只删媒体文件，不动 `models/`、`input/`，目录也不删；ComfyUI 不用重启，下次出片自己重建年月子目录。
- 首帧锚定图是从**已落地的本机成片**抽的，清理云端不会影响下一幕衔接。
- 不想每幕都清：取消勾选，改成攒几条自己点「🧹 清云端 output」。清理位置若不在默认目录，
  改 `config/autodl.json` 的 `remote_dir`（默认 `/root/autodl-tmp/ComfyUI`）。

---

## 五、报错对照

| 现象 | 原因 | 怎么办 |
|---|---|---|
| `SSH 连接失败（退出码 255）` + `Permission denied` | 公钥没加上，或加到了别的实例 | 控制台重新加公钥；确认加的是**当前开机那台** |
| `Host key verification failed` | 实例重装，host key 变了 | 删掉 `config/_autodl_known_hosts` 再连 |
| `本地端口 8189 已被占用` | 端口冲突（本机 ComfyUI 是 8188，别填错） | 改成本地隧道口 8190 / 8191 |
| `隧道端口已开，但远端 ComfyUI 没有应答` | 实例里 ComfyUI 没起来，或不是 6006 | `tail -f logs/comfyui.log` 看日志；确认 `--port 6006` |
| 出片报「缺模型」 | 文件名不一致 | 按自检列出的名字重命名 |
| 出片报节点不存在 | 节点没装 / 装完没重启 | 云端 `cd /root/autodl_deploy && bash setup.sh` → 重启 ComfyUI → 再自检 |
| `400 missing_node_type: Node 'xxx' not found` | 云端 ComfyUI 不认这个 `class_type`，整幕直接不渲（消息里是「推送失败: 400」） | 若是 `easy clearCacheAll`（Easy-Use）**不用管**：`setup.sh` 会放一个同名纯透传兼容节点，服务端也会自动旁路；其它节点按自检补装 |
| `ImportError: NVIDIA RTX Video Super Resolution is not available` | 工作流节点 213 `ImageResizeKJv2` 的 `upscale_method=nvidia_rtx_vsr`，缺 `nvvfx`（kjnodes 是延迟导入，所以**执行到二采放大才炸**） | `pip install nvidia-vfx==0.1.0.1 --index-url https://pypi.nvidia.com`（阿里云/清华都没有这个包；`setup.sh` 已自动装）。不装就把节点 213 的 `upscale_method` 换成 `lanczos` |
| `pip` 报 `No matching distribution found` | 源不通，或包版本太新 | 先 `source /etc/network_turbo`，再 `pip install -r ... -i https://pypi.tuna.tsinghua.edu.cn/simple`；实在装不上把日志发我 |
| `bash: setup.sh: No such file` | 部署包没传上去 | 本机重跑 `upload.ps1`，看它 ③ 段是否报失败 |
| 上传中途断了 | 上行带宽抖动 / 笔记本休眠 | 重跑 `upload.ps1`，已传完的按字节数比对跳过，只补没传完的那个 |
| `Permission denied (publickey,password)` | 公钥没加到**这台**实例上 | 控制台重新加；AutoDL 关机重开后要确认还是同一台 |
| 首帧锚定不生效 | 云端缺 `MiniMaxH3AddGuide` | 装上这个节点 |
| 出片比本地还慢 | 显存不够在疯狂 offload | 换 40G 卡，或在提示词层减少参考图数量 |

---

## 六、成本与取舍

- **只在出片时开机**。关机即停止计卡时费；没有扩容数据盘时关机后每天 0 元（详见第八章），所以「渲完就关」是标准玩法。
- 关机再开，**SSH 端口可能变**，记得回来改配置里的 SSH 端口。
- 5 秒一幕本地约 8~28 分钟（3060 Ti 8G 分块流式加载）；4090 24G 预计 2~4 分钟，A100-40G 更快。
  一次渲 9 幕武戏，云端两小时能跑完的量本地要跑半天 —— 这就是它唯一的价值。
- 首次部署里**只有约 300M 要从你家里传**（三链 LoRA 三条），39.5G 由云端自己下 —— 部署并不费力。
- 换实例别重新下：把模型放进 AutoDL 的**文件存储/网盘**，新实例挂载后 `ln -s` 到 `models/` 下。

---

## 七、技术说明（给以后改代码的人）

- 实现在 `modules/core/autodl_bridge.py`，配置在 `config/autodl.json`（按 mtime 读，改完刷新即生效）。
- 隧道命令本质是：
  ```
  ssh -N -T -o BatchMode=yes -o ExitOnForwardFailure=yes \
      -o ServerAliveInterval=15 -o ServerAliveCountMax=3 \
      -i <私钥> -p <ssh端口> \
      -L 127.0.0.1:<本地端口>:127.0.0.1:<远端端口> root@<host>
  ```
  - `BatchMode=yes` 是硬要求：否则没有密钥时 ssh 会卡在密码提示，管线永久挂起。
  - `ExitOnForwardFailure=yes`：本地端口被占要立刻报错，不能假装起来了。
  - `ServerAliveInterval`：半死的隧道必须主动退出，不然渲染会一直等一个不存在的回应。
- 隧道通了之后 `.port`（= 本地端口）直接交给 `build_render_args`，与本地 ComfyUI 完全同构。
- 停止渲染时向远端发 `/interrupt`（ComfyUI 原生），连续打几次，逻辑同本地 §`_interrupt_patrol`。
- 单例复用：同一份配置不会重复起隧道；配置变了才重建。

---

## 七、关机后再开机：五步把 ComfyUI 拉起来

> 软件里有同一份指引：⚙ 设置 → ② 视频渲染后端 → 🟢 AutoDL → **📖 操作指引**。
> 那里每行命令都带「复制」按钮，还能直接点 **▶ 启动云端 ComfyUI** 远程拉起 —— 连 JupyterLab 都不用开。

**① 开机** —— AutoDL 控制台 → 容器实例 → 开机。
无卡模式（0.1 元/时）**起不了 ComfyUI**（2G 内存不够），只能传文件、看目录。

**② 进终端** —— 实例卡片「快捷工具」→ JupyterLab → Launcher 里点 **Terminal**。

**③ 粘这一条**（幂等：已在跑就只报告不重启；启动后自己等 6006 应答，最长 90 秒）：

```
bash /root/autodl_deploy/restart_comfy.sh
```

成功输出长这样：

```
✅ ComfyUI 已就绪  http://127.0.0.1:6006

--- 显卡 ---
NVIDIA GeForce RTX 4090 D, 0 MiB, 24564 MiB
--- 模型 ---
  diffusion_models   2 个文件
  text_encoders      2 个文件
  vae                3 个文件
  loras              3 个文件   ← 三链（Combat / Motion_Repair / KinetiX），少一个就补
```

显卡 `0 MiB` 是正常的 —— 模型还没加载，首次提交渲染才会吃到 22G。

**④ 回本机** —— 先核对控制台「登录指令」的 host 与端口有没有变。变了要先改
`config/autodl.json` 的 `ssh_port`（或界面里那格），再点「🔗 连隧道」→「🩺 环境自检」。
**端口不改，隧道一定连不上。**

**⑤ 要强制重启**（改了节点、装完包）时加参数：

```
bash /root/autodl_deploy/restart_comfy.sh --force
```

### 用「自己保存的镜像」开的新实例

镜像只打包系统盘，数据盘 `/root/autodl-tmp` 是空的。先恢复代码与节点：

```
bash /root/autodl_deploy/restore_from_image.sh
```

它会报 `diffusion_models / text_encoders / vae / loras` 各缺几个文件，然后按提示补模型
（`bash /root/autodl_deploy/fetch_models.sh` 云端直下，或本机跑 `deploy/autodl/upload.ps1`）。

### JupyterLab 打不开时直连

```
ssh -p <端口> root@<实例地址>
```

密码在控制台「登录指令」旁点复制。进去后同样跑上面两条命令。

---

## 八、关机到底花多少钱（官方口径）

| 项目 | 你的用量 | 免费额度 | 关机后每天 |
|---|---|---|---|
| GPU（4090D 1.98 元/时） | 关机即停 | — | **0 元** |
| 系统盘 | 30G | 30G 免费（Pro 版才收费） | 0 元 |
| 数据盘 | 50G | 50G 免费（**只有扩容部分收费**，0.0065 元/GB/日，且关机照收） | 0 元 |
| 镜像（若有） | ~5.5G | 30G 免费 | 0 元 |

**没有扩容数据盘的话，关机保留 = 0 元/天。** 代价有两条：

- **15 天不登录 → 实例被释放，数据全清。** 破解：每两周无卡开机（0.1 元/时）挂十分钟，成本几分钱。
- **关机后 GPU 不预留**，下次开机可能抢不到 4090D，要等或换主机。

真正做到「以后不用重传 40G」的组合：**关机保留实例（0 元）+ 顺手存一个镜像（0 元）**。

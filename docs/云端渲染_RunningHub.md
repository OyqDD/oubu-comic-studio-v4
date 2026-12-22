# 云端渲染（RunningHub）

工作台现在有两套"线上"能力，别混：

| 能力 | 引擎 | 走哪 |
|---|---|---|
| **出资产图**（角色/场景/道具） | 线上模型 API | ⚙ 设置 → 🖥本地 / ☁️线上模型 API → DashScope / 智谱 |
| **出片**（H3 视频） | 本地 ComfyUI 或 **RunningHub 云端** | ⚙ 设置 → **视频渲染后端** |

本文只讲第二项。第一项原本就有。

---

## 一、它是怎么接进去的

渲染管线编译在 `ui/layout.pyc` 里，后端地址写死成 `http://127.0.0.1:<port>`，端点只有四个：

```
POST /upload/image          上传参考图
POST /prompt                提交工作流，拿 prompt_id
GET  /history/<prompt_id>   轮询，完成时返回 outputs
GET  /view?filename=…       取回成片
```

所以**不改渲染代码**，而是起一个本地回环代理（`modules/core/rh_bridge.py`），把这四个端点翻译成 RunningHub 的：

```
/upload/image  → POST /task/openapi/upload      返 fileName，同内容只传一次
/prompt        → POST /task/openapi/create      整份 workflow 直传（不需要 nodeInfoList）
/history/<id>  → POST /task/openapi/status + /outputs
/view          → 下载结果文件到 %TEMP%/oubu_rh/
/system_stats  → 伪造成 Linux 云端实例（工作台「测试连接」会显示"云端实例"）
```

工作台把 `comfy_port` 换成代理端口就完事。**尾帧接力、断点续传、种子、参考图上限全部照旧**，因为它们都在管线里，跟后端无关。

---

## 二、配置（三步）

1. ⚙ 设置 →「视频渲染后端」→ 点 **☁️ RunningHub 云端**
2. 填 **API Key**（RunningHub 控制台 → API，32 位）
   - 「工作流 ID」**可以留空**：留空时把本机那份 H3 工作流整份提交
   - 实例类型：`默认 24G` / `plus 48G` / `ultra 84G`
3. 点 **🔌 测试连接** → 显示「Key 与上传都正常」即可 → 保存

测试连接做的事：往 RunningHub 真传一张 1×1 PNG。它同时验证 **Key 有效、网络通、上传权限**，几乎不花钱。

---

## 三、跑一幕会看到什么

```
☁️ 云端渲染：RunningHub（代理 127.0.0.1:54xxx → https://www.runninghub.cn，实例 plus）
🎬 ACT-02 开始渲染（第 1/2 幕）
☁️ 已提交 RunningHub 任务 19xxxxxxxxxxxxxxxx
...
📦 ACT-02 已归档
```

失败时不会静默卡住：

```
❌ RunningHub 任务失败：RunningHub 错误 xxx：...
```

或（提交阶段就被拒）

```
❌ 节点 RunningHub (...)
```

---

## 四、前提：RunningHub 上必须有这套节点与模型

H3 工作流用到这些**非标准节点**：

```
MiniMaxH3ReferenceToVideo   PT_H3ConcatAVLatent   VAEEncodeAudio
VAEDecodeAudio              ImageResizeKJv2       EasyCache
ReservedVRAMSetter          ModelAttentionBackend ComfyMathExpression
VHS_VideoCombine            easy clearCacheAll
```

还有模型：`qwen3vl_32b_minimax_h3_int8_convrot.safetensors`（27GB）、`minimax_h3_video_vae_fp16`、`minimax_h3_audio_vae_fp32`、两个 UNET。

**这些能不能在 RunningHub 共享实例上跑，取决于平台是否装了它们。** 判断办法只有一个：开云端跑一幕，看日志。

- 报 `Cannot execute because node X does not exist` → 平台缺节点
- 报 `Value not in list: ckpt_name/unet_name: 'xxx' not in [...]` → 平台缺模型

缺了怎么办，两条路：

| 方案 | 做法 | 适合 |
|---|---|---|
| **A. 在 RunningHub 上自建工作流** | 把 H3 工作流导入 RunningHub 工作台 → 装节点、传模型（需企业级/独享实例才有装节点权限）→ 拿到工作流 ID → 填进设置 | 长期云端出片 |
| **B. 换云 GPU + SSH 隧道** | 租一台带 ComfyUI 的机器（AutoDL / RunPod 等），照搬本机工作流，`ssh -L 18188:127.0.0.1:8188` 映射回来，工作台后端端口填 18188 | 想完全控制环境 |

方案 B 不需要改代码：工作台本来就把端口当参数传，原版 V6 的「☁️ 切到云端」就是这个思路。

---

## 五、已知限制

| 项 | 说明 |
|---|---|
| 中断 | 会调 `/task/openapi/cancel`，但**平台侧已排队/已开跑的任务不一定能立刻停**，钱可能照扣 |
| 缓存 | 结果文件落在 `%TEMP%/oubu_rh/`，按任务号命名，重启不会串 |
| 并发 | RunningHub 账号有并发上限，超了返回 `421`，日志会原样带出 |
| 断点续传 | 跨后端会失效：断点记录的是**服务端文件名**，换后端后那个文件不存在（本地↔云端切换请等整章跑完） |
| 资产出图 | 不受这个开关影响，仍走「出图引擎」那套 |

---

## 六、自测（不需要真 Key）

```bash
# 适配层单元自测：假 RunningHub + 假管线
python tools/test_rh_proxy.py

# 端到端：真渲染管线 → 本地代理 → 假 RunningHub
python tools/test_rh_pipeline.py 9
```

第二个会真的跑一遍 `batch_render_pipeline`（用假 mp4 顶替），验证上传、图片改写、轮询、下载、成片产出全链路。**不占 GPU、不花钱。**

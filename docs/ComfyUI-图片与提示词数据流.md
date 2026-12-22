# 图片与提示词是怎么进 ComfyUI 的

以 ACT-05（方镇海赠令牌，5 张参考图 + 中文台词）为例，全部结论都来自真实抓包，不是推测。

## 一句话结论

**图片走"文件上传"，提示词走"JSON 字段"** —— 两条完全不同的路，最后在同一个节点 `186 MiniMaxH3ReferenceToVideo` 会合。

| | 图片 | 提示词 |
|---|---|---|
| 传输方式 | multipart 文件上传 | 直接写进 workflow JSON 的字符串字段 |
| 接口 | `POST /upload/image` × 5 | 无独立接口，跟着 `POST /prompt` 一起提交 |
| 落点 | ComfyUI 的 `input/` 目录 | 节点 `138 PrimitiveStringMultiline` 的 `value` |
| 模型怎么拿到 | `LoadImage` 读文件 → 接进 `ref_image_0..4` | 节点 `186` 的 `prompt` 输入引用节点 `138` |
| 编码 | 原始 PNG/JPG 字节，不改分辨率 | UTF-8 明文，不转义、不翻译、不截断 |

## 实际调用序列（ACT-05 一次提交）

```
1. POST http://127.0.0.1:8188/upload/image    image=图片1.png          2,225,642 B
2. POST http://127.0.0.1:8188/upload/image    image=图片14.png           526,048 B
3. POST http://127.0.0.1:8188/upload/image    image=岷山令牌特写_r8t4.png  3,636,710 B
4. POST http://127.0.0.1:8188/upload/image    image=图片37.png           583,155 B
5. POST http://127.0.0.1:8188/upload/image    image=方镇海.png          1,801,947 B
6. POST http://127.0.0.1:8188/prompt          { prompt: { ...44 个节点... } }
7. GET  http://127.0.0.1:8188/history/pid123
8. GET  http://127.0.0.1:8188/view?filename=out_00001.mp4&subfolder=...&type=output
```

注意第 1–5 步的上传顺序**不是**参考图顺序（并发上传，谁先完成不一定），但每个文件回传的真实文件名会被准确写进对应槽位，所以顺序乱了不影响正确性。

## 第 1 步：把"图片1：楚夜_A常服_四宫格"变成一个本地文件

`server.py → build_render_args()`

1. 每条 ref 是 `"图片1：楚夜_A常服_四宫格"` 这种"键：说明"格式，取冒号前作为资产键 `图片1`；
2. `_asset_map()` 拿键去查 `assets_meta` + `assets/` 目录，得到真实路径；
3. 结果带进管线，位置固定：

```python
flat_sb["ACT-05"] = {
    "start": 20.0, "end": 25.0, "duration": 5.0,
    "prompt": "……中文提示词……",
    "refs": ["图片1：楚夜…", "图片6：方镇海…", ...],
    "dialogue": [{...}], "shots": [...],
}
```

`flat_sb` 必须是**扁平字典**（键直接是 `ACT-05`），渲染器就是 `storyboard_data.get("ACT-05")`；早期传嵌套结构导致提示词为空、时长退化 8 秒，就是栽在这里。

## 第 2 步：图片上传

渲染器对每张图：

```
POST /upload/image
  Content-Type: multipart/form-data
  field: image
  filename: 图片1.png        ← 保留原始文件名
  body: 原始文件字节          ← 2.2MB 也照传，本地不压缩
```

ComfyUI 存到 `ComfyUI/input/图片1.png`，返回 `{"name": "图片1.png", "subfolder": "", "type": "input"}`。

**尺寸不是在上传时改的**：全尺寸传进去，由工作流里的节点 `243 INTConstant`（参考素材短边分辨率 = 640）在 ComfyUI 内部缩放。

## 第 3 步：文件名写进 LoadImage，再接进参考槽

上传返回的 `name` 被写到对应 `LoadImage` 节点的 `inputs.image`：

| 槽位 | LoadImage 节点 | 实际文件名 | 来源 |
|---|---|---|---|
| ref_image_0 | 137 | 图片1.png | 图片1：楚夜 |
| ref_image_1 | 139 | 方镇海.png | 图片6：方镇海 |
| ref_image_2 | 146 | 图片14.png | 图片14：古庙内景 |
| ref_image_3 | 147 | 图片37.png | 图片37：构图站位 |
| ref_image_4 | 148 | 岷山令牌特写_r8t4.png | 图片29：令牌 |

然后 `186.ref_images.ref_image_0..4` 分别指向这些节点。

**关键规则**：`@图片N` 的 N 就是这条 refs 数组的下标（从 1 开始），**不是资产编号**。

实测把"需补"（缺图）挪到第 3 位：

```
refs: 图片1, 方镇海, 需补, 图片14, 图片37, 令牌
→  ref_image_0=图片1  ref_image_1=方镇海  ref_image_2=null
    ref_image_3=图片14  ref_image_4=图片37  ref_image_5=令牌
```

**后面的图不会往前顶**，空槽就是空槽——所以提示词里 `@图片4` 永远指第 4 条 refs，不会因为缺图而错位。

## 第 4 步：提示词直接写进节点

提示词不经过任何接口，就是 workflow JSON 里一个字符串：

```json
"138": {
  "class_type": "PrimitiveStringMultiline",
  "inputs": { "value": "【组02·第1/4幕·起】文戏·赠令牌\n\n一句话总述：……" }
}
```

`186.prompt = ["138", 0]`，即 H3 节点的文本输入直接引用它。文本编码器是节点 `128 CLIPLoader` 加载的 `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors`（与 ComfyUI 手工配置一致）。

实测中文 2645 字仍然逐字一致，换行、`@图片1`、全角标点全部保留，无 `\uXXXX` 转义、无截断。

## 第 5 步：其余参数也在同一份 JSON 里被改

提交前渲染器会把模板（48 节点）改成实际需要的（44 节点），差异如下（ACT-05 实例）：

| 节点 | 类 | 模板 → 提交 |
|---|---|---|
| 132 | PrimitiveFloat（时长） | 5.0（本幕 5 秒） |
| 131 | ComfyMathExpression | `max(5, round(a*24)) + (5 - (max(5, round(a*24)) % 17)) % 17` → 秒换算成帧并对齐 17n+1 |
| 115 | ResolutionSelector（一采） | 0.6MP → **0.4MP**，16:9，32 对齐 |
| 214 | ResolutionSelector（二采） | 0.8MP → **0.6MP** |
| 206 / 215 | INTConstant | 一采 **8** 步，二采 **6** 步（与 ComfyUI 手工配置一致） |
| 243 | INTConstant | 参考素材短边 608→**640** |
| 128 | CLIPLoader | **qwen3vl_32b_minimax_h3_int8_convrot**（A/B 时切 nvfp4_awq） |
| 127 / 306 | UNETLoader | 两次采样都用 **minimax_h3_ref2va_pruned_int8_convrot** |
| 129 | RandomNoise | 每次提交随机种子（界面上留空=随机，填正数=固定） |
| 149/150/151/170 | LoadImage | **整节点删除**，因为只有 5 张图 |
| 186 | ref_image_5..8 | `["149",0]…` → **null** |

`POST /prompt` 的 body 只有一个键：

```json
{ "prompt": { "115": {...}, "116": {...}, ... } }
```

## 第 6 步：出片怎么取回

1. ComfyUI 返回 `{"prompt_id": "..."}`；
2. 轮询 `GET /history/{prompt_id}`，成功后在 `outputs["168"]["gifs"][0]` 拿到文件名；
3. `GET /view?filename=...&subfolder=...&type=output` 下载 mp4；
4. 落到系统临时目录 `temp_render_act_1.mp4`（序号对应本批次的第几幕）；
5. 归档：`成片输出/分镜圣经_第八集_5s_ACT-05_20261019_xxxxxx.mp4`，旧片进 `成片输出/_旧版/`。

输出节点的文件名前缀是固定值（`2026-10-16/20261016_092737_Minimax_H3_...`），所以同一目录会反复覆盖，靠 `/history` 返回的实际文件名取件。

## 参考图会"抢戏"：ACT-110 的实例

- 现象：提示词写的是唐府夜庭院，但 @图片3（图片33 = 街巷里的蓝气少年）进参考后，成片有一半镜头变成夜晚街巷 + 路灯 + 涂鸦墙，主角衣着也跟着变。
- 原因：那是**场景图**（自带背景、光线、另一个人物），不是"纯素材图"；模型会把它的背景一起搬进来，光靠提示词里写"不要沿用背景"很难压住。
- 处置：把 @图片3 从该幕 refs 里去掉，蓝气改成纯文字描述（"从双拳与前臂翻涌的幽蓝气流，只裹住手与前臂"），场景只留 @图片4 庭院。
- 规则：references 里的图应"只含需要的那一个东西"——角色用定妆/四宫格、道具用纯底特写、场景用无人物空镜、构图图只留剪影；**不要把带人物的成片截图当参考图**。

## 容易踩的坑
| 现象 | 真实原因 |
|---|---|
| 出片跟提示词无关、时长退化成 8 秒 | `storyboard_json` 传了嵌套结构，渲染器 `get("ACT-05")` 取不到 → prompt 为空、duration 走默认 |
| 角色/场景串位 | `@图片N` 当成资产编号写了，实际是 refs 数组下标；缺图只留空槽、不顶位 |
| 换图没生效 | 上传保留原始文件名，若两个不同资产同名会互相覆盖（当前 65 个资产已核对，无重名） |
| 中文乱码 | 只在把 `json.dumps` 的 `ensure_ascii` 打开、或落盘用非 UTF-8 时出现；当前链路全程 UTF-8 + `ensure_ascii=False` |
| 干跑通过但真渲失败 | 干跑只截获到 `/prompt` 为止，不验证模型加载、显存、文件能否解码 |

## 怎么自己复核（不占 GPU）

```bash
# 单幕：打印完整调用序列 + workflow 与模板的差异
python _trace_comfy.py 5

# 单幕：打印关键节点（时长/分辨率/步数/采样器）
python _trace_nodes.py 5

# 在页面里：干跑自检，看提示词是否注入、参考图是否齐、时长是否生效
POST /api/dryrun {"acts":["ACT-05"]}
```

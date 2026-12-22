# 本地 Agent 网关：WorkBuddy / 豆包 调用工作台（CLI + MCP stdio）

只走本机回环：`http://127.0.0.1:7879`，不碰外网，不依赖字字动画/Omnis/即梦等线上服务。
实现：`tools/wb_bridge.py`（工具表 + 确认闸）、`tools/wb_cli.py`（终端）、`tools/wb_mcp_server.py`（MCP stdio）。

## 一、设计（借字字动画的元工具模式）

- 只暴露两个元工具，省上下文：
  - `wb_list_tools`：列出全部工具（名称/scope/是否需确认/参数说明）
  - `wb_call`：调用具体工具 `{tool, arguments?, confirm?}`
- **确认闸**：写/删/扣费类工具（`wb_pick_candidate`、`wb_delete_candidate`、`wb_export_jianying`、`wb_render_acts`、`wb_update_act`、`wb_workflow_save`、`wb_provider_set`、`wb_sync_project`）未带 `confirm=true` 时只返回 `{"ok":false,"needs_confirm":true,...}`，不动任何数据。Agent 必须先向用户说明并取得同意。
- 只读工具（`wb_health`、`wb_get_project`、`wb_get_act`、`wb_list_assets`、`wb_list_candidates`、`wb_render_status`、`wb_list_outputs`、`wb_workflow_*` 读取/预览）直接可调。
- 返回值全部 JSON；错误也返回 `{ok:false,msg}`，不抛未捕获异常。

## 二、CLI 用法

```bash
PY="python"
CLI="<工作台目录>/tools/wb_cli.py"

"$PY" "$CLI" list                                  # 列全部工具
"$PY" "$CLI" list 剪映                              # 关键词过滤
"$PY" "$CLI" schema wb_export_jianying             # 看某工具参数
"$PY" "$CLI" call wb_health                        # 只读检查
"$PY" "$CLI" call wb_get_project
"$PY" "$CLI" call wb_list_candidates --args '{"key":"图片1"}'
"$PY" "$CLI" call wb_upload_candidate --args '{"key":"图片1","file_path":"D:/豆包/版1.png","note":"豆包第2版"}'
"$PY" "$CLI" call wb_pick_candidate --args '{"key":"图片1","cid":"c20261219_154835_k8zp"}'          # 返回 needs_confirm
"$PY" "$CLI" call wb_pick_candidate --args '{"key":"图片1","cid":"c20261219_154835_k8zp"}' --yes    # 确认后执行
"$PY" "$CLI" call wb_export_jianying --args '{"draft_root":"D:/JianyingPro Drafts","register":true}' --yes
```

环境变量：`WB_WORKBENCH_URL`（默认 `http://127.0.0.1:7879`）、`WB_WORKBENCH_TIMEOUT`（默认 120 秒）。
退出码：0 成功；1 工具返回失败/需确认；2 用法错误。

## 三、MCP stdio（workbuddy 等支持 MCP 的客户端）

协议：按行分隔 JSON-RPC 2.0；实现 `initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`。

在 WorkBuddy 的 `~/.workbuddy/mcp.json` 里可加（**按实际路径；加完需在连接器管理页右上角点“信任”才会启用**）：
```json
{
  "mcpServers": {
    "oubu-workbench": {
      "command": "python",
      "args": ["<工作台目录>/tools/wb_mcp_server.py"],
      "env": {"WB_WORKBENCH_URL": "http://127.0.0.1:7879"}
    }
  }
}
```
调用示例（stdio 发一行）：
```json
{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"wb_call","arguments":{"tool":"wb_health"}}}
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"wb_call","arguments":{"tool":"wb_pick_candidate","arguments":{"key":"图片1","cid":"c..."},"confirm":true}}}
```
豆包：它的本地环境如果能跑命令，直接用上面的 `wb_cli.py list/call`（或读 `_inbox/字字动画参考/` 参考库 + 工坊导出的候选/草稿）；不能跑本地命令时，用工作台界面操作 + 把豆包出图放进抽卡候选。

## 四、工具清单（速览）

| 工具 | 类型 | 作用 |
|---|---|---|
| `wb_health` | 只读 | 缺图/无成片/候选/渲染告警/供应商 |
| `wb_get_project` | 只读 | 当前剧集概要 + 幕列表（不含长提示词） |
| `wb_get_act` | 只读 | 单幕完整分镜 |
| `wb_update_act` | 写·确认 | 改一幕 title/prompt/dialogue/duration/shots/refs（自动备份） |
| `wb_list_assets` | 只读 | 资产列表 |
| `wb_list_candidates` | 只读 | 抽卡候选池 |
| `wb_upload_candidate` | 写（无需确认） | 本地图 → 候选池（不碰主图） |
| `wb_pick_candidate` | 写·确认 | 候选设为主图（备份旧主图+刷新缩略图+写回 JSON） |
| `wb_delete_candidate` | 写·确认 | 删候选（不动主图） |
| `wb_export_jianying` | 写·确认 | 导出剪映草稿（可传 media_dir/draft_root/register/overwrite） |
| `wb_workflow_list` / `wb_workflow_get` / `wb_workflow_preview` | 只读 | 工作流注册表/读取/回填预览 |
| `wb_workflow_save` / `wb_provider_set` | 写·确认 | 保存工作流/切换资产引擎预留位 |
| `wb_render_status` / `wb_list_outputs` | 只读 | 渲染队列与成片列表 |
| `wb_render_acts` | 写·确认 | 提交渲染指定幕 |
| `wb_sync_project` | 写·确认 | 切换当前剧集目录 |

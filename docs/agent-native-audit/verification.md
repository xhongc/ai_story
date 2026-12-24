# 验证记录与覆盖边界

共享结构展开的 384 项后端回归、36 项 MariaDB、19 项前端及 6 项真实浏览器检查见[共享展开实施记录](../../backend/docs/node_expansion_rollout.md)。本轮不依赖模型，不部署。

最新实机记录见[真实 OpenCode 与浏览器验收](../../backend/docs/native_live_acceptance.md)：12 项浏览器和 6 项真实队列检查通过；实际 OpenCode 2.6.4 已连接 MCP，模型自主工具调用因当前模型网关不可达仍阻塞。不能再把下面基线中的“未运行浏览器/队列”当作当前结论。

本文件下面记录的是盘点阶段验证。后续第一批实现的 312 个后端测试、40 个 MariaDB 执行/并发测试、Linknow lint/build 和迁移检查结果见[实施记录](../../backend/docs/node_execution_rollout.md)；后续画布统一提交/Agent 执行的 347 项回归、38 项 MariaDB 测试及前端验证见[第二批实施记录](../../backend/docs/graph_execution_rollout.md)。仍没有真实模型验收或部署。

## 本轮实际验证

这是静态盘点交付，不宣称应用功能回归通过。实际运行的生成/检查命令和结果将在下方记录。

| 检查 | 状态 | 说明 |
|---|---|---|
| 仓库和既有改动确认 | 完成 | 工作区根不是 git repo；ai_story/linknow 为独立 repo，均有既有未提交改动。本轮不改动这些业务文件 |
| 前端模块、导入/重导出/lazy import、交互/请求/存储候选 | 完成 | 词法扫描 + 主链人工追踪，不是 JS 类型分析或逐按钮运行 |
| 后端业务、基础层、URL/router/action 和方法调用 | 完成 | Python AST；继承 CRUD 展开为候选；数据库写候选保留原 owner/行号 |
| MCP 工具 | 完成 | 静态展开工具定义有限循环，19 个；未连接实际 OpenCode 确认动态加载 |
| 静态证据再生成与 --check | 完成 | 466 个选定文件的指纹及索引；不代表全项目测试已通过 |
| 文档内部链接和功能/调用链编号 | 完成 | 链接指向实际文件，C01–C20 都有定义 |
| 应用 lint/build/Django 测试 | 本轮未运行 | 本轮仅增加盘点文档和独立静态生成器，未改应用行为 |
| 浏览器逐项操作、跨设备交叉编辑 | 未运行 | 应作为每个实施切片的必需验收 |
| Redis/MySQL 并发和故障注入 | 未运行 | 既有测试存在不代表当前环境执行成功 |
| 真实 OpenCode/SDK/付费模型/媒体输出 | 未运行 | 构建版本不等于部署版本，未花费生成费用 |
| 迁移/部署 | 未执行 | 模型新增字段或迁移文件存在不代表已应用 |

生成器会在解析已有 `config/settings/development.py` 时显示 Windows 路径转义的 SyntaxWarning；没有修改该文件，也不影响本次 AST 索引生成。

本轮 `python3 scripts/audit_agent_native.py --check` 返回成功；额外校验了 8 个 JSON 文件可解析、14 个文档相对链接有效、C01–C20 引用完整、60 个能力编号和 T01–T35 不重复/无缺失、19 个工具名唯一、MCP meta 路由挂载正确、外部 JWT refresh view 显式标为未解析、前端相对导入均能定位文件。索引整体约 2.5 MB。

## 现有测试资产

生成清单见 [test-index.json](evidence/test-index.json)。83 是测试相关文件数（含包初始化），不是通过用例数。重点复用：

| 领域 | 后端测试 | 前端测试 |
|---|---|---|
| 图/权限/历史/并发 | workflows `test_state_service/test_state_views/test_state_auth/test_state_concurrency/test_views`；mcp `test_native_state` | `stateEditing.test.mjs`、`storyboardDraft.test.mjs` |
| 导演台 | workflows `test_director_contract/test_director_state`；mcp `test_workflow_state`；agent `test_director_gateway/test_director_stream` | `directorScene/directorDraft/directorRig.test.mjs` |
| 剪辑/来源/媒体事实 | workflows `test_compositions/test_production_continuity`；mcp `test_composition_state` | `compositionSync/compositionDocument/composition/compositor/timeline/editorInteractions/webmDuration.test.mjs` |
| 工作室/生成/回放 | agent `test_workspace/test_run_events_redis/test_gateway_v2/test_project_delete`；mcp `test_workspace_media/test_rpc` | `workspaceUtils/agentMessage/conversationIndex.test.mjs` |
| 资产/模型/片段 | projects `test_publish_asset/test_text2image_assets`；models `test_services/test_audit`；prompts 相关测试 | 已有对应 UI 模块；按具体改动补必要验证 |
| 兼容与策略 | workflows `test_service_expiry_middleware/test_legacy_run_columns`；projects `test_queue/test_signals` | `editorChatTarget/panelLayout/advertisementStorage/chatPanelGeometry.test.mjs` |

这些测试的具体覆盖强度需要结合用例内容和执行结果判断。前端纯函数测试不能证明浏览器 WebGL、MediaRecorder 和真实素材播放正常。

## 实施后的关键交叉验收

1. 用户保留文本/图/时间线草稿，Agent 只改选中对象；未要求修改的内容、ID 和媒体关系保留。
2. 人和 Agent 同时修改同一版本，过期提交被拒绝；双方草稿能恢复；断线未知结果沿用原 request_id。
3. 同项目两个漫剧会话访问同一个文件，版本冲突可感知；不同用户/项目无法越界；重命名不让引用悄悄指向错误文件。
4. 文本、单图、参考图、视频、动态结构和所选子图执行遵守相同输入与模型校验；不支持的音频入口不误报可用。
5. 动态结构执行和展开分开验收，定义版本固定；重新展开不覆盖人工改动。
6. 批次部分成功后断线或 worker 重启，已执行任务不重复生成，未确认状态先查询。
7. 改角色/镜头设定只标记真实已知影响，不自动付费重做；旧输入未知不伪造来源。
8. 审批后候选或命令参数变化，重新校验；超预算和并发预算预占正确。
9. 停止后授权失效、排队任务不再启动；运行中供应商任务状态明确，不把远端 abort 回执当全部费用已取消。
10. 视频、图层、导演台无页面渲染产物与 UI 预览语义一致，且来源版本、文件、时长可验证。
11. 不可信素材内容不能扩大工具权限；日志、上下文和用户可见结果不暴露凭据。
12. Agent 声称完成前核对真实产物；只保存时间线、交付清单或生成文本不能称已导出成片。
13. 项目/画布切换、删除、退出、token 到期与服务有效期等边界反馈清楚，保留未保存内容。
14. 大图/长会话不全量塞入模型；范围读取、分页和版本校验兼容，不能因摘要过期而覆盖新事实。

## 后续验证命令约定

后端使用项目的 Django runner，例如：

```sh
cd backend
uv run python manage.py test apps.workflows.tests.test_views -v 2
```

具体测试随实现切片选择，不在本轮对所有未改行为盲目全量运行。并发语义必须使用生产同型数据库，Redis 回放用真实隔离实例。Linknow 改动后运行适用的 `node --test`、`npm run lint`，构建和浏览器验收按改动范围执行。

真实模型测试另记录模型、输入版本、任务 ID、费用上限、返回产物与检查结果。实施报告固定区分：代码完成、本地验证、真实模型验收、部署状态。

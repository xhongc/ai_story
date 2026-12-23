# 画布统一提交与 Agent 节点执行

实施日期：2026-12-22。范围是 Linknow React、共享 Django 后端和 MCP；不修改 Vue，不替换 OpenCode SDK。本记录接续 [节点执行底座](node_execution_rollout.md)。代码、本地验证已完成，尚未真实 OpenCode/模型验收或部署。

## 现在的行为

- Linknow 载入画布时自动准备版本保护，并在准备后重新读取，避免沿用启用前的旧快照。已有 `prepare_graph_access` 同时准备所属项目分镜保护的行为保留。
- UI 整图 PATCH 和 HTTP/MCP 完整候选状态使用 `save_graph_document -> prepare_graph -> WorkflowCanvasGraphSerializer`。旧 PATCH 只做字段/默认值/UUID 的格式转换，保持原响应形状；状态 PUT/MCP 使用完整严格契约。
- 独立 node/edge CRUD 仍保留兼容路由，但都在 `edit_transaction` 内对变更后的完整图执行同一校验。无效连线、环、非法尺寸、导演台场景或活动任务冲突使整笔事务回滚。UI、Agent 都不能在活动节点任务期间修改图；画布名称、视口等不改变图的元信息可以保存。
- `status/latest_output` 始终是运行事实。旧整图客户端传入时忽略，不再有未开启保护便能伪造运行事实的分支。严格状态协议直接拒绝这些字段。候选图支持稳定 ID 下的 key 互换；多端口同端点连线不会误判为环。
- 版本检查、写入、历史同事务；受保护资源的相同请求重放原回执，同键异参拒绝。独立节点/边删除丢失响应后也可重放，不因对象已删除便失去原成功结果。
- 独立节点修改和连线断开也通过共享事务标记真实下游失效，保留原产物；旧连线移除后原目标仍会被标记，不只沿新图查依赖。
- 完成/失败的 worker 写入按 canvas → run 顺序锁定，和编辑/执行准备保持一致，减少锁顺序反转。

## 用户如何授权执行

在当前画布把节点引用到 AI 对话，勾选“本轮允许 AI 执行引用的节点”后发送。默认不勾选；范围是本次引用中的可执行节点，每个本轮最多执行一次，可能产生模型费用。引用变化或发送后选项清除。文本、图片、视频、动态结构、分镜/提取和已有音频使用相同后台服务；普通 custom、group、director 不能借此执行模型任务。

前端在**本次 message 请求的顶层**传入：

```json
{
  "text": "按这些节点的设置生成，并核对结果",
  "ui_context": {"canvas_id": "当前画布 UUID"},
  "node_execution_authorization": {"node_ids": ["节点 UUID"]}
}
```

后端依据认证用户核验画布、节点归属、是否启用和可执行类型，记录明确范围，绑定本轮 run。`ui_context` 内同名字段、历史会话设置或模型文字不能成为授权。新 token 仅在本轮明确批准时含 `node_execution`；旧 token 和纯编辑 token 不会自动增权。新增节点、类型变更、换轮、停止/结束、账户/归属变化和到期均不能扩大范围。

次数由画布锁内的持久 `WorkflowExecutionRequest` 账本计算，按原始节点命令消耗；删除 run 行不恢复次数。相同 request_id 原样重试不再消耗；失败、unknown、记录缺失不能改新键绕过本轮限制。需要再执行时由用户新一轮明确授权。**这是调用次数限制，不是金额预算**；预算预占、供应商账单对账仍属后续任务。

## Agent 工具

`workflow.execute_nodes` 使用当前 token、schema_version=1、base_revision、request_id 和 nodes。每项可以传 node_id、input_payload、expected_contract_version 和 expected_schema_version。后端重读真实上游，拒绝注入 upstream_snapshot，不接受外部画布 ID、所有者或模型提供的运行事实。

```json
{
  "state_token": "系统注入，禁止展示",
  "schema_version": 1,
  "base_revision": 3,
  "request_id": "本轮稳定命令键",
  "nodes": [{"node_id": "授权节点 UUID"}]
}
```

工具复用 `submit_execution`，保留模型/结构/输入快照、事务派发和 worker 防重。任务来源记为 agent。`workflow.read_execution_request` 在当前画布图读取授权内按原键查询，和现有 HTTP execution-request 返回同一组任务字段。它可以在新一轮重新查询历史，不能借查询重新执行。

成功受理只表示 accepted/pending/queued；completed、normalized_output 和 bindings 才能证明实际结果。上下文明确告知 Agent 本轮执行授权范围，要求读契约、查原请求、不编造成功。

结束/停止后：工具立即拒绝新调用；派发与 worker 调用模型之前再次检查本轮存活。未启动任务会取消/失败并阻断依赖。**已送到供应商的任务可能继续，也可能产生费用**，这里没有增加供应商远端撤单或计费恰好一次保证。Agent 应查询结果后再结束本轮；本轮结束后未启动的依赖不会获得无限后台执行权。

## 响应丢失与界面同步

Linknow 整图保存先把完整原请求写入当前标签页 sessionStorage，再发请求；存储失败便不发送。网络/5xx 不确定时保留原键、原版本、原文档；刷新标签页后仍能读取该记录。后续保存先核对原回执，再提交新编辑；不强制覆盖，也不倒退到低于调用方已经知道的版本。409 提示保留草稿。关闭标签页会清除 sessionStorage，此机制不代替后续服务端草稿。

工具完成、对话结束和窗口重新获得焦点会尝试刷新。图版本变化使用已有草稿冲突保护；同一编辑版本也会核对节点执行事实。没有草稿时更新真实状态/产物投影并保留选择和布局；有草稿时保留草稿并提示结果待刷新。旧刷新响应不会覆盖较新的刷新结果。状态变化而产物未变化时不把旧产物重新盖到手工内容上。

这是当前入口的刷新闭环，不是完整业务事件 Outbox、跨设备实时订阅或服务端共享草稿。动态结构自动展开、批次派生也仍有浏览器逻辑，不把“执行了结构节点”说成“后台完成了所有展开”。

## 兼容与启用

本轮没有新增迁移；依赖上一轮的 `0015_node_execution`。上线前仍须在目标环境迁移并同步更新 backend/worker，保持缓存授权共享，运行 beat 或派发恢复命令。MCP 由当前注册表公布新增工具；必须在目标 OpenCode 上核对实际发现和调用，不能由源码注册推断已联通。

Linknow 已自动使用保护模式。尚未启用保护的旧 HTTP 客户端保留无 base_revision/request_id 的兼容行为，因此**不能对这些旧客户端宣称已具备版本冲突和持久幂等保证**；它们也受共同图结构校验和运行事实隔离约束。资源一旦开启保护，旧写入必须补充版本与请求键。没有新增“关闭保护/强制覆盖”路径。

回退可以停用新的对话执行选项/工具入口、保留查询和既有 UI 执行服务。不要关闭已经启用的版本保护，不删除历史/请求账本，不把未知投递改回 pending。旧 node-run CRUD、callback、工作室/项目写入尚未全量收口，继续按 T32 单独迁移；本轮不声称整个产品完成 Agent Native。

## 本地验证

- Django 回归：347 项，17 项因真实数据库或外部条件跳过，零失败。包括 workflows、mcp、ai_proxy、models audit 和 Agent 流授权生命周期。
- 隔离 MariaDB 11.8.6：38 项全部通过，包含真实双连接执行/提交竞争、重叠批次额度竞争、图与执行互斥、节点工具及图提交。不是生产 MySQL 精确版本验收；现有四项条件唯一约束警告保留。
- Linknow：16 项状态排序、原请求恢复、同版本执行事实与草稿保护的 Node 测试全部通过，lint/build 通过。构建保留既有大包提示。
- Django system check 通过，makemigrations --check --dry-run 无变化；静态证据生成/一致性检查与两个仓库的 diff 格式检查通过。

未执行：浏览器人工操作、真实 OpenCode 工具发现/模型调用、broker/worker 实例故障演练、业务库迁移、部署。上述自动测试不会调用付费模型，隔离数据库不连接生产。

复核命令（后端在 backend，前端在 linknow/tapnow-studio）：

```sh
env -u LIVE_MODEL_CONFIG uv run --no-sync python manage.py test apps.workflows.tests apps.mcp.tests apps.ai_proxy.tests apps.models.tests.test_audit apps.agent.tests.test_director_stream --settings=config.settings.test -v 1
TEST_MYSQL_SOCKET=/path/to/isolated/mysql.sock env -u LIVE_MODEL_CONFIG uv run --no-sync python manage.py test apps.workflows.tests.test_execution_concurrency apps.workflows.tests.test_state_concurrency apps.mcp.tests.test_node_execution apps.workflows.tests.test_graph_submission --settings=config.settings.test_mysql -v 1 --noinput
node --test src/services/recoverableGraphWrite.test.mjs src/services/executionFacts.test.mjs src/services/stateEditing.test.mjs
npm run lint
npm run build
```

本轮日志保存在 `/tmp/native-next-final-backend.log`、`/tmp/native-next-mysql.log`、`/tmp/native-next-final-js-tests.log`、`/tmp/native-next-final-lint.log`、`/tmp/native-next-final-build.log`。隔离数据库测试后已停止，未改生产库。

## 后续实机验收

[真实 OpenCode 与浏览器验收](native_live_acceptance.md)记录了已跑通的真实浏览器/MCP/Redis/Celery 链路、实机发现的四处修复，以及当前模型网关阻塞。模型自主工具调用和真实文本/图片/视频生成仍未通过，不能由局部实机结果推断整链通过。

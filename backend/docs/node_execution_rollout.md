# 节点能力契约、共享执行与幂等：实施记录

日期：2026-12-22。本轮主要改共享后端；Linknow 只补了一处执行前保存上传引用的调用顺序，不改 Vue，不迁移 OpenCode SDK，不部署。已有工作区修改保留。

## 已完成的范围

- 统一发布文本、图片、视频、动态结构、分镜、资产提取、音频，以及导演台/分组/占位节点的执行能力契约。后面三者明确不可通过通用节点执行；音频明确只是已有音频直通。
- 节点和批次执行 API、兼容 serializer 均委托同一 [execution_service.py](../apps/workflows/execution_service.py)，权限、参数、活动任务、拓扑、序号、结构/模型选择和写入不再各做一套。
- 增加持久请求收据、输入指纹和派发记录。重试返回原 run IDs；同键异参返回 409；事务回滚不派发；队列消息重复投递不会再次进入执行器。
- 接受时固定节点配置、上游关系/已有输出、动态结构内容版本和模型配置版本；批次内部依然读取本批次真实完成结果。配置变更不会偷偷换模型；模型被停用或修改后，worker 在模型调用前失败。
- 兼容视频旧时长格式（如 10s），规范为整数秒；上传图片可以作为真实上游引用。批次下游去掉已知的旧帧引用，接入本批次新结果；实际解析输入在调用执行器前记录。
- 增加授权范围内的只读 MCP 契约工具。不新增付费执行工具，不扩大已有 token 的执行权限。

这不是整个 Agent Native 改造已经完成。草稿/候选、业务事件、金额预算、SDK、完整结构输入/输出 schema 管理、服务端渲染和供应商对账仍在后续任务中。

## 接口与契约

### 能力发现

```text
GET /api/v1/workflows/canvases/{canvas_id}/node-capabilities/
GET /api/v1/workflows/nodes/{node_id}/capabilities/
MCP workflow.read_node_capabilities(state_token, node_id?)
```

两类入口复用 [node_capabilities.py](../apps/workflows/node_capabilities.py)。MCP 使用已有 graph 读取授权，没有增加新的写权限。结构定义按与现有 UI 一致的创建者/staff 范围过滤。目录返回可用模型的公开描述及已知视频限制，不返回 API URL、API key 或用户连接凭据。

契约包含 schema_version、contract_version、输入字段/类型、可编辑状态、系统事实、操作、输出字段及限制。动态结构另外返回内容版本。配置不完整的节点仍可以读取契约，configuration_errors 指出问题。

### 提交单节点

沿用现有路径和兼容响应：

```text
POST /api/v1/workflows/nodes/{node_id}/execute/
```

```json
{
  "schema_version": 1,
  "request_id": "edit-shot-01-attempt-01",
  "input_payload": {"instruction": "缩短这段文字"}
}
```

模型可以使用目录返回的真实 ID，未传时按现有默认选择规则解析并固定。明确提供了无效模型时拒绝，不再静默回退到另一付费模型。节点已保存配置提供默认值，显式输入优先；正文和生成事实不混写。

可选 base_revision 校验画布基础版本。可选 expected_contract_version、expected_schema_version 接受能力查询返回的原始版本；变化返回 409。新调用方应使用这些字段；旧 UI 请求没有这些字段仍可使用。

兼容 idempotency_key；与 request_id 同时提供时必须一致。返回新增 request_id、dispatch_state、execution_contract 和 replayed。首次接受 201，幂等重放 200；重放返回原任务当前状态，不新建执行。

### 提交选中子图

```text
POST /api/v1/workflows/canvases/{canvas_id}/execute_selection/
```

```json
{
  "schema_version": 1,
  "request_id": "selected-nodes-attempt-01",
  "nodes": [{"node_id": "填写当前画布真实节点 UUID", "input_payload": {}}]
}
```

一次 1–200 个节点。先锁画布再验证整个批次；存在重复、越界、停用、不可执行节点或无效参数时整批回滚。按拓扑创建任务，待上游完成再派发下游。内部依赖和失败阻断使用接受时的关系，不改为跟随后来图编辑。

旧批次请求的每个节点都带幂等键时，从这些键派生批次 ID；没有任何可靠键的旧请求仍可接受，但生成服务端 ID。**如果首次响应丢失且客户端没有预先保存键，无法保证重试识别为同一次操作。新客户端必须在发送前生成并保留 request_id。**

### 查询原请求

```text
GET /api/v1/workflows/canvases/{canvas_id}/execution-request/?request_id=原请求ID
GET /api/v1/workflows/node-runs/{run_id}/
```

请求查询按当前用户和画布校验，返回原 run IDs、当前状态、派发状态、接受时间和记录是否完整。不重新提交任务。运行记录缺失时明确 records_complete=false；重放请求遇到不完整历史拒绝重新生成。

## 幂等与事务边界

新增模型：

- WorkflowExecutionRequest：canvas/actor/request_id 普通唯一约束，存原始意图指纹和有序 run IDs。
- WorkflowNodeDispatch：每个 NodeRun 一条，存 pending/sending/sent/unknown/cancelled。
- WorkflowNodeRun.execution_context：服务端维护的配置、结构、上游和模型快照，执行输入不能伪造该字段。

请求锁定父画布后，依次做去重、版本/权限/参数检查、序号分配、任务和事件写入、派发意图写入。所有数据库写入同一事务；消息在 on_commit 中派发。批次有一个错误就没有新任务、派发记录或消息。

指纹固定原始执行意图，而不是每次重读后的默认值。重放不重新读取默认模型/结构来构造新请求。trigger_source 是来源描述，不是权限来源；UI 与后续 Agent 入口可以共用同一个已确认请求。

worker 在持久状态上原子领取。已运行、失败、完成或取消的任务不会因重复消息再次进入执行器；尚未满足依赖的 managed pending 任务不能被提前领取。正常旧记录保留兼容路径。

模型由执行期间的 provider_scope 固定，执行器不能因模型查询失败悄悄换供应商。当前只对共享服务创建的 managed run 提供这些输入/模型快照保证；旧 raw node-runs CRUD、项目阶段接口等的进一步收口仍属于 T32，不宣称它们全部已经迁移。

## 派发与恢复

| 派发状态 | 含义 | 处理 |
|---|---|---|
| pending | 已落库，尚未领取派发 | on_commit、定时扫描或管理命令补发 |
| sending | 派发器已领取，是否到 broker 尚未确认 | 查询原任务/worker；进程在此崩溃时不盲目自动重发 |
| sent | broker 提交返回，或 worker 开始执行已证实送达 | 查询原任务，不重新生成 |
| unknown | 发布抛出异常，可能已到 broker | 保留原任务，先核对；原请求重放不会再派发 |
| cancelled | 不再派发，或授权变化 | 明确取消/阻断状态，未调用模型 |

queued 表示本地已接受并安排，不是 broker 送达或生成完成回执。队列异常不抹掉请求收据，也不返回伪造成功产物。

增加 Celery beat 每 10 秒扫描 pending。未运行 beat 时可手动执行：

```sh
cd backend
uv run python manage.py dispatch_workflow_nodes --limit 100
```

命令只补发从未领取的 pending，不重置 sending/unknown。管理命令和定时扫描同样先检查可用性/授权，两个扫描器同时工作只允许一个领取。

本轮不承诺分布式“恰好一次付费”：供应商内部重试/收费语义、发送后 worker 崩溃、模型成功但结果保存失败，仍需后续对账和恢复。这里提供的是持久请求去重、原子领取、保留不确定结果且不自动重复调用。不要手动把不确定任务重置成 pending 来“恢复”。

## 迁移、启用和回退

新增迁移 `workflows.0015_node_execution`，依赖已有 `0014_media_inspection`。迁移只加表和 execution_context 字段，不回填旧幂等键，不声称旧任务已去重。

部署顺序：暂停旧 worker/请求派发并处理在途任务 → 备份数据库 → 应用迁移 → 配套部署后端与 worker → 启动 beat/派发恢复 → 验证能力读取、重复请求、状态查询和既有流程。不要在旧 worker 与新 worker 混跑时宣称重复消费保护已经全面生效。

回退前停止新请求与派发，核对在途任务；保留请求/派发/执行历史和备份。不能只回退旧 worker 后继续消费新任务，那会失去原子领取保护。没有执行本机业务数据库迁移或实际发布。

无新秘密环境变量。需运行配套 worker，pending 自动补发需 beat；否则使用管理命令。服务有效期和已有权限规则保持。

## 本地验证

以下均不调用真实付费模型，消息发布和执行器调用使用测试替身：

- 工作流、MCP、AI proxy、模型调用审计：312 个测试，14 个按环境条件跳过，无失败。
- 隔离 MariaDB 11.8：节点执行与真实双连接并发共 40 个测试通过，其中 4 个覆盖同键请求、活动节点、worker 领取和双派发器竞争。
- Django system check 通过；迁移一致性检查无遗漏。
- Linknow npm run lint 和 npm run build 通过。构建有 Node 废弃 API 和现有大 chunk 提示，不影响构建成功。

MariaDB 输出既有的条件唯一约束不支持警告；本轮请求去重使用普通唯一约束和父行锁。MariaDB 验证不能代替生产实际 MySQL 版本的发布前复核。

未做：真实 broker/Celery worker 故障演练、真实 OpenCode/模型调用、浏览器逐项验收、生产数据库迁移及部署。

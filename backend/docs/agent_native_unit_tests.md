# Agent Native 本地回归

## 运行

从 `ai_story/backend` 执行，使用内存测试数据库和 LocMemCache：

```bash
uv run python manage.py test apps.mcp.tests apps.agent.tests apps.workflows.tests --settings=config.settings.test -v 0
```

不要设置 `LIVE_MODEL_CONFIG`，否则会显式启用真实供应商验收测试。

## 本轮新增

`apps/mcp/tests/test_native_edit_lifecycle.py`：四个领域分别运行八个生命周期用例，共 32 项。走公开 MCP registry 和真实业务服务，不调用模型。

| 领域 | 实际业务状态 |
| --- | --- |
| 画布 | 节点、连线及画布版本 |
| 分镜 | 项目分镜集合及集合版本 |
| 导演台 | 节点中的完整场景及画布版本 |
| 剪辑 | 独立时间线文档及其版本 |

每个领域验证：预检无写入；预检后 UI 写入导致旧候选冲突；预检后授权撤销拒绝提交；新执行轮次使旧授权失效；旧请求重试返回原回执且不覆盖后续 UI 保存；提交重新校验预检后被修改的候选；账号禁用后拒绝读写；同一 request_id 换候选被拒绝。

`apps/mcp/tests/test_native_execution_worker.py`：5 项文本执行闭环测试。只 mock 模型 HTTP 请求和队列投递，直接运行真实 worker、执行器和持久化服务。覆盖流式结果落库及 UI/Agent 回执一致、重复请求和投递、HTTP 503、超时保留原结果、撤销后不调用模型。

## 同时回归的已有能力

| 范围 | 主要测试模块 |
| --- | --- |
| 状态契约、事务回滚、授权、版本 | `test_director_contract`、`test_state_service`、`test_state_auth`、`test_native_state` |
| 剪辑素材事实与独立版本 | `test_compositions`、`test_composition_state` |
| 节点执行授权、费用审批、模型锁定、幂等 | `test_execution`、`test_node_execution` |
| 工作室文件版本、草稿、事件、跨项目隔离 | `apps.agent.tests.test_workspace` |
| 图片/视频任务、引用版本、预算、停止与失败 | `test_workspace_media` |
| Agent runtime、状态工具接入、事件与停止 | `test_gateway_v2`、`test_director_gateway`、`test_director_stream` |
| 派生图、图层、生产连续性 | `test_expansion`、`test_layer_document`、`test_production_continuity` |

## 验证边界

本地 SQLite 不验证生产数据库的行锁竞争；LocMemCache 不验证真实 Redis Stream 的断线恢复。相关测试会按环境跳过，需要生产类型测试数据库或隔离的 `REDIS_ACCEPTANCE_URL` 另行运行。

mock 模型测试验证调用参数、业务约束、失败恢复和持久化，不验证模型能否理解自然语言并正确构造候选。真实模型验收是另一个显式启用的测试层。此次后端测试也不代表浏览器草稿保护、自动刷新和实际媒体渲染已经完成端到端验收。

# MCP 工具体验与薄 Harness

本改造保留 State over Action、领域服务、完整候选文档和原有授权。工具侧提供概览、历史、引导及等待；Harness 保留通用传输、消息与模型适配。

## 入口与能力

| 能力 | 工具/接口 | 行为 |
| --- | --- | --- |
| 工作概览 | `workflow.read_work_overview` | 画布版本、时间线元数据、节点任务和待审批候选，每类最多20项 |
| 原始历史 | `workflow.read_state_history` | graph/director/storyboard/composition 四个领域；摘要20项分页，change_id读详情 |
| 工具发现 | `tools.discover` | 首次返回业务组摘要，指定group分页读取契约，每页10项 |
| 通用调用 | `tools.invoke` | 分发到原领域工具，复用原授权、版本和幂等检查，禁止入口递归 |
| 局部文本编辑 | `workspace.patch_text` | 唯一old锚点与new文本；所有锚点基于原文，不可重叠 |
| 媒体事件读取 | `workspace.read_media_events` | 本轮任务的状态事件，按id续读与重放 |
| 工具端等待 | `workspace.wait_media_events` | 最长20秒，授权失效即停止，退出释放订阅 |
| UI事件流 | `/api/v1/agent/workspaces/{session_id}/media-events/` | JWT鉴权；普通GET返回JSON，SSE返回状态事件 |

概览明确标出未检查项：分镜、工作区媒体、本地草稿、素材可用性、渲染任务和交付状态。它不是全部任务中心，也不是跨领域原子快照，不能作为提交基础。

历史复用既有不可变记录，不建立Agent业务副本。摘要不加载大文档，详情保留原始版本与快照，历史不能直接覆盖当前状态。`work_overview`、`state_history`是独立capability，旧token不自动获得能力，执行撤销后不可读取。

## 错误与就地引导

RPC保留`error`，新增`error_code`与`guidance.next_steps`。分类依据异常类型和HTTP状态，不按中文内容猜测。409统一视为状态冲突，包括版本与请求键冲突。未识别的业务错误给保守建议；未预期异常不向客户端回传内部异常文本。

排队、执行、待审批、未知、已提交等状态附带引导。`valid=true`只表示预检，不表示保存。画布、分镜、时间线、导演台和资产目录读取提供领域下一步引导；直接调用与通用调用一致。领域已有guidance时保留。

## 可靠媒体状态事件

`WorkspaceGenerationEvent`与任务状态在同一事务写入，覆盖提交、worker领取、审批、取消、超时、成功和失败。只记录状态边沿，同状态重复写入不产生事件；预算对账等不改变状态的更新保持静默。

生产写入统一按session→job顺序加锁。同一session的事件提交串行化，防止自增ID先分配后提交导致游标跳过迟到事件。条件更新仍保留原状态/时间CAS条件，事件写入失败会回滚任务更新。

事件包含schema_version、id、原/新状态、session/run/request/job引用、时间和经过字段筛选的结果摘要。没有任务输入、模型凭据或授权声明。结果详情仍通过原job_id查询。

Redis Pub/Sub只发“changed”唤醒，不充当底账。通知丢失或Redis不可用时，从SQL续读；SSE最多10秒、工具等待最多5秒进行一次保底检查。消费者按事件id去重，保存next_cursor；has_more时立即续页。SSE支持Last-Event-ID，也接受after，连接最多15分钟并受JWT到期时间约束，持续检查用户及项目归属。

工作区媒体面板先通过`head=1`读取当前事件游标，再加载任务快照，再订阅游标后的变化，避免全量历史重放及快照/订阅窗口漏事件。事件表有session/id索引。已替换3秒查询循环：收到事件刷新待处理任务、已展示的历史和详情；生成成功通过原fileEpoch刷新工件列表，沿用现有草稿保护。断线显示提示并按原游标重连；终止鉴权错误后提供手动刷新入口。组件隐藏或卸载即关闭订阅。

事件不授予执行权限。旧轮次media token只能读取本轮历史事件，不能等待或发起新操作。任务结束后可通知用户，**不会自动开启新一轮Agent或重新发起付费任务**。本实现是自有业务事件与工具等待，不宣称实现新版MCP Tasks/Events扩展。

事件表只记录部署后的真实变化，不补造历史；旧任务的当前状态仍可从既有任务接口核对。删除会话/任务时事件按外键级联删除；没有新增自动清理底账策略。

## 精简发现模式与回退

默认开启精简模式（`AGENT_MCP_DISCOVERY_ENABLED=true`）。Gateway将远端MCP URL设为`?profile=discovery`，常驻只暴露`tools.discover`、`tools.invoke`两个入口，并使用精简画布提示词。

这不依赖宿主动态注册工具。业务组摘要保证可枚举发现，按需返回完整契约；通用调用仍走原handler。它按任务选择读取工具组，不是基于授权过滤的工具列表，也不承诺语义搜索召回率。发现结果不授予业务访问权。

原直接工具调用继续可用，现有SSE transport保留profile。将开关设回false并重启API/worker、重新发起Agent运行即可恢复完整列表与提示词，不需要回退数据。

## 局部文本提交

`workspace.patch_text`调用同一个`workspace.commit_file`服务，沿用路径隔离、文件锁、版本检查、提交回执与文件事件。请求指纹包含path、基础版本和全部编辑。重放先读取原回执，不要求重新匹配已经变更的原文；相同request_id搭配不同内容会冲突。锚点缺失、不唯一、重叠及版本过期都不会替换正式文件。

不对图编辑新增移动/排序等专用动作；完整候选状态仍是最终写入契约。

## 启用顺序

1. 先部署后端代码并执行`uv run python manage.py migrate`，新增agent迁移`0015_workspace_generation_events`；API与Celery worker必须一起更新。
2. 再部署Linknow前端。旧后端没有媒体事件路由时，新面板会显示连接错误，仍可手动刷新任务；应避免长期混用版本。
3. 精简模式默认开启；需要兼容完整工具列表时显式设置`AGENT_MCP_DISCOVERY_ENABLED=false`。`.env.example`与开发compose已提供开关。
4. 真实模型验收应覆盖：发现→概览→读取契约→候选校验→提交；媒体提交→事件等待→具体回执核对；人工交叉编辑、草稿保护、停止、断线续读。

测试环境关闭Redis唤醒网络访问，通过SQL和模拟通知验证功能。真实Redis跨进程唤醒、生产类型数据库并发锁以及真实模型验收需要单独环境验证。代码完成、本地测试不等于已部署。

## 本地验证结果

- `uv run python manage.py test apps.mcp.tests apps.agent.tests --settings=config.settings.test -v 0`：361项运行，353项通过、8项因环境条件跳过。
- `uv run python manage.py makemigrations --check --dry-run --settings=config.settings.test`：无遗漏模型迁移。
- Linknow `npm test`：133项通过；`npm run lint`通过；`npm run build`通过（保留现有大分包提示）。
- 两个仓库`git diff --check`通过。
- 未执行真实模型、浏览器人工验收、真实Redis跨进程/数据库并发验收；未部署、未修改业务数据库。

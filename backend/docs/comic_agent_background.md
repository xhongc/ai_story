# 漫剧 Agent 后台执行

## 请求与事件

1. `POST session/<scope>/message/` 在数据库事务中锁定会话及项目、保存用户消息和当前运行快照，提交后投递 `agent` 队列，返回 `run_id`（兼容 `stream_token`）。
2. `execute_workspace_agent` 独立调用 Agent，向 Redis Streams 写入事件，并将对应的回复、思考、工具调用、表单和事件位置保存到数据库。重复任务由 Redis claim 拦截；不自动重试模型请求。
3. SSE 只读取：每次连接先返回 `snapshot` 与 `id`，再 `XREAD` 读取其后的事件。客户端携带 `last_event_id`；服务端以完整快照重新对齐，因此旧位置或过期 Redis 记录不会造成内容重复或缺失。
4. 任务终止时，在同一数据库事务中保存最终历史消息并释放运行锁，然后发布 `done`。发布失败也可通过数据库恢复完成状态。
5. 刷新/离开页面只取消 SSE；工作室重新加载后根据 `running` 和 `run` 自动订阅。表单回复仍发送到原来的远端会话。

运行状态：`queued → running ↔ waiting → completed / failed`；用户停止经 `stopping → stopped`。
停止失败保留运行锁，避免旧 Agent 尚未中断时提交新任务。执行中不能清空会话。

## 部署

- `agent-worker` 消费 `agent` 队列；原 Celery worker 继续消费媒体任务。不能只用单个并发槽同时处理 Agent 和它等待的媒体任务。
- 本地执行 `ai_story_agent/start-agent-worker.sh`；后端和 worker 须使用同一数据库、Redis、模型开关（如 `AGENT_SHOW_FREE_MODELS`）、运行时凭据和工作目录配置。
- Redis 使用现有 `REDIS_PUBSUB_URL`，但实际调用 `XADD/XREAD`，不是 Pub/Sub。单轮事件及 claim 保留 24 小时。数据库快照和历史不随 Redis 到期删除。
- 无新增表或数据库迁移；沿用 `WorkspaceSession.payload`。
- 单轮软/硬时限为 7100/7200 秒，包括用户回答等待时间。异常或软超时保存已收集的回复并尝试中断远端，不自动重放付费操作。
- worker 进程被强制杀死或机器断电后不自动重提任务。恢复可查看数据库中的最近快照，使用停止按钮确认终止，再决定是否继续创作。

## 验证

`uv run --no-sync python manage.py test apps.agent.tests -v 1`

覆盖：发送即入队、SSE 不执行 Agent、断开订阅后 worker 完成、重连快照、重复任务、跨用户隔离、队列异常、停止排队任务、持久化思考/工具/表单。

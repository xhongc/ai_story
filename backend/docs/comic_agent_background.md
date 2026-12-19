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
- 本地执行 `ai_story/backend/scripts/start-agent-worker.sh`（VS Code 的 `Celery Worker`）：一个 worker 以 4 个 prefork 进程同时消费 `celery,agent` 队列。若 4 个槽都被等待媒体结果的 Agent 占用，媒体任务会无法执行；并行运行多轮 Agent 时应使用独立 worker。后端和 worker 须使用同一数据库、Redis、模型开关（如 `AGENT_SHOW_FREE_MODELS`）、运行时凭据和工作目录配置。
- Redis 使用现有 `REDIS_PUBSUB_URL`，但实际调用 `XADD/XREAD`，不是 Pub/Sub。单轮事件及 claim 保留 24 小时。数据库快照和历史不随 Redis 到期删除。
- 无新增表或数据库迁移；沿用 `WorkspaceSession.payload`。
- 单轮软/硬时限为 7100/7200 秒，包括用户回答等待时间。异常或软超时保存已收集的回复并尝试中断远端，不自动重放付费操作。
- worker 进程被强制杀死或机器断电后不自动重提任务。恢复可查看数据库中的最近快照，使用停止按钮确认终止，再决定是否继续创作。

## 验证

`uv run --no-sync python manage.py test apps.agent.tests -v 1`

覆盖：发送即入队、SSE 不执行 Agent、断开订阅后 worker 完成、重连快照、重复任务、跨用户隔离、队列异常、停止排队任务、持久化思考/工具/表单。

## Docker 启动

在 `ai_story/` 执行 `docker compose up -d --build`。API、`celery` 和 `agent-worker` 直接使用同一后端镜像；本地启动脚本不参与容器启动。worker 不再用宿主机源码覆盖镜像。

三个服务共享 `backend/data`（含默认 SQLite 数据库及 Agent 工件）和 `storage`（媒体输出），并共享模型、MCP 和 OpenCode 环境变量。提示词和技能仍从相邻 `ai_story_agent` 只读挂载。部署时须一并提供这两个资源目录。

默认连接同一宿主机发布的 OpenCode 9002 端口：`http://host.docker.internal:9002`。部署到其他主机或 Docker 网络时，在 `.env` 中设置 `DOCKER_AGENT_SERVER_BASE_URL` 为实际可达地址；不使用本地开发的 `AGENT_SERVER_BASE_URL=http://127.0.0.1:9002`。

OpenCode 也必须挂载同一宿主机 `ai_story/backend/data/agent_workspaces` 到 `/home/opencode/workspaces`。API 与 worker 使用 `/app/backend/data/agent_workspaces` 读写；传给 OpenCode 的路径是 `/home/opencode/workspaces`。目录属主需允许 OpenCode 的运行用户读写。

`AGENT_SERVER_PASSWORD` 与 OpenCode 的密码保持一致；`MCP_ACCESS_TOKEN` 用于工具鉴权；`AGENT_MCP_SERVER_URL` 必须从 OpenCode 容器可达。默认通过宿主机发布的 API 8010 端口访问。不要把 localhost 当作另一个容器。

首次部署先执行 `docker compose run --rm backend python /app/backend/manage.py migrate --noinput`，完成后再启动服务。worker 禁用自动迁移，避免多个进程同时改表。启动后用 `docker compose logs agent-worker` 检查 `agent` 队列已就绪。

## 生成成功但工件目录为空

工件统一写入 `AGENT_WORKSPACE_ROOT/<user_id>/<project_id>/`；同项目会话共享目录。
若图片出现在旧的 `<user_id>/<session_id>/`，先检查是否仍有更新前启动的 worker 消费 `celery` 队列。
Celery 不会自动重载 Python 代码。更新目录规则后，需要让旧 worker 完成在途任务并退出，再使用当前启动脚本运行；不要让新旧版本同时消费媒体队列。

恢复已有产物时，把已确认的原文件通过 `workspace.write_file` 写入当前项目目录，保留源文件并校验内容，不重提付费生成任务，也不覆盖同名的新文件。

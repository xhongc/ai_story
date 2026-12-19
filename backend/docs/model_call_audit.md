# 模型调用审计

Linknow 的「生成历史」读取 `/api/v1/models/usage-logs/`，记录的是每次模型调用，而非画布节点的最新输出。记录包含供应商/模型快照、调用来源、状态、用量、耗时及费用；删除模型不会删除历史。

## 记录入口

- `apps.models.audit.attach_audit` 在客户端工厂统一绑定同步、异步及流式调用，嵌套调用同一客户端不重复记账，不同客户端独立记录。
- `create_ai_client_for_user` 传递实际调用人；工作流、MCP 媒体任务通过 `audit_context` 传递项目、任务和来源。
- 普通聊天代理直接请求上游，在请求边界记录。
- OpenCode 的每条 assistant 模型消息独立记一条（包含工具执行前后的 LLM 轮次），按远程消息 ID 去重。每轮结束读取持久化消息，因此不依赖浏览器在线。未确认完成的消息标记为 incomplete。
- 普通 MCP 共享令牌没有用户身份，其调用保留为系统级记录，仅超级管理员可见；漫剧 MCP 的会话令牌能定位真实用户和项目。
- 工具状态查询、文件读写等未调用模型的行为不产生模型消费记录。

## 金额与用量

- 供应商明确返回的金额/积分记录为 `reported`；秘塔视频额外读取单任务 usage 获得 `total_credits`。
- OpenCode 的费用为模型价格计算值，标记 `runtime_estimate`，不是供应商账单。界面单独展示，不与实际报告混算。
- 不返回费用时保持 `cost=null`，绝不以 0 代替未知。币种及 credits 分别合计，不做隐式汇率换算。
- 保留上游 usage；展示输入、输出、缓存 Token、生成结果数等。无法确认实际视频时长时，单列申请时长。
- 流式接口直到读取最后的 usage 帧才发出 done，防止调用方提前停止读取而丢失 Token 数据。

## 权限与保留

API 为只读。普通用户只能看自己的调用（以及旧日志中能关联到本人项目的记录），超级管理员可看全部。API 与模型详情日志接口都执行相同隔离。请求/响应中的密钥字段、内嵌媒体会过滤；文本有长度上限。后台也禁止新增和删除审计记录。

旧日志尽量保留模型快照。上线前没有记录的请求无法凭空还原用量或费用，不从画布最新结果推算历史次数。

## 运行

执行 `uv run --no-sync python manage.py migrate models` 应用 0007、0008；部署代码后重启所有消费模型任务的 Celery worker。调用开始即持久化 running，硬退出后保留未完成状态，不自动重发付费请求。

验证：`uv run --no-sync python manage.py test apps.models.tests.test_audit apps.models.tests.test_openai_client -v 1`。

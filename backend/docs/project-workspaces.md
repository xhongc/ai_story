# LinkNow 项目与漫剧工作区

复用 `projects.Project`，不新增第二套项目模型：

- `Project → WorkflowCanvas`：一对多，保留原有关系。
- `Project → WorkspaceSession`：一对多，新增 `project` 外键。
- 会话的聊天记录、模型选择、生成请求仍属于会话；项目内会话共享同一份文件。
- 文件目录和 Agent 运行目录统一使用 `<user_id>/<project_id>`，项目改名不改变目录。
- 同一项目一次只允许一个创作会话执行；不同项目可独立执行。

## API

`GET /api/v1/agent/workspaces/?project=<uuid>` 按项目列出会话。
`POST /api/v1/agent/workspaces/` 接受 `project`，校验项目归当前用户所有。
未传项目时创建“未命名项目”，兼容旧客户端；返回值包含 `project`。
项目更新和工作流筛选复用原有 projects / workflows API。

## 旧数据

迁移 `agent.0003_workspacesession_project` 为每个旧会话建立独立项目，项目 ID 等于旧会话 ID。
因此旧文件目录、Agent 运行目录和对话引用无需搬迁，不合并不明归属的文件。
旧工作流保留原有项目关系。内部旧调用仍允许空项目并沿用会话目录，新 API 总是绑定项目。

本地开发库已应用迁移；其他环境需执行 `uv run --no-sync python manage.py migrate`。

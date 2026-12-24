# 导演台状态编辑：P0 写入清单与启用说明

## 已确认的写入路径

| 路径 | 内容 | 保护方式 |
| --- | --- | --- |
| Canvas graph PATCH / WorkflowCanvasGraphSerializer | 整图创建、更新、删除节点/边 | 画布行锁；启用后强制基础版本及请求 ID |
| Canvas PATCH / Node、Edge CRUD | 元数据与局部结构 | 同一 edit_transaction；禁止迁移归属 |
| materialize_node_schema_subgraph（目前未发现生产调用点） | 保留的子图生成函数 | system_graph_edit 获取同一画布锁，推进版本 |
| lifecycle、handle_node_run_completed、mark_nodes_status | 运行事实与失效状态 | 继续服务端维护，不向编辑接口开放写入 |
| Director state PUT | 已有场景内容 | 同一画布锁、严格契约、历史和幂等 |
| Director history POST | 撤销 | 作为新条件提交，版本冲突拒绝 |
| Canvas DELETE | 删除画布 | 行锁；已启用时校验基础版本 |

工作区文件继续作为资料/草稿，不自动写入场景；场景权威源保持 WorkflowNode.config_data.directorScene。

## 契约

前端 `directorCatalog.js` 为契约源，后端发布时携带 `apps/workflows/contracts/director-v2.json`。
从工作区运行 `node linknow/tapnow-studio/scripts/syncDirectorContract.mjs --check` 检查一致性；去掉 `--check` 更新。
部署运行不依赖两个仓库相对位置。新场景严格拒绝无效数据；旧格式需先经前端现有 normalize 流程确认保存，再启用。

## 默认可编辑与部署

画布、导演台和剪辑台默认允许当前用户的 Agent 编辑，不再提供单独的授权开关。
部署支持版本协议的前端和后端，并执行完整迁移；`0011` 移除画布开关，`0012` 移除导演台和剪辑台开关字段，`0013` 移除分镜开关。

发送画布或导演台对话前，前端保存当前编辑并自动准备版本保护。后端发放当前执行的短期令牌时也会准备保护。
已有画布无需手工启用；保护后的旧客户端缺少版本号时会被拒绝，不能降级成无条件覆盖。

MCP 使用 workflow 状态工具；短期令牌绑定用户、项目、画布、会话及当前 run。默认能力为 graph、director、composition、storyboard，项目分镜版本保护也自动启用。
轮次结束、停止、新请求使旧授权失效。共享 MCP 连接凭据不赋予画布权限。已有 token 不会自动扩大能力，更新后需发起新一轮对话。
OpenCode v2 通过现有 MCP 注册链路获取工具。应在部署环境验证运行时连接、Redis 共享缓存和工具反馈。

## 回退与验证

需要中止执行时使用现有停止会话功能；不要关闭 state_revision_enforced 或恢复无条件覆盖。
升级涉及删除旧开关字段，前后端应配套发布。保留历史表、工作区和本地草稿。发生冲突时 UI 停止自动保存，提供草稿导出和显式重新载入。

本地 SQLite 可验证契约、权限、API、幂等和旧版本拒绝，但不能证明 MySQL 行锁并发语义。上线前必须在生产同型数据库上验证两个连接同时提交和系统子图生成与用户保存竞争。

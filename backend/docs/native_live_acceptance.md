# 真实 OpenCode 与浏览器验收（2026-12-22）

本轮结论：**真实浏览器和真实 MCP/后台队列链路通过；OpenCode 2.6.4 启动并连接 MCP，通过运行时查询确认 connected，但模型自主调用工具的完整验收被当前模型网关阻塞，不能标记通过。**

代码承接 [画布提交与节点执行](graph_execution_rollout.md)。没有修改 Vue，没有部署，也没有修改既有业务数据库或启用其他付费模型。

## 环境与证据

独立目录 `/tmp/ai-story-native-live.kje3q1r3`，独立 SQLite 数据库、Redis 6391、Celery solo worker、Django 8010、Vite 5176、Chromium 和实际 OpenCode 2.6.4 容器。只从原有配置只读复制当前启用的助手模型到隔离库，不复制用户、项目、会话等业务数据。使用单独测试账号、画布和令牌；运行日志/凭据保存在权限为 0700 的临时目录，凭据文件为 0600。

共享证据已脱敏并检查不存在已知 JWT、state_token、模型密钥或运行时口令：

- [汇总](../../docs/verification/agent-native-live-2026-12-22/summary.json)
- [实际运行时版本](../../docs/verification/agent-native-live-2026-12-22/runtime-info.json)
- [OpenCode 查询到的 MCP 连接状态](../../docs/verification/agent-native-live-2026-12-22/runtime-mcp-status.json)
- [12 项真实浏览器结果](../../docs/verification/agent-native-live-2026-12-22/browser-checks.json)
- [6 项真实队列结果](../../docs/verification/agent-native-live-2026-12-22/real-queue-checks.json)
- [执行授权截图](../../docs/verification/agent-native-live-2026-12-22/execution-approval.png)
- [草稿冲突及可用恢复入口截图](../../docs/verification/agent-native-live-2026-12-22/draft-conflict.png)
- [模型连接阻塞](../../docs/verification/agent-native-live-2026-12-22/model-blocker.json)

## 真实浏览器检查

使用产品 `/studio/` 页面和实际组件，没有替换后端响应：

1. 双击文本节点，编辑，实际自动保存，核对服务器文档与版本增加。
2. 引用节点，确认执行授权默认关闭且显示明确范围/次数/费用提示。
3. 勾选后实际发送 message，检查顶层 node_execution_authorization 只包含所引用节点。为避免等待不可用模型，此项阻断 SSE 传输，随即点击真实停止按钮，调用实际 abort 接口；不声称模型生成成功。
4. 测试驱动经实际 HTTP MCP 读回浏览器已保存状态。
5. 纯图编辑授权尝试 execute_nodes，被拒绝。
6. 经实际 HTTP MCP 修改节点标题，窗口获得焦点后页面显示新标题；重放原请求返回同一回执。
7. 从 HTTP 状态入口提交旧版本，返回 409。
8. 对一个**真实成功保存的请求**丢弃浏览器回执，随后继续编辑。抓取真实请求验证先原键、原参数重放，再以新版本写入后续编辑；没有伪造保存响应。
9. 本地保留草稿，同时经 MCP 提交远端修改，确认旧写入冲突；页面保留本地文字，并显示可点击恢复入口。实际下载草稿 JSON，核对文件内包含未保存内容。
10. 核对未要求修改的第二个节点及其稳定 ID、字段保持一致。
11. 撤销本轮授权后，实际 MCP 再读被拒绝。
12. 页面没有 JavaScript 异常。

这里的 MCP 调用由验收驱动明确发起，不是模型推理出的工具调用。它验证浏览器/API/MCP/共享服务之间的真实互通，不把这部分冒充自主 Agent 验收。

## 真实后台队列检查

用一个本地创建、可实际读取的 1 秒 WAV 和已有音频直通能力，避免付费模型阻塞其他验收。该模式是 uploaded-audio，不是 TTS 或音乐生成。

经真实 HTTP message 明确授权节点，然后实际 HTTP MCP execute_nodes → WorkflowExecutionRequest/outbox → Redis broker → Celery worker → completed/normalized_output。核对只存在一条请求、一条任务、派发为 sent、结果来源和媒体地址正确。

原键重试返回原任务，新键再次执行被额度限制拒绝，撤销后不能重放执行。所有六项通过，队列执行未调用模型。本轮没有做 broker 进程崩溃、worker 中途崩溃或供应商账单对账实验。

## 验收发现并修复的问题

1. **标题已保存但界面不更新**：载入节点时，旧 config_data.label 覆盖了共享字段 title。两个载入位置现在使用同一标签解析函数，以 title 为准；补了标题与旧标签冲突的测试。
2. **任务创建成功但 MCP 回执 HTTP 500**：DRF 数据里的关联 UUID 仍可能是 UUID 对象。MCP presenter 统一用 DjangoJSONEncoder 转成 JSON 基础类型，使 content 与 structuredContent 一致；补了实际 HTTP MCP execute/query 回归，避免只测函数返回而遗漏传输层。
3. **未知图保存后，视口保存抢先触发冲突**：先前的单元测试只覆盖连续图保存。共享请求恢复器增加 recover，画布元信息更新先核对原图请求回执，再使用确认版本；浏览器实际丢失回执后已复测通过。
4. **冲突提示被浮动标题栏遮住**：截图发现文字虽然存在于 DOM，但用户看不见。调整提示位置和按钮样式；实际命中测试与草稿下载确认可点击。

## OpenCode / 模型未通过的部分

- 实际 `/api/info` 返回版本 2.6.4，`/api/model` 能列出并启用当前模型，`/api/mcp` 返回 ai-story-workspace connected。
- Django 实际初始化远端会话、写入画布指令并提交了只读提示词，但未获得可验证的自主工具调用或最终模型结果。
- 当前唯一启用的助手模型是 deepseek-v4-pro。针对同一模型的最小请求，直连约 10 秒连接超时，经现有本机代理请求约 10.65 秒返回 502。没有切换到未启用的付费模型。
- 已询问用户提供或指定可访问的助手模型入口。当前缺失的是模型网关连通性，不是 MCP 服务启动；runtime_available 仅表示运行时已加载配置，不等于模型供应商可达。
- 已中止本轮卡住的远端只读会话，没有确认的生成成果；未核对供应商账单，不声称收费恰好一次或零费用。

待模型可达后，必须补做：从真实浏览器发送要求 → 模型自己读取契约/状态 → 构造并提交候选 → 独立授权下执行 → 查询 completed 和真实结果 → 页面回显 → 停止/换轮后不能继续执行。图片、视频真实供应商生成，以及动态结构的模型输出/展开，也不能因音频直通通过便标为已验收。

## 回归与复跑

修复后的最终回归：Django 348 项，17 项因外部条件/真实行锁数据库跳过，零失败；前端 18 项通过；lint/build 通过，构建保留既有大包及弃用提示。本轮没有重复 MariaDB 并发测试，不把 SQLite 实机结果当行锁并发证明。

可复用驱动：

- `linknow/tapnow-studio/scripts/verify-native-state-browser.cjs`
- `ai_story/scripts/verify_native_mcp_bridge.py`
- `ai_story/scripts/verify_native_queue.py`

驱动仅用于隔离验收环境，需要显式 `ACCEPTANCE_ALLOW_WRITES=1`，会创建数据、提交修改和执行已有音频任务。`ACCEPTANCE_ROOT` 的 private/fixture.json 保存测试用户 JWT、user_id/project_id/canvas_id/node_id/keep_node_id/provider_id，private/secrets.json 提供测试 MCP 凭据；测试设置、服务和权限必须与这些数据对应。不得用真实业务画布作为 fixture。

```sh
# 在 Linknow tapnow-studio 目录；Playwright 可使用现有外部安装，不改产品依赖。
ACCEPTANCE_ALLOW_WRITES=1 ACCEPTANCE_ROOT=/path/to/isolated-fixture \
  PLAYWRIGHT_MODULE=/path/to/playwright-core node scripts/verify-native-state-browser.cjs

# 在 backend 目录；把隔离设置模块所在目录加入 PYTHONPATH。
ACCEPTANCE_ALLOW_WRITES=1 ACCEPTANCE_ROOT=/path/to/isolated-fixture \
  PYTHONPATH=/path/to/isolated-fixture:. DJANGO_SETTINGS_MODULE=acceptance_settings \
  uv run --no-sync python ../scripts/verify_native_queue.py
```

驱动对应本次本地 8010/5176 端口，浏览器结果会写入 ACCEPTANCE_ROOT/artifacts；实际日志在同目录 private 中。临时环境在本轮结束时停止，数据和私有诊断保留以便更换可用模型后继续；没有发布、迁移或启动正式环境。

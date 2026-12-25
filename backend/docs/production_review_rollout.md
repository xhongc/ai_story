# 版本定稿与统一交付验收

## 本批实现

作品目标、成果定稿、检查报告、交付回执由 `projects.production_service` 提供共享业务服务。`ProductionRecord` 记录不可变历史，`kind` 区分 brief/review/assessment/delivery；每条记录有项目、操作者、request_id、请求摘要、数据与时间。没有复制分镜、时间线或媒体字节。

- 目标按完整状态提交（schema_version=1、base_revision、request_id、document），支持预检、版本冲突和原请求重试。目标包括说明、必需分镜、时长/尺寸/音频要求以及是否要求定稿。时长容差为 0.25 秒；空规格表示用户未设硬性规格。
- 当前分镜、已完成的关联生成记录、剪辑和成片可按精确版本定稿。撤销追加记录；base_review_id 阻止过期界面覆盖较新的审阅决定。新版不继承旧版定稿。
- 验收绑定目标、分镜集合、当前剪辑、成片快照、文件版本与定稿记录。复用交付清单、媒体规格和解码检查。unknown 是阻塞项。检查通过后等待用户确认，确认时重新核验业务版本与实际文件，成功后签发 accepted 回执。
- 用户可下载报告对应的精确文件版本进行审阅。交付确认代表用户主动认可内容，不声称系统能证明用户完整观看过视频。
- 状态读取中的 current 只表示业务记录版本一致，不表示重新检查过文件。读取不执行解码/模型检查，用户需显式点击检查。
- 费用未纳入本批交付验收，UI、报告和 Agent 协议均明确声明。自由文本的风格/叙事要求由用户最终审阅，不自动冒充模型质量评分。

## 界面及 Agent

工作室“分镜与关联素材”和剪辑台均有“版本定稿与交付验收”。展开时才读取状态；目标本地草稿可恢复，保存结果不确定的请求会保留原请求 ID，刷新后可继续核对。编辑器有未保存内容时禁用定稿/验收。

新增只读 MCP `workflow.read_production_status`，新签发 token 有 production_read 能力，旧 token 不自动增权；结束/撤销仍失效。Agent 可读取目标与阻塞项，定稿、目标确认、付费检查和最终交付没有开放自动批准工具。用户通过认证 HTTP 入口提交。

## HTTP

均在 `/api/v1/workflows/canvases/{canvas_id}/production/` 下：

- GET 根路径：目标、当前成果版本、定稿状态、最近 20 个报告/回执。
- PUT `brief/`：保存并确认目标；POST `brief/validate/`：预检。
- POST `reviews/`：request_id、target(kind/id/version)、action(approve/revoke)、base_review_id。
- POST `assessments/`：request_id、render_id；本地媒体检查不持有长数据库锁，写报告前重新检查版本。
- POST `acceptances/`：request_id、assessment_id；重新检查后签发用户交付回执。

身份和项目/画布范围均由服务端认证确定，不接受模型传入的所有权。

## 部署与回退

需要迁移 `projects.0012_production_records`。部署时在 backend 执行 `uv run python manage.py migrate`，然后部署匹配的 LinkNow 前端。没有新增环境变量和 worker 队列。现有 ffmpeg/ffprobe 不可用时检查返回 unknown，不能确认交付。

本批仅在测试库验证迁移，未对共享/运行数据库执行迁移，未部署。回退可移除前端入口/读写路由及 MCP 工具，保留表内历史数据。不要删除已有交付回执来回退。

## 验证边界

后端测试 mock 付费请求或慢探测边界，业务、事务、版本检查和回执真实执行；包含真实临时工作区文件替换后拒绝交付的用例。浏览器验收用真实组件、受控 API，覆盖草稿恢复、刷新后重试原请求、定稿、阻塞检查、精确文件下载、人工确认和旧报告失效。

```bash
cd ai_story/backend
uv run python manage.py test apps.projects.tests.test_production_service apps.projects.tests.test_production_catalog apps.mcp.tests apps.agent.tests apps.workflows.tests --settings=config.settings.test -v 0
uv run python manage.py makemigrations --check --dry-run --settings=config.settings.test

cd linknow/tapnow-studio
npm run lint
npm test
npm run build
# 先启动本地 Vite 服务；需要 playwright，可通过 PLAYWRIGHT_MODULE 与 CHROMIUM_EXECUTABLE 指定本地安装。
node scripts/verify-production-review.cjs
node scripts/verify-shot-production.cjs
```

SQLite 跳过生产数据库行锁测试，LocMemCache 不替代 Redis 验收。本机没有实际 ffmpeg/ffprobe 可执行程序，本批规格/解码集成使用 subprocess mock 验证；真实模型与真实渲染部署验收仍须单列。

## 已知范围

当前定稿媒体以分镜主链目录为范围：项目生成图片/视频与带分镜来源的工作室生成素材。无生成来源的上传素材尚无稳定可定稿身份；要求定稿的目标将据此阻塞。未要求定稿时仍检查来源新鲜度，未知来源不会自动放行。版本引用和定稿不自动替换时间线，也不删除旧素材。

统一验收覆盖技术条件和用户声明的最终内容确认，不包括跨集设定推理、全项目成本结算、任意上传媒体采用状态或自动美学验收。

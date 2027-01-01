# 工程化改造计划（Engineering Improvement Plan）

- 日期：2027-01-01
- 范围：`ai_story/` 主项目（后端 Django + 前端 Vue 2），涉及 `ai_story_agent/` 与 `linknow/` 的联动项会单独标注
- 性质：评审结论 + 改造清单，尚未实施；每项完成后勾选并补验证记录

## 1. 背景与目标

后端约 7 万行 Python、79 个测试文件，前端约 4.3 万行（87 个 .vue/.js 文件）。业务能力和测试量在增长，但工程化底座没有同步：**缺自动化质量门禁、环境配置漂移、生产安全默认值过宽、依赖存在 EOL/beta 版本、巨型文件难维护**。

目标（按优先级）：

1. 让"错误配置无法悄悄上线"——生产配置 fail-fast，删除代码里的默认凭据。
2. 让每次提交都经过最小质量门禁——CI 跑 lint + 单测 + 迁移检查。
3. 让本地开发与 CI 共用一套工具链——ruff / eslint / pre-commit / Makefile。
4. 收敛巨型文件和日志等长期债务，分阶段推进。

非目标：本计划不包含业务功能改动、不做大规模架构重写；Django 3.2→4.2、Vue 2→3 升级只做评估与路线，不在第一批动手。

## 2. 问题清单

### P0：上线风险（优先处理）

#### P0-1 生产安全配置默认值过宽
| 位置 | 现状 | 风险 |
|---|---|---|
| `backend/config/settings/production.py:8` | `ALLOWED_HOSTS = ['*']` | Host 头不受限 |
| `backend/config/settings/production.py:11` | `CORS_ALLOW_ALL_ORIGINS = True` | 覆盖了 base 中刻意收紧的白名单 |
| `backend/config/settings/base.py:14` | `SECRET_KEY` 有公开默认值 `django-insecure-dev-key-change-in-production` | 忘配密钥时仍能签发 JWT |
| `backend/config/settings/base.py:248` | `AGENT_SERVER_PASSWORD` 默认 `test` | 弱口令 |
| `backend/config/settings/base.py:251` | `MCP_ACCESS_TOKEN` 默认 `test` | MCP 接口弱口令 |
| `backend/config/settings/base.py:253` | `LINKNOW_REGISTRATION_INVITE_CODE` 默认 `charles` | 注册邀请码可猜 |
| `docker-compose-deploy.yml:4,16` | MySQL 默认密码 `aistory_4087` 写进 git | 凭据已泄露 |

**改造方案**
- `production.py` 增加启动校验：`DJANGO_SECRET_KEY`、`ALLOWED_HOSTS`、`CORS_ALLOWED_ORIGINS`、`MYSQL_PASSWORD` 缺失或等于示例值时抛 `ImproperlyConfigured`（可用 `django.core.checks` 注册 deploy check）。
- `ALLOWED_HOSTS`、`CORS_ALLOWED_ORIGINS` 改为从环境变量解析（逗号分隔）。
- base 中敏感项去掉可用默认值，仅允许开发 settings 提供 dev 默认（如 `AGENT_SERVER_PASSWORD` 默认空并由逻辑拒绝）。
- 删除 deploy compose 中默认密码，改为 `${MYSQL_PASSWORD:?required}`；**轮换已泄露的密码**。

**验收**：生产模式不设这些环境变量时启动失败且报错信息明确；`manage.py check --deploy` 无高危项；仓库全文 grep 不到 `aistory_4087`。

#### P0-2 Celery 默认加载开发配置
- 位置：`backend/config/celery_app.py:12` `os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings.base')`。
- 风险：worker 启动命令漏带环境变量时，以 `DEBUG=True`、SQLite、宽松 CORS 的 base 配置跑生产任务。
- **改造**：默认值改为 `config.settings.production`，或在未显式设置时启动即报错。同步检查根目录 `scripts`、`backend/scripts/start-agent-worker.sh` 等启动脚本是否都显式传入。
- **验收**：不设 `DJANGO_SETTINGS_MODULE` 启动 worker 时加载的是 production 或直接失败；单测覆盖。

#### P0-3 生产库默认回退 SQLite + 启动自动迁移
- 位置：`backend/config/settings/base.py` `build_database_config()`（无 `MYSQL_*` 时静默回退 SQLite）；`backend/docker/backend-entrypoint.sh:4-6` 每次启动都 `migrate`。
- 风险：
  - SQLite 配 gunicorn 多 worker + 多个 Celery worker 易出现 `database is locked` 与数据异常，且无日志告警。
  - 多副本/滚动发布时并发迁移抢锁；compose 中 backend 迁移与 celery 启动赛跑。
  - settings import 时 `print('程序启动数据库：MySQL')` 污染 stdout。
- **改造**：
  - `production.py` 中数据库配置缺失时直接失败，不回退 SQLite；把回退逻辑只留在 development。
  - 迁移从 entrypoint 默认行为改为独立一次性 job（compose `run --rm backend manage.py migrate` 或发布流程步骤），entrypoint 保留 `RUN_MIGRATIONS=0` 默认关闭或显式 opt-in。
  - 删除 import 期 `print`，改 `logging`。
- **验收**：production 无 MySQL 配置启动报错；compose 启动不自动迁移但文档化的迁移命令可用；滚动重启无迁移竞态。

#### P0-4 配置文档与代码漂移
- `.env.example:8` 写了 `DATABASE_URL`（代码未读取），`:20` `CORS_ALLOWED_ORIGINS` 在 production 中被 `CORS_ALLOW_ALL_ORIGINS=True` 覆盖；缺失 `MYSQL_DB_NAME/USER/PASSWORD/HOST`、`VIDEO_ANALYSIS_ROOT` 等实际生效项；`DEBUG=True` 无 settings 读取。
- `backend/config/settings/development.py:37` 混入 Windows 路径 `JIANYING_DRAFT_FOLDER = "D:\JianyingPro Drafts"` 且无换行结尾。
- **改造**：整理唯一的环境变量清单（类别、默认值、是否必填、读取位置），据此重写 `.env.example`；移除无效变量或让代码实际读取；把 Windows 路径改为环境变量/带默认的跨平台值。
- **验收**：清单中每个变量与 `os.getenv` 一一对应；新人在 `.env.example` 基础上可启动开发环境。

### P1：工程化基础设施（收益最大）

#### P1-1 CI 只有镜像构建，没有质量门禁
- 位置：`.github/workflows/docker-image.yml:5-14`，仅 `release` 分支 push/PR 触发，仅构建推送镜像；`main` 提交无 lint/测试/迁移检查；`IMAGE_VERSION: 1.0.3 # todo test` 手改，tag 固定 `版本号 + latest`，不可追溯。
- **改造**：
  - 新增 `.github/workflows/ci.yml`：push/PR 到 `main`/`release` 并行执行：
    1. 后端单测：`uv run python scripts/run_unit_tests.py`（已具备临时 SQLite/内存 broker 隔离）；
    2. `python manage.py check` 与 `makemigrations --check --dry-run`；
    3. `npm ci && npm run lint && npm run build`（frontend）；
    4. ruff 检查（见 P1-2）。
  - 镜像工作流版本号改用 `git describe`/commit sha，并保留 `latest`。
- **验收**：向 `main` 提 PR 自动触发并阻止不通过合并；镜像 tag 可由 git 提交追溯。

#### P1-2 后端缺少静态检查/格式化工具链
- 现状：`pyproject.toml` 无 dev 依赖组、无 ruff/flake8/black/mypy 配置；coverage 靠临时 `uv run --with coverage` 注入；`requirements.txt` 与 `uv.lock` 双份维护（Docker 实际用 `uv.lock`）；根目录 `main.py` 仍是 `uv init` 的 Hello 模板。
- **改造**：
  - `pyproject.toml` 增加 `[dependency-groups] dev`（coverage、ruff 等）与 `[tool.ruff]` 配置（先只启用 E/F/I，逐步收紧）。
  - 删除 `requirements.txt`，或标注为导出产物并加 CI 校验与 `uv.lock` 一致。
  - 删除无用 `main.py`；删除未引用依赖 `djangorestframework-jwt` 与未启用的 `django-celery-results`（见 P2-4）。
- **验收**：`uv run ruff check .` 通过基线；CI 执行；锁文件唯一来源。

#### P1-3 前端无测试，lint 未接入，构建产物入库
- 现状：`frontend/package.json` 无 `test` 脚本；`frontend/scripts/coverage-baseline.cjs` 注释明确"legacy frontend has no unit-test suite yet"，仅将所有源码记为 0 覆盖；无 prettier/format；`linknow/dist` 23 个构建产物提交在仓库中，前端镜像依赖它。
- **改造**：
  - CI 接入 `npm run lint`；加 prettier 配置与 `format:check`。
  - 引入 vitest + @vue/test-utils，先覆盖纯逻辑（API 封装、store、时间线计算）和核心组件 props 行为，不追求覆盖率。
  - `linknow/dist` 改为 CI/构建阶段生成，不提交仓库（需同步调整 `docker/frontend.Dockerfile` 与工作流里的 `test -f linknow/dist/index.html` 检查）。
- **验收**：CI 执行 lint + vitest；新 PR 的纯函数有对应测试示例；`linknow/dist` 不再出现在 git diff。

#### P1-4 缺少本地一键化与提交钩子
- 现状：无 Makefile/justfile、`.pre-commit-config.yaml`、`.editorconfig`；命令分散在 `AGENTS.md`、`CLAUDE.md`、各子目录。
- **改造**：根 `Makefile`（`make test-backend`、`make lint`、`make test-frontend`、`make check`）；pre-commit 配 ruff、eslint；`.editorconfig` 统一缩进/换行。
- **验收**：本地一条命令跑与 CI 等价的检查。

### P2：代码质量与长期债务

#### P2-1 巨型文件
| 文件 | 行数 |
|---|---|
| `backend/apps/projects/views.py` | 2527 |
| `backend/apps/projects/tasks.py` | 1385 |
| `backend/apps/models/services.py` | 1208 |
| `backend/apps/prompts/debug_services.py` | 1085 |
| `backend/apps/workflows/services.py` | 1003 |
| `frontend/src/components/canvas/ProjectCanvas.vue` | 3394 |
| `frontend/src/views/models/ModelCreate.vue` | 1919 |
| `frontend/src/components/content/StoryboardViewer.vue` | 1388 |

**改造方向**：后端路由层只做参数校验与编排，业务下沉 service；前端画布把状态、快捷键、导出逻辑抽 composable。按文件逐个拆，每次拆完跑对应测试，不要求一次性完成。

#### P2-2 日志体系缺失
- `backend/config/celery_app.py:76,83,89,95` 任务回调全是 `print()`；后端非测试代码 `print(` 共 96 处。
- production `LOGGING` 只有 console + root INFO，无 request id / task id 关联，无 Celery、Django SQL、第三方库分级。
- **改造**：统一 `logging.getLogger(__name__)`，为任务/请求注入 trace 标识；保留 JSON 结构化输出扩展点；`print` 清零（脚本类 CLI 输出除外）。
- **验收**：业务代码 grep 不到 `print(`；一次任务链路可在日志中串联。

#### P2-3 宽泛异常与占位实现
- 业务代码 `except Exception` 156 处（裸 `except:` 仅 1 处——保持零裸捕获）。逐模块收敛为具体异常或加日志后重抛。
- `backend/apps/projects/views.py:2018,2048,2057` 存在 `# TODO` 与 `"export_id": "TODO"` 占位返回：要么实现，要么下线接口并返回明确 501。
- 清理未跟踪也未注册的 `backend/apps/billing/` 死目录（本地存在、`git ls-files` 为 0、未出现在 `INSTALLED_APPS`）。

#### P2-4 依赖版本风险
| 依赖 | 现状 | 问题 | 动作 |
|---|---|---|---|
| Django | `3.2.15` 钉死 | 3.2 LTS 已于 2024-04 EOL | 评估升级 4.2 LTS，单独立项 |
| Vue | 2.7.x | Vue 2 已 EOL | 评估 Vue 3 迁移，单独立项 |
| Celery | `5.5.0b2` beta 钉死 | 生产用 beta | 升至稳定版 |
| djangorestframework-simplejwt | `5.3.1` | 在用 | 保持并跟进安全更新 |
| djangorestframework-jwt | `1.11.0`，代码已无引用 | 停维护、历史残留 | 删除 |
| django-celery-results | 在依赖中，但不在 `INSTALLED_APPS` | 无效依赖 | 删除或启用（二选一） |
| `redis:latest`（deploy） | 未固定 | 重部署被动升级 | 固定大版本并评估 Redis 持久化配置 |

#### P2-5 其他
- dev compose 与 deploy compose 不一致：deploy 里 `celery` 用 `-P gevent` 且依赖 `mysql service_started`（未等 healthcheck），dev 里用默认 prefork；`agent-worker`/`media-worker` 部署参数需与 dev 对齐并写进文档。
- `ai_story_agent/`、`linknow/` 被 compose 以 `../` 路径挂载，脱离本仓库目录结构即失效，需在 README 显式说明部署目录约定。

## 3. 分批推进计划

> 进度说明（2027-01-02）：第一批与第二批大部分已完成，见下方勾选与第 6 节验证记录；未勾选项保留为后续任务。

### 第一批（低风险、高收益，建议本周）
- [x] 新增 `ci.yml`：后端单测 + `check`/`makemigrations --check` + 前端 lint/build
- [x] `pyproject.toml` 加 ruff 配置与 dev 依赖组，接入 CI
- [x] production settings 增加关键环境变量 fail-fast 校验
- [x] 删除代码与 compose 中默认凭据；轮换已泄露的 MySQL 密码（**密码轮换仍需运维执行**，仓库内已无明文）
- [x] 修正 `.env.example` 与代码的变量漂移；清理 `development.py` 的 Windows 路径
- [x] 删除 `main.py`、`djangorestframework-jwt`、`django-celery-results`
- [ ] 删除或归档 `backend/apps/billing/` 死目录（先与负责人确认无本地用途）

### 第二批（2 周内）
- [x] 迁移从 entrypoint 挪到独立一次性 job
- [x] Celery 默认 settings 改为 production 并校验
- [x] production 数据库配置缺失直接失败，不再回退 SQLite
- [ ] `print` → `logging`，补任务/请求上下文与日志分级（已清理 `celery_app.py` 的 4 处 print，业务代码其余 print 待续）
- [x] 前端接入 prettier + vitest（先补纯逻辑单测）
- [~] `linknow/dist` 改为构建生成，调整镜像流水线 —— **调整**：`linknow` 源码在独立仓库，本仓库只有 vendored 产物且镜像流水线依赖它；当前保留 `linknow/dist` 并在工作流继续校验 `linknow/dist/index.html`，待 linknow 构建产物可拉取后再改为流水线生成
- [x] Makefile + pre-commit + `.editorconfig`

### 第三批（按季度排期）
- [ ] 拆分 `projects/views.py`、`ProjectCanvas.vue` 等巨型文件（逐个文件设 PR）
- [ ] 收紧 `except Exception`；处理 `projects/views.py` 的 TODO 占位接口
- [ ] Celery 升级到稳定版
- [ ] 对齐 dev/deploy compose 的 celery 配置，固定 redis 版本
- [ ] 完成 Django 3.2 → 4.2 LTS 升级评估报告
- [ ] 完成 Vue 2 → 3 迁移评估报告

## 3.1 验证记录（2027-01-02）

- 代码提交：`809d9f6 chore: 工程化改造第一批`、`f586dd3 ci: 修正 CI 工作流仓库根路径`（`origin/main`）
- GitHub Actions：
  - CI run `53162153917`（`f586dd3`）：success（后端 ruff / check / makemigrations check / 963 单测；前端 lint / vitest 5 项 / build）
  - Docker Image CI run `53162153892`（`f586dd3`）：推送 `xhongc/ai_story-backend:f586dd32a1e0`、`xhongc/ai_story-frontend:f586dd32a1e0` 与 `latest`
- 使用 Action 镜像（`f586dd32a1e0`，arm64 linux）的验证结果：
  - 生产 fail-fast：缺 `DJANGO_SECRET_KEY` → `ImproperlyConfigured: DJANGO_SECRET_KEY must be set to a non-placeholder value...`；缺 MySQL 配置 → `Production requires MySQL. Missing environment variables: MYSQL_DB_NAME, MYSQL_PASSWORD, MYSQL_HOST`
  - 一次性 migrate job（MySQL 8.2）：`MIGRATE_EXIT=0`，全部迁移应用成功
  - 创建超级用户成功；后端 gunicorn 启动正常
  - 接口（经 nginx 代理与直连均验证）：登录 200、`/api/v1/users/profile/` 200、`/api/v1/projects/` 200、`/api/v1/workflows/definitions/` 200、`/api/v1/models/` 200、`/api/v1/agent/models/` 200
  - 前端 nginx：`/` 200（linknow title `AISTORY | AI 漫剧创作与故事视频工作台`）、`/admin/` 200、`/admin/login/` 200、`POST /api/v1/users/login/` 经 nginx 200
  - 默认到期日行为：不设 `SERVICE_CUTOFF_DATE` 时 `/api/v1/workflows/definitions/` 返回 503 `{"error": "服务已到期，暂不可用", "code": "service_expired"}`；设置 `SERVICE_CUTOFF_DATE=2099-12-31` 后返回 200
- 结论：Action 打包镜像功能验证通过。

## 4. 通用验收与回滚

- 每项改造必须能由 CI 或一条明确命令复现验证；数据/配置类改动先在 dev 验证再上 deploy。
- 破坏性变更（迁移方式、删除依赖、删除目录）需保留回滚方案并在 PR 描述中写明。
- 第一批完成后更新本文件：勾选条目，并附上对应 PR/commit 与验证命令输出摘要。

## 5. 附：本次评审的核查依据

- 后端：`backend/config/settings/*.py`、`backend/config/celery_app.py`、`backend/config/urls.py`、`backend/scripts/run_unit_tests.py`、`backend/docker/backend-entrypoint.sh`（实为 `docker/backend-entrypoint.sh`）、`backend/.coveragerc`、后端各 app 文件规模统计、`grep` 统计（`except Exception` 156 处、`print(` 96 处、`TODO/FIXME/HACK` 4 处）。
- 前端：`frontend/package.json`、`frontend/config/webpack.common.js`、`frontend/.eslintrc.js`、`frontend/scripts/coverage-baseline.cjs`、`src` 文件规模统计。
- 流水线与部署：`.github/workflows/docker-image.yml`、`docker-compose.yml`、`docker-compose-deploy.yml`、`docker/Dockerfile`、`docker/frontend.Dockerfile`、`docker/nginx/frontend.conf`、`.env.example`、`.gitignore`、`git ls-files` 跟踪产物检查。

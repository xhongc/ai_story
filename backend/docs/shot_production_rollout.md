# 分镜与关联素材：第一批实施

## 已实现

- `projects/production_catalog.py` 从现有权威记录读取项目图片/视频、工作室媒体任务、当前画布时间线与成片快照。不建立第二份编辑状态，不扫描文件、不下载媒体、不触发模型调用。
- `GET /api/v1/workflows/canvases/{canvas_id}/state/storyboards/production/` 返回项目分镜版本、单分镜内容版本、生成记录的输入版本状态、关联片段范围、成片快照版本以及明确的覆盖边界。响应禁止缓存。
- 已有 `storyboards/impact/` 和 MCP `validate_storyboards` 复用相同目录，补充素材、时间线片段与成片记录。片段既可通过显式 storyboardId 关联，也可通过素材来源中的 storyboard_id 关联。
- 工作室增加“分镜与关联素材”入口，复用已有分镜编辑器、版本检查和草稿保护，展示生成来源、片段秒数、成片记录及修改影响。保存后刷新目录；目录刷新失败不误报分镜保存失败。

版本状态 `current/outdated/unknown` 只比较记录的生成输入与服务端已保存分镜。预览候选另外返回 candidate_content_version；未保存修改不会变成系统事实。纯排序不改变单镜头内容版本。

历史 GeneratedImage/GeneratedVideo 未建立统一生成输入快照，本批明确返回 unknown，不拿当前分镜冒充原输入。已生成不等于文件仍可用，目录不声称完成媒体探测。

## 范围限制与下一批

本批为方案 P0 的分镜主链增量：只索引有明确分镜关联的生成记录，时间线和成片限制在授权画布。未关联片段、节点输出、其他画布及未记录关系不能推断为不受影响。文件路径/URL、提示词和供应商信息不在结果中返回。

下一批仍需：稳定创作成果身份、图片引用到视频的完整版本依赖、采用/定稿记录、版本化创作目标以及统一交付报告/回执。本批不自动重新生成、替换素材或批准交付，不扩大已有 Agent token 能力。

## 启用和回退

无数据库迁移、环境变量和 worker 配置变更；部署 backend API 与 LinkNow 前端即可启用。回退前端入口及新增读 API 不影响已有分镜、媒体、时间线或成片数据。与工作区其他未提交改动分开审查。

## 验证

```bash
cd ai_story/backend
uv run python manage.py test apps.projects.tests.test_production_catalog apps.mcp.tests apps.agent.tests apps.workflows.tests --settings=config.settings.test -v 0

cd linknow/tapnow-studio
npm run lint
npm test
npm run build
# 本地 Vite 服务运行后；没有默认 playwright 安装时可显式设置模块和 Chromium 路径。
node scripts/verify-shot-production.cjs
```

浏览器验收使用真实 React 编辑器与受控 API，覆盖来源展示、时间范围、影响预览、冲突草稿保留、保存后刷新及目录读取失败。截图输出 `/tmp/shot-production-panel.png`。这不替代真实后端浏览器联调，也不表示真实模型验收或已部署。

SQLite/LocMemCache 下跳过的数据库行锁、Redis 和真实模型测试，不算本地通过。正式验证结果见本轮执行记录。

## 后续进展

版本定稿与统一交付验收已接入，见 [实施说明](production_review_rollout.md)。以上“下一批”中的稳定成果身份和跨媒体完整依赖仍是后续范围；本批不声明所有历史素材均可定稿或来源已补齐。

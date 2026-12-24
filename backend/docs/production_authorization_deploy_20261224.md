# 授权修复服务器部署验证（2026-12-24）

服务器：38.76.164.36，目录 `/opt/ai-story`，Compose 项目 `ai-story`。本机通过专用 Ed25519 密钥及 `ssh ai-story-production` 登录，技能已记录访问方式和实际部署布局；没有记录密码或私钥内容。

服务器此前禁用公钥认证。本次追加专用部署公钥，新增公钥认证配置，验证 sshd 配置后 reload，并用新连接验证 BatchMode 密钥登录成功；原密钥和密码认证保留。临时密码文件已删除。

## 更新与回退依据

备份在服务器 `/opt/ai-story/backups/20261224-authorization`：原 Compose、Nginx 配置、镜像 ID、原源目录/静态目录、压缩快照及 MySQL 单事务逻辑备份。数据库和上传素材未清空。更新前没有活动节点任务，两个工作进程 active 均为空。

服务器 backend、celery、agent-worker 使用只读 backend 源目录挂载，frontend 是 Nginx 加 www 挂载，镜像 pull 不会更新覆盖的目录。本次使用已提交发布后端源码及 `xhongc/ai_story-frontend:1.0.5` 的完整静态文件（含 admin），更新了挂载目录并应用迁移；Agent 固定到 1.0.5。后端镜像正在单独跟踪构建，未完成时仍保留原依赖基础镜像，修复源码已经由只读挂载生效。

新源目录需预建 data/media/logs 嵌套挂载点；首次启动因缺少挂载点被 Docker 拒绝，在执行迁移前补齐，随后迁移全部成功。没有因此修改数据库记录。

## 线上验证

- `/studio/` HTTP 200；实际 Chromium 登录独立测试账号、进入单独测试项目和画布，6 项线上检查通过。
- 执行复选框无需打开设置直接可见且默认不勾选；更换引用清除勾选。
- 实际 HTTP message 仅发送本轮引用节点授权；真实 abort 返回 200；下一条未勾选消息没有执行授权。
- 页面无 JavaScript 异常；未执行付费模型生成。
- 后端 healthy，MySQL/Redis healthy，所有应用服务 running。
- Django check 成功，migrate --check 成功；两个 Celery worker ping 成功。
- OpenCode v2 可达，版本 2.6.4。
- 服务器两个独立 Django 进程验证：35 字符授权引用通过共享缓存还原、保留原授权；撤销后拒绝访问，未输出签名令牌或引用正文。

证据在 `docs/verification/agent-native-flash-2026-12-24/production-browser-checks.json` 和 `production-execution-checkbox.png`。

镜像 CI：首次构建后端被闭源检查误报必需公开 JSON 契约而阻塞，已精确修复并以 release 提交 `0985e81` 重建。当前运行链接：https://github.com/xhongc/ai_story/actions/runs/51580611751 。CI 最终状态、后端镜像切换和摘要核对应以完成后的追加记录为准，不把源码更新等同于全部镜像发布。


## 最终完成状态

- release 提交 `0985e81` 的 GitHub Actions 三个任务全部成功（后端约 31 分钟双架构编译）。
- Registry 独立核对：三个镜像均存在 `1.0.5` 和 `latest`，同一镜像两个标签摘要相同，并同时包含 linux/amd64、linux/arm64。完整摘要见 `docs/verification/agent-native-flash-2026-12-24/published-images.json`。
- 服务器 backend、celery、agent-worker 已全部固定为 `xhongc/ai_story-backend:1.0.5`，Agent 固定为 `xhongc/ai_story-agent:1.0.5`；www 来源于已发布 frontend:1.0.5。实际摘要已写入服务器 images.lock，版本写入 deployed-version.txt。
- 切换最终后端镜像后，后端 healthy，应用服务 running，migrate --check=0，两 worker ping 成功；线上 6 项浏览器授权检查再次通过。短暂停用测试账号后的一次抢先检查进入登录页，待账号重新启用后完整重跑通过，随后测试账号再次停用；没有把登录页 HTTP 200 算作流程成功。
- 本机专用 SSH 别名 `ai-story-production` 已验证 BatchMode 密钥连接，无需密码；临时密码文件已删除。技能存储在本机 Codex skills 中，不在公开仓库保存登录秘密。

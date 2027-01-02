# 漫剧创作 skill 与媒体工具

## 提示词

提示词归属相邻的 `ai_story_agent` 仓库：`ai_story_agent/prompts/comic_director.md` 负责会话行为；`ai_story_agent/.opencode/skills/comic-production/SKILL.md` 负责剧本、分镜、静帧和动作提示词及实际生成流程。`AgentGateway` 每轮读取两者，不需要重建 Agent 镜像。

联网检索使用 skills.sh，核对上游 GitHub 源文件后，参考 MIT 项目 [zenstory-ai/drama-skills](https://github.com/zenstory-ai/drama-skills) 的 `short-drama-storyboard`、`short-drama-image-prompts`、`short-drama-video-prompts`。选择它的原因是中文短剧分镜、首帧与动态描述分离，符合本项目流程。本地内容针对工作区和已有生成执行器重写，不安装第三方可执行脚本，不依赖上游目录规范或 API。检索于 2026-12-19，skills.sh 分镜条目约 5.9K 安装、源仓库约 6K stars；这些数字仅供来源评估，不代表生成质量保证。

## 启动

从 `ai_story/backend` 执行：

```sh
uv run --no-sync python manage.py migrate
uv run --no-sync celery -A config worker -l info
```

使用已有 Redis/Celery，Django 与 worker 必须连接相同数据库，使用相同 `STORAGE_ROOT`、`AGENT_WORKSPACE_ROOT`；本地调试可为 worker 设置 `DJANGO_SETTINGS_MODULE=config.settings.development`。新增任务后须重启已有 worker 以加载 `apps.agent.tasks.generate_workspace_media`。工具通过 `send_task` 入队，开发环境的 eager 配置也不会阻塞 MCP HTTP 请求。

每轮漫剧执行会通过 OpenCode v2 API 为当前独立工作区注册并连接 `ai-story-workspace` MCP，刷新工具目录，不依赖主目录继承。`AGENT_MCP_SERVER_URL` 默认 `http://host.docker.internal:8010/mcp/`，非 Docker 或远程部署需要设置为 Agent 能访问的后端地址；鉴权复用 `MCP_ACCESS_TOKEN`（未设时回退到 Agent 密码）。后端 `/mcp/` 的 `tools/list` 应包括：

- `workspace.generate_image`：文生图，可带最多四张当前会话参考图。
- `workspace.generate_video`：一张当前会话首帧转视频，默认无音轨。
- `workspace.generation_status`：查询同一任务，不重新提交。
- `workspace.delete_file`：在 `workspace_text` 工具组发现；用户明确要求后删除单个工作区文件。先用 `workspace.list_files` 取得路径与版本，再传入本轮 `text_session_token`、`path`、`expected_version` 和 UUID `request_id`。仅接受新签发且允许删除文件的令牌，旧令牌保持原权限；停止、结束、过期或换轮后不可继续删除。目录、通配符及工作区外路径不支持。版本冲突需重读核对，响应丢失时重放原请求，只有 `deleted: true` 回执表示成功。复用 UI 的文件删除服务、幂等记录与 `file_deleted` 通知，不修改已复制到画布的素材。

每次生成传系统上下文的 `media_session_token` 为 `session_token`，不要写入文件或用户聊天。有效期 24 小时，授权绑定用户与会话；提交还校验当前执行轮次。参数里不允许指定模型，后端读取会话所选模型，未选用后台同类默认模型。停用或删除所选模型会失败，不能静默换模型。

重复 `request_id` 返回同一任务，参数变化会拒绝。成功返回工作区根目录的相对媒体路径；图片/视频执行器须先返回本地 storage 地址，工具再通过工作区安全写入逻辑复制，文件不得超过现有 64 MB 限制。参考图仅允许当前工作区的 PNG/JPEG/WebP/GIF，单图最多 20 MB。不提供任意 URL 下载或跨会话文件读取。

## 限制与排障

- Celery 远程控制通道使用 `ai_story`，避免同 Redis 中其他应用的默认广播关闭本项目 worker。`Got shutdown from remote` 表示收到远程关闭命令，不是普通任务异常；修改通道后需重启全部 worker，运维控制命令须使用 `celery -A config ...` 加载项目配置。
- 生成失败的 `error` 返回稳定错误码和安全的处理建议，区分 `MODEL_CONNECTION_FAILED`、`MODEL_TIMEOUT`、`MODEL_AUTH_FAILED`、`MODEL_RATE_LIMITED`、`MODEL_REQUEST_REJECTED`、`MODEL_SERVICE_UNAVAILABLE`；无法识别的异常为 `GENERATION_FAILED`。不透传供应商原始异常，以免泄露密钥或私有地址。Agent 应按返回原因向用户说明并附 job_id，不能猜测具体不支持的参数；查询接口连接失败也不能据此认定生成失败。
- `queued` 长时间不变：检查 worker 注册任务及 Redis。`running` 超过 21 分钟：查询会标记失败并提示检查，避免假成功。不要自动以新 ID 重试付费生成。
- 停止会话会阻止新任务和取消尚未执行的任务；已经提交给供应商的生成不能保证远程取消，可能继续产生费用和工件。
- 现有生成执行器先将媒体保存至共享 storage，工作区再复制为私有工件；本次没有改变原共享存储的部署访问策略。敏感素材需要在部署端限制原 storage 的公开访问。
- 默认视频工具只生成镜头，不承诺音轨、字幕、拼接或整集成片。
- 单元测试用模拟供应商验证链路，不调用付费生成。上线需按实际模型能力验证参考图支持、分辨率和时长。

## 视频模型能力预告

每轮漫剧上下文附带 `video_model_capabilities`，与实际选用的模型 ID 一起提供 `resolutions`、`default_resolution`、`duration_min`、`duration_max` 和分辨率专属时长上限。Agent 在提交前检查这些字段；工具 JSON schema 的枚举是平台支持范围的并集，不代表每个模型全部支持。 已登记原生音轨支持的模型默认开启音频，`generate_audio` 表示本次生成的默认设置。

秘塔 H3：`480p / 768P / 1080p / 2K`，默认 `768P`，4–30 秒；`2K` 最长 15 秒。HappyWAN：`480p / 720p / 1080p`，默认 `720p`，2–45 秒。Seedance 2.0 Mini/Fast：`480p / 720p`，4–15 秒；2.0：另支持 `1080p / 4k`，4–15 秒；2.5：`480p / 720p / 1080p`，4–30 秒。Seedance 默认 `720p`，按供应商默认行为生成音轨（接口未声明静音开关）；图生视频 2.0 系列最多 9 张参考图、2.5 最多 30 张。优云按对应执行器的能力返回。未登记的模型标记 `limits_known=false`，不能把它当成无限制。

提交端在创建任务、进入 Celery 队列前检查已知模型的规格；无效参数返回明确错误，不调用供应商。客户端与 Agent 共用秘塔参数定义，避免文档和执行限制漂移。前端创作设置同步使用当前模型的分辨率选项；之前保存但当前不支持的选项标为需要重选，不静默降级。


## 工作区文件工具（2027-01-02）

`workspace_text` 组的发现结果按 10 项分页，使用 `next_offset` 继续。
新增 `rename_file`、`move_file`、`create_directory`、`operation_receipt`、`search_files`、
`read_text_page`、`list_trash`、`restore_file`、`inspect_media`、`extract_video_frame`。

- 整理操作使用当前轮 `text_session_token`，旧令牌不会自动获得新写入权限。改名、移动均只支持单个普通文件，目录须已存在；创建目录单独使用已有服务。
- 文件移动、恢复拒绝覆盖目标，按版本和 UUID request_id 幂等提交。未知结果先查 `operation_receipt`；`pending` 仅表示已有日志，不代表成功，重试保持原参数。
- 搜索按路径包含文字匹配（不是内容全文索引），每页 50 项，最多扫描 10000 项，可缩小 directory 范围。分段读取使用 UTF-8 字节 offset，limit 为 4–65536；续读严格使用 next_offset 及同一 expected_version。
- 新删除保留在工作区私有隐藏回收站，可跨本项目会话恢复。恢复仍校验用户和项目归属，不覆盖同名目标。旧永久删除记录不会伪装成可恢复。回收站目前无自动清理，不会释放所占磁盘空间。
- 视频检查直接读取当前授权工作区的本地文件，不需要画布授权，不下载远端 URL，不产生付费任务。媒体上限 500 MB；抽帧范围 0–600 秒，PNG 最长边 960。复用剪辑媒体的 ffprobe/ffmpeg 检查实现。
- 服务器需提供 `MEDIA_FFPROBE_EXECUTABLE` / `MEDIA_FFMPEG_EXECUTABLE` 或 PATH 中的 ffprobe/ffmpeg。缺少工具时明确返回未核验/不可抽帧，不编造时长与尺寸。

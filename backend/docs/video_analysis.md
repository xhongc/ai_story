# 参考视频转分镜

## 产品入口整合（当前）

- ai_story 项目详情不再在画布上方挂载视频工具。使用原文案节点的“创建分镜”操作，选择“从当前文案生成”或“从参考视频还原”。参考视频流程按“镜头与分镜 → 角色与资产 → 批量生成 → 任务与剪辑”组织，返回后在原画布编辑正式分镜。退出流程不卸载草稿，切换分集或路由前检查未保存内容。候选冲突用字段对比替代裸 JSON。
- linknow 在既有“分镜与关联素材”的创建来源中提供参考视频；候选与正式分镜复用 StoryboardFields 编辑字段。生成任务与结果进入既有“媒体任务”，可从任务返回对应来源。没有增加 Sidebar 项或独立复刻工作台。
- 角色可选择项目已绑定且当前用户可访问的本地图片资产。未选择时仍按描述生成统一参考图。提交时冻结资产内容版本，运行时再次核对；资产变化不静默混用旧参考图。修改角色的 asset_id 仍采用完整角色候选、基础版本与幂等请求。
- 完成的复刻任务可“送入剪辑时间线”，目标必须属于当前项目和用户。逐镜使用已经按计划时长调整的静音片段，经工作区文件提交服务发布为普通 workspace_file 素材，再通过 save_composition 追加到时间线末尾，沿用现有剪辑器预览、编辑、版本和导出。原有轨道、素材和片段不被覆盖。
- 剪辑导入需 request_id、canvas_id、base_revision；记录 VideoIntegrationReceipt，重试原请求返回原回执。剪辑版本过期、同任务重复追加、跨项目引用均拒绝。事务失败后遗留的工作区文件按内容哈希核对恢复，不覆盖被用户改过的素材。单镜头仍受工作区 64 MB 文件限制。

新增接口：`GET character-assets/`、`GET editors/`、`POST {job_id}/runs/{run_id}/timeline/`。角色状态每项增加可选 asset_id。新增迁移 video_analysis.0003（剪辑导入回执），启用前执行 migrate 并重新构建两套前端。

本地完成代码、权限/冲突/幂等/回滚测试与构建。尚未进行真实浏览器操作、真实模型生成或部署验收。历史静音成片预览/下载保留兼容；后续精修与交付优先使用既有剪辑入口。

## 本次交付

项目详情页提供“从参考视频创建分镜”：上传 MP4/MOV/MKV/WebM，自动检测切镜，多帧视觉解读，查看静音源片段，编辑并追加导入正式分镜。支持最多 180 秒、500 MB、120 个镜头。

支持完整镜头边界候选的版本化提交。界面上的拆分、合并和边界调整都只修改本地候选；保存后改变的镜头清空旧解读，必须显式点击“解读待处理镜头 / 重试任务”才调用模型。未改镜头保留解读与用户草稿。已导入镜头的来源边界不可改。

检测前由 FFmpeg 创建 25 FPS、低分辨率代理文件，在固定媒体时间轴上运行检测，避免使用源视频平均 FPS 换算 VFR 帧号。检测边界存在约一个代理帧的采样精度限制，最终仍需核对源片段。

可选启用 Whisper.cpp 全片台词转录，使用 JSON 毫秒时间戳；跨镜台词保留同一个片段引用，默认只在起点所在镜头填写一次旁白。无音轨、未配置和转录失败分别反馈，不编造台词。

已继续实现自动跨镜头角色候选归一、统一角色参考图生成、角色外观替换描述，以及逐镜生成后合成为静音整片。暂未实现已有角色资产库图片绑定、音轨生成或 TransNet V2 检测器；没有新增 MCP 授权能力。不能保证生成模型精确还原源动作、镜头轨迹、角色外观或时长。

## 自动角色归一与一键复刻

新增迁移 `video_analysis.0002_auto_20261225_1143`，增加角色候选状态和持久化创作任务。部署需要重新运行 `manage.py migrate`，重启 API 和 `video-analysis-worker`，并构建前端。沿用原专用队列，不增加 Redis 队列或新依赖。

新上传任务默认由前端传入 `normalize_characters=true`：逐镜分析结束后自动提交角色归一命令。既有任务可点击“自动识别并归一角色”。API 创建任务未传该参数时仍保留旧行为。归一按 12 镜头一批读取关键帧，并携带之前候选的视觉示例及稳定 ID；不凭名称自动合并，也不识别人物真实身份。最多 24 个角色候选。

归一结果为未确认候选，用户可修改统一外观、补充角色、修改镜头关联、合并候选，或填写优先使用的替换外观描述。角色状态采用完整文档保存，与分镜候选共享分析 revision；`request_id` 幂等、基础版本冲突及本地 sessionStorage 恢复保护均保留。归一前的角色状态保存在创作任务内部快照中，普通任务进度接口不返回该历史或供应商临时地址。修改镜头边界后需重新确认角色。

一键复刻使用以下配置：

- 图片模型：`provider_type=text2image`，模型能力标签包含“图片生成”和“参考图生成”，执行器必须实际支持多图参考。系统先按确认的统一描述生成每个角色的标准参考图，再向该角色出现的镜头传入同一张参考图。用户需自行验证所选模型的多角色能力。
- 视频模型：当前仅支持 `core.ai_client.volcengine_image2video_client.VolcengineImage2VideoClient`。在 `extra_config.supported_durations` 配置实际可用的秒数，例如 `[5, 10]`，界面只允许选择其中一种。不要填写供应商实际不支持的时长。
- 复刻前需保存全部候选镜头，确认角色状态（无角色视频也要勾选 reviewed），全部镜头完成解读并选中，并明确勾选模型生成确认。任务将追加导入尚未导入的分镜，不重跑文案或分镜 LLM，不覆盖其他已有分镜。
- 复刻读取已导入的正式分镜最新状态，冻结角色、镜头、模型配置与风格快照。正式分镜计划总时长不超过 600 秒。已有分镜文本不会因任务生成而修改；角色替换与整体风格作为本次生成约束保存于快照和调用审计。

任务顺序为：统一角色参考图 → 各镜头图片 → 各镜头无声视频 → FFmpeg 按计划时长调整播放速度、归一尺寸、拼接 → 核验整片时长和音轨。每次视频请求明确设置 `generate_audio=false`；如果供应商仍返回音轨则停止，不将其当作成功的静音产物。原视频音轨不进入复刻成片，不生成配乐、语音或音效。

角色参考图、各镜头产物及成片均保存在本分析任务的私有目录，通过带项目权限的接口预览或下载。镜头生成结果经 `content.remake_results` 领域服务复用项目锁及 `record_generated_media`，关联到现有 GeneratedImage/GeneratedVideo；不会创建第二套正式业务分镜。私有 URL 需要认证，提供的复刻面板使用认证 Blob 请求显示；其他直接使用 `<img src>` 的旧展示入口可能需载入会话认证后才能读取，复刻面板可直接预览全部产物。

任务停止不会声称已撤销发往供应商的请求：允许当前调用返回并保存结果，再阻止后续生成。已知返回结果、已完成产物和正式记录可在继续任务时复用；网络结果不确定时进入 `needs_review`，不自动重新扣费生成。任务内部保留调用结果地址，公开进度隐藏这些地址；模型调用上下文包含 `remake_run_id` 和 `generation_key` 便于核对。此版不自动从供应商重新关联未知结果，需要在调用记录核对；无法确认时应保留任务，不直接重复提交。

任务超过 30 分钟无进度时可显式核对恢复：旧 worker 的 run_token 失效，不能覆盖新任务。无未确认请求的 cancelled/failed 任务可显式继续。角色状态修改、重复创作任务按项目范围互斥；复刻启动前拒绝项目已有执行中的工作流和阶段任务。每次后续生成前复查账号、项目暂停状态及冻结分镜，遇到跨页面编辑即停止，不覆盖用户内容。模型配置变化也会停止继续任务。

新增 API：

| 方法/路径 | 用途 |
| --- | --- |
| GET `remake-providers/` | 当前项目可选择的图片/无声视频模型及可用时长 |
| PUT `{job_id}/characters/` | schema_version、request_id、base_revision、完整 document（characters、reviewed） |
| GET / POST `{job_id}/runs/` | 创作任务进度；显式提交 kind=characters 或 remake |
| POST `{job_id}/runs/{run_id}/control/` | action=cancel、resume 或 recover |
| GET `{job_id}/runs/{run_id}/media/{filename}/` | 当前用户有权读取且已保存的私有产物；download=1 下载 |

`characters` 每行字段固定为：UUID `id`、`name`、`description`、`replacement_description`、有效镜头 ID 列表 `shot_ids`、布尔 `confirmed`、文本列表 `uncertainties`。`reviewed=true` 表示用户已核对全部候选；归一任务不会自动确认身份。

提交归一任务需要 UUID request_id、base_revision。提交复刻任务还需要 storyboard_revision、confirm_generation=true、image_provider_id、video_provider_id、clip_duration_seconds，以及可选 style。成功提交返回排队回执，不代表媒体已生成；只有任务 completed 且 progress.film 有已核验事实才表示静音成片已渲染。

## 启用

1. `cd ai_story && uv sync --frozen`，本地安装 FFmpeg/FFprobe。Docker 运行镜像已增加 FFmpeg，Python 依赖增加 PySceneDetect 和 OpenCV headless。
2. `cd backend && uv run python manage.py migrate`。新增 app `video_analysis` 及其 `0001_initial` 迁移，需与当前工作区已有迁移一同部署。
3. 选择能力标签包含“图片理解”和“多图理解”的 LLM；模型名称会自动推断，也可在模型管理中手动修改。模型接口必须支持 OpenAI Chat Completions 的多图内联 JPEG `image_url`；仅有视频 URL 输入或纯文本能力不够。旧的 `extra_config.supports_vision=true` 配置仍兼容，手动标签优先。
4. 启动专用 worker：`uv run celery -A config worker -Q video_analysis -P prefork -c 1 -n video-analysis@%h -l info`。常规 worker 不消费这个队列。两个 Compose 文件已增加 `video-analysis-worker` 服务。
5. 可选设置 `MEDIA_WHISPER_EXECUTABLE` 为 Whisper.cpp 的 `whisper-cli` 路径，`MEDIA_WHISPER_MODEL` 为本地模型文件。需支持 `-oj` JSON 输出。Docker 使用时需要向分析 worker 传入相同配置，并挂载二进制和模型；运行镜像不自带 Whisper 模型。
6. 重新构建前端。Nginx API 上传限制调整为 501 MB，后端仍严格限制视频为 500 MB；其他外层网关需允许对应上传大小。

源文件和派生预览默认保存在 `backend/data/private_video_analysis`。API 与分析 worker 必须共享该目录；Compose 已共享 `backend/data`。可通过 `VIDEO_ANALYSIS_ROOT` 调整，但不得放到公开的 MEDIA/STORAGE 静态目录。所有关键帧、预览接口都要求项目所有者认证，浏览器使用认证请求转 Blob URL，不将访问凭据放进媒体 URL。项目删除提交后清理私有目录。

分析任务有 24 分钟软限制、25 分钟硬限制及 30 分钟滚动租约。worker 丢失时，租约到期后可用当前分析版本显式重试；完成镜头作为本任务内缓存保留。没有跨任务/跨用户结果缓存。模型配置变化时不混用旧分析，新建分析任务即可。

## 契约与业务边界

接口前缀：`/api/v1/projects/projects/{project_id}/video-analyses/`。

| 方法/路径 | 用途 |
| --- | --- |
| GET / POST 根路径 | 最近 30 个任务；multipart 创建任务，字段 `file`、`provider_id`、UUID `request_id`、可选字符串 `transcribe=true` |
| GET `providers/` | 读取明确启用视觉能力的活跃 LLM，无凭据 |
| GET `{job_id}/` | 系统事实、完整候选、分析 revision、当前 storyboard_revision、契约说明 |
| PUT `{job_id}/candidate/` | `schema_version:1`、UUID `request_id`、`base_revision`、完整 `document.shots` |
| PUT `{job_id}/segmentation/` | 同上，完整镜头列表仅含 `id`、`start_seconds`、`end_seconds` |
| POST `{job_id}/retry/` | `base_revision`，可选失败的 `shot_id`；不传则处理所有未完成镜头 |
| POST `{job_id}/import/` | `schema_version:1`、UUID `request_id`、`analysis_revision`、分镜 `base_revision`、完整候选 `document` |
| GET `{job_id}/frames/{shot_id}/{index}/` | 认证关键帧 |
| GET `{job_id}/preview/{shot_id}/` | 按需生成并缓存静音、低分辨率源视频片段 |

候选 `shots` 每行必须完整包含：`id`、布尔 `selected`、`scene_description`、`narration_text`、`image_prompt`、`duration_seconds`。源视频时间段、模型解读、抽帧证据和任务状态是系统事实，不允许通过候选回写。`duration_seconds` 是用户计划生成时长，来源时长另行保存。镜头边界使用秒，区间为 `[start_seconds,end_seconds)`，完整覆盖源视频且不能重叠、留空；每段至少 0.1 秒。关键帧时间是请求采样时刻，非可变帧率素材的帧精确 PTS。

导入仅追加选中镜头，调用 `projects.storyboard_state.commit_storyboards`，不修改 `ProjectStage` 快照，不绕过领域服务。正式分镜与来源关联、状态历史、导入回执在一个事务中保存。已有分镜完整保留；重复请求返回原回执，新请求重复导入同一镜头被拒绝。分镜来源关联保存源文件 SHA-256、镜头时间区间、关键帧、视觉解读、转录片段、模型和分析版本。

保存候选、保存边界和导入均检查基础版本及幂等键。冲突时重新读取并人工核对，不自动覆盖。前端保留 sessionStorage 恢复草稿；请求结果不确定时锁定本次请求并重试原 payload。边界修改与候选文本编辑分开保存。导入成功不自动刷新画布，防止丢弃画布本地草稿；界面提示用户保存本地编辑后再刷新。

没有新增 Agent 能力或扩大旧 state_token 的授权。现有 Agent 仍可在原分镜授权内编辑已经导入的正式分镜。后续开放分析任务工具必须增加独立、显式的执行授权，并复用本模块服务。

## 验证状态

本地使用 Django 隔离测试数据库、临时私有目录运行测试；真实 FFmpeg/FFprobe + PySceneDetect 使用人工创建的无声纯色视频，未请求任何外部视频、音乐或模型生成内容。测试覆盖权限隔离、候选及边界契约、UI/服务交叉编辑冲突、幂等、重复导入保护、原子回滚、旧 worker 隔离、局部重试、台词跨镜引用、模型配置变更、私有文件读取及项目删除清理。

视觉模型和 Whisper 的调用契约由模拟响应验证；尚未进行真实多模态模型、真实 Whisper 模型、浏览器交互、MySQL 多连接锁或线上部署验收。

角色归一及整片复刻新增测试使用模拟的图片/视频模型响应配合真实 FFmpeg：验证统一参考图复用、完整静音成片、计划时长适配、GeneratedImage/GeneratedVideo 关联、角色状态校验和冲突、账号撤销、旧 worker 隔离、停止及恢复、已返回结果复用、未确认模型请求保护。真实角色一致性和生成质量尚未验收。

测试命令：`uv run python manage.py test apps.video_analysis.tests apps.workflows.tests.test_views --settings=config.settings.test -v 1`。真实解码测试要求 PATH 中有 FFmpeg/FFprobe，否则该项会跳过。

前端执行 `npm run lint` 和 `npm run build`。手工验收时重点检查：失败镜头恢复、切换项目后的草稿恢复、两个页面交叉修改后的版本冲突、网络断开后的原请求重试，以及导入成功后画布本地内容不被自动刷新。

## 回退

部署前备份数据库。功能不改变既有生成入口；可先隐藏 `ProjectDetail` 中的 `VideoAnalysisPanel` 入口并停用专用 worker。保留已导入的正式分镜与来源记录，无需撤销迁移或删除用户媒体。确认没有 queued/running 分析任务后再安排文件保留策略。

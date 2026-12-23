# 功能与能力清单

本表是实施前基线。第一批节点契约/共享执行/幂等已落地，当前增加 `workflow.read_node_capabilities` 只读工具，见[实施记录](../../backend/docs/node_execution_rollout.md)。下表不作为最新已完成状态清单。

本表按用户目的归类，底层控件/函数见生成索引。`共享状态` 表示已找到 UI/Agent 复用基础，不表示所有操作和反馈完全对等；`UI/API` 表示现有产品能力，当前 19 个 MCP 工具中未发现完整对应；`浏览器` 表示关键处理依赖页面；`潜在/旧路径` 表示实现存在但未确认当前入口接通。每行关联的 C 编号见 [调用链](call-chains.md)。

## 项目、画布及通用编辑

| 编号 | 功能范围 | 当前入口与处理位置 | 权威数据/副作用 | Agent 对等现状 | 调用链 |
|---|---|---|---|---|---|
| P01 | 项目列表、新建、选择、改名、删除 | `Header/StudioMenu`、`useProjects` | `Project`；本地记住选择 | UI/API；无项目管理 MCP | C01 |
| P02 | 工作流画布列表、新建、切换、改名、删除 | `Header`、`LeftPanel`、`FlowCanvas` | `WorkflowCanvas`、版本与删除级联 | 已有图状态不包含创建画布和项目管理全能力 | C01/C02 |
| G01 | 新建、复制、删除、清空节点；复制粘贴 | `FlowCanvas` 搜索/右键/快捷键 | 节点/边，整图保存 | 图状态可表达，UI 编辑器约束仍需统一 | C02 |
| G02 | 拖动、尺寸、布局、对齐、分布、分组/解组、素材组 | `FlowCanvas`、`MultiSelectToolbar`、`graphEditing` | 位置/尺寸、节点配置/分组关系 | 图状态部分表达；浏览器布局算法和分组语义未单独形成契约 | C02 |
| G03 | 连接、断开、上游引用、派生连接节点 | `FlowCanvas`、`graphRuntime`、`upstreamUtils` | `WorkflowEdge`、输入映射 | 图读写已有；上游解释/输入构造仍分布在 UI 和执行器 | C02/C03 |
| G04 | 平移、缩放、导航、选择、搜索、聚焦、面板开合 | `CanvasNavigator`、`CanvasOverlayControls` | 部分 viewport 持久化，其余交互态 | 不需逐按钮工具；需上下文协议 | C02/C08 |
| G05 | 自动保存、本地恢复、备份导出、版本冲突 | `persistGraphNow`、`canvasStorage`、状态叠层 | 图版本、localStorage 草稿 | 事务/版本基础已有；无统一共享草稿 | C02/C08 |
| G06 | 撤销/重做 | `FlowCanvas` 历史快照；导演台独立历史 | 本地历史与服务端变更历史并存 | 不等于全域服务端撤销 | C02/C09 |
| G07 | 拖入素材、上传/粘贴文件、建立引用节点 | `FlowCanvas`、`assetReuse`、`uploadService` | 文件与图配置 | UI/API；需稳定资产身份与导入命令 | C02/C11 |
| G08 | 执行选中节点/子图 | `executeSelectedNodes` | `WorkflowRun`、多个 NodeRun、费用 | 已有 API；MCP 没有对应执行命令 | C03 |
| G09 | 单节点历史、运行事件、结果应用 | `NodeRunHistory`、`LeftPanel`、stream service | NodeRun/Event、领域结果 | UI/API；无相应 MCP 命令 | C03/C04 |

## 节点：编辑与执行分别核对

| 编号 | 功能范围 | 当前入口与处理位置 | 权威数据/副作用 | Agent 对等现状 | 调用链 |
|---|---|---|---|---|---|
| N01 | 文本正文、修改指令、模型、倍率、上游媒体/文本 | `TextNode` | 节点配置；运行输出另存 | 图可编辑配置；缺节点契约发现和执行命令 | C03 |
| N02 | 文本生成/改写、继续派生节点 | `TextNode.handleGenerate`、runtime callbacks | NodeRun、模型调用、派生图 | UI/API；不可把文本变化当成执行成功 | C03 |
| N03 | 图片上传、提示词、模型、画幅、清晰度、素材提及 | `ImageNode` | 节点配置、上传文件 | 图编辑部分可达；素材/模型约束需服务端统一 | C03/C11 |
| N04 | 单图/参考图生成、多张批量生成 | `ImageNode`、`generateImageBatch` | 新子节点、多个 NodeRun、费用 | 工作室生成工具不能替代画布节点任务；浏览器批量编排 | C03/C05 |
| N05 | 九宫格等网格生成、拆图派生节点 | `handleGridSplitGenerate`、`splitImageToImageNodes` | 执行、裁切/上传、图写入 | 多步 UI 编排，无完整受控 Agent 路径 | C05 |
| N06 | 图片图层、文字、画笔/形状、变换、导入、保存/下载 | `ImageLayerEditor`、`imageLayers` | layerDocument、栅格文件和节点引用 | 浏览器渲染；缺图层契约及无页面执行路径 | C06 |
| N07 | 图片预览、下载、继续生图、生成视频、发布资产 | `ImageNode`、`PublishAssetButton` | 本地下载、派生图、资产记录 | 预览是 UI；派生/发布需共享能力 | C02/C11 |
| N08 | 视频上传、提示词、模型、时长、画幅、清晰度、首帧输入 | `VideoNode`、`resolveVideoUpstream` | 配置、文件、上游选择 | UI/API；参数和输入顺序有前端规则 | C03 |
| N09 | 视频生成、预览、播放/定位、下载、发布 | `VideoNode.handleGenerate` | NodeRun、费用、素材 | 生成执行命令尚未对等；播放位置需上下文 | C03/C11 |
| N10 | 动态结构选择、文字、模型、输出查看、执行 | `DynamicSchemaNode`、结构列表 API | `WorkflowNodeSchema`、配置、结构化输出 | 图工具无结构定义发现/执行工具 | C03/C07 |
| N11 | 根据结构结果展开/重新生成子图 | `materializeNodeSchemaGraph` | 删除/创建后代节点/边、图版本 | 主要在浏览器，需候选差异和人工编辑保护 | C07 |
| N12 | 结构定义的后端管理、模板与输入/输出映射 | NodeSchema API/管理入口 | `WorkflowNodeSchema.schema_config` | 后端有能力，当前 MCP 无契约发现/版本管理 | C07/C14 |
| N13 | 音频上传、提示词、模型/时长控件、执行、播放 | `AudioNode`，默认新增菜单注释 | 文件、配置、NodeRun；后端仅已有音频直通 | 无真实 TTS/音乐生成，控件不可当作模型能力 | C03/C14 |
| N14 | 普通自定义占位节点 | `CustomNode` | label/description、连接 | 不应当成动态结构执行器；无专用执行分支 | C02 |
| N15 | 导演台节点、打开场景编辑器 | `DirectorNode` | `config_data.directorScene` | 共享状态已有；拍摄单独缺口 | C09 |

## 漫剧工作室

| 编号 | 功能范围 | 当前入口与处理位置 | 权威数据/副作用 | Agent 对等现状 | 调用链 |
|---|---|---|---|---|---|
| W01 | 会话列表、新建、选择、历史恢复 | `ComicStudio`、`useComicSessions` | `WorkspaceSession.payload` | 产品编排；没有通用会话管理 MCP | C10 |
| W02 | LLM/图片/视频模型与创作设置 | `ModelPicker`、`CreationSettings` | 会话配置、本轮冻结请求 | 已有冻结基础；执行中变更语义需统一 | C10/C12 |
| W03 | 上传、本地文件引用、资产库/画布节点引用 | `ReferencePicker`、`workspaceUtils` | 文件或来源 JSON 快照 | 快照不是实时对象；明确版本和来源是下一步 | C10/C11 |
| W04 | 发送、后台执行、断线重连、事件回放 | `useComicSessions.send` | Celery agent 队列、会话 run、Redis Stream | 已有后台链；不能照搬为所有入口已可恢复 | C10 |
| W05 | 提问表单、回答后继续 | `AgentForm`、`replyForm` | runtime form、pending_forms | 已有表单；不等于绑定变更/预算的业务审批 | C10 |
| W06 | 停止执行 | `useComicSessions.stop`、abort API | revoke、remote abort、run stopped | 基础已有；运行中的供应商任务能否取消另行处理 | C10/C12 |
| W07 | 文件树、缩略图、搜索、目录、标签、预览/下载 | `WorkspacePanel` | 用户/项目共享目录 | 页面轮询；Agent 文件访问经 runtime，未统一为状态工具 | C13 |
| W08 | 文件文本编辑、保存、重命名、删除、覆盖上传 | `WorkspacePanel`、workspace API | 文件锁、expected_version、原子替换 | HTTP 路径有保护；runtime 直接写文件不自动遵守该协议 | C13 |
| W09 | 私有图片/视频/音频读取 | workspace authenticated blob | 受鉴权文件流、临时 blob URL | 真实媒体读取能力取决于运行时/模型，不从路径推断 | C13/C15 |
| W10 | 异步生成图/视频、查询、保存工件 | `workspace.generate_*`、generation service | WorkspaceGeneration、收费、文件 | 共享执行器已有；次数上限不是金额预算 | C12 |
| W11 | 剧本/角色/场景/镜头阶段成果及确认关系 | 目前主要由会话与文件表达 | 文件/会话、部分项目分镜 | 缺统一成果身份、候选/确认版本和任务完成条件 | C10/C12/C13 |
| W12 | 工作室产物进入剪辑 | composition source adapters | 版本化素材描述、私有播放 | 已接工作室视频/音频；不能称所有产物自动入画布 | C15 |

## 导演台、剪辑、素材与公共功能

| 编号 | 功能范围 | 当前入口与处理位置 | 权威数据/副作用 | Agent 对等现状 | 调用链 |
|---|---|---|---|---|---|
| D01 | 角色/物体/机位、变换、姿态、场景参数 | `DirectorEditor`、catalog/scene/rig | 场景 JSON；画布共享 revision | MCP read/validate/commit；UI 经整图保存，需校验对齐 | C09 |
| D02 | 场景历史、撤销 | director history API、runtime callback | WorkflowStateChange、条件提交 | UI 已有；Agent 无历史/撤销专用能力 | C09 |
| D03 | 拍摄参考图、上传、派生图片节点 | DirectorEditor → captureDirector | 浏览器 WebGL、文件、图 | 缺可脱离页面的正式渲染能力及稳定来源关联 | C09 |
| E01 | 进入剪辑台、旧装配草稿迁移 | CanvasNavigator → VideoEditor | WorkflowComposition、本地旧草稿 | 独立状态协议已有；旧 AssemblyPanel 非当前主入口 | C15 |
| E02 | 素材导入、搜索、私有播放、缺失重关联 | AssetLibrary、usePrivatePlayback | 时间线 assets、上传/私有文件 | 查询目录已有；文件导入/重关联完整能力待统一 | C11/C15 |
| E03 | 轨道/片段增删、拖动、裁剪、分割、音量、静音、字幕/SRT、转场等 | VideoEditor、TimelineClip、timeline/editorInteractions | composition document | 状态可表达支持字段；没有业务事件驱动实时重载 | C15 |
| E04 | 自动保存、离线、恢复、导入、云端重载、备份 | useCompositionSync、CompositionSync | 独立 revision、request_id、本地备份 | 成熟基础应复用；草稿未共享给 Agent | C15 |
| E05 | 预览、导出参数、MP4/WebM、取消、下载 | Compositor、exportComposition | 浏览器编码与本地文件 | 无服务器 render job/MCP；格式依赖浏览器支持 | C16 |
| E06 | 交付清单、素材版本与完整性提示 | manifest API | sanitized manifest | HTTP 已有，无 MCP；不是成片生成回执 | C15/C16 |
| S01 | 已有项目分镜读取、文本/时长/顺序修改 | storyboard state API/MCP | Storyboard、哈希 revision、历史 | 共享；禁止增删 ID，UI 面板未发现主入口导入链 | C04 |
| S02 | 分镜变更影响预览 | impact HTTP；MCP validate 附带 impact | 只读分析、关联 clip IDs | 已有局部能力；不是全项目依赖图 | C04/C15 |
| A01 | 全部/项目资产列表、筛选、预览、拖入节点 | LeftPanel、assetService | GlobalVariable/项目绑定 | UI/API；图工具可引用配置但非资产管理对等 | C11 |
| A02 | 发布图片/视频为资产、改名、删除 | PublishAssetButton、LeftPanel | 资产文件、GlobalVariable、项目绑定 | UI/API；缺作用域一致的 Agent 命令 | C11 |
| A03 | 提示词片段列表、快存、CRUD、插入 | PromptSnippetManager、PromptSnippetTextarea | PromptSnippet | UI/API；当前 MCP 无片段工具 | C14 |
| A04 | 模型列表、CRUD、开关、供应商发现/导入、连接测试 | ModelManager、VendorModelImport | ModelProvider、连接配置、可能收费测试 | 共享服务已有；凭据不应随 Agent 读取开放 | C14 |
| A05 | 模型调用历史、筛选、详情、统计 | ModelCallHistory | ModelUsageLog、audit context | 页面轮询；不是统一业务审计或预算结算 | C14 |
| A06 | 注册、登录、登出、刷新；个人资料/密码后端能力 | LoginPage、AuthContext、auth services、landing/account | 用户/JWT；设置页保存回调未接通 | 账号控制平面，不能默认开放全部 Agent 操作 | C17 |
| A07 | 主题、面板宽度、聊天浮窗、快捷键、本地偏好 | App、布局/存储 helpers | localStorage/交互态 | 无需逐按钮 MCP；只同步任务相关上下文 | C02/C08 |
| A08 | 广告/通知、教程/帮助、管理入口 | AdvertisementBar、UserSettingsModal | content advertisement；外部/管理导航 | 展示/管理边界，非创作能力 | C17 |
| B01 | 旧项目流程、阶段更新、运镜、脚本、模板调试、导出等 API | projects/scripts/prompts 后端 | 多个领域模型与任务 | 无 Linknow 入口证据的保留为共享后端边界；不得遗漏旁路写入 | C18 |
| B02 | 通用 image.generate / artifact.save | MCP registry | 同步生成/日期目录 JSON 文件 | 与工作室逐轮私有授权不同，需统一治理 | C19 |
| B03 | aiService/cacheService、视频分析/关键帧 helper、旧 AssemblyPanel/NativeStatePanel | 源码存在 | 部分客户端封装/旧本地 UI | 静态入口未接通；不可当成已提供的用户能力 | C20 |

## 当前 MCP 的实际工具范围

19 个工具名见 [生成清单](evidence/mcp-tools.json)：

- 画布图：`workflow.read_canvas_graph`、`validate_canvas_graph`、`commit_canvas_graph`。
- 项目分镜：`workflow.read_storyboards`、`validate_storyboards`、`commit_storyboards`。
- 导演台：`workflow.list_director_scenes`、`read_director_scene`、`validate_director_scene`、`commit_director_scene`。
- 时间线：`workflow.read_composition`、`list_composition_assets`、`validate_composition`、`commit_composition`。
- 工作室媒体：`workspace.generate_image`、`workspace.generate_video`、`workspace.generation_status`。
- 通用旧工具：`image.generate`、`artifact.save`。

后面按现有状态协议扩展覆盖，执行能力另设命令。资产、项目、模型等新增能力须明确授权，不因为“能力对等”自动给所有 Agent 开放管理权限。

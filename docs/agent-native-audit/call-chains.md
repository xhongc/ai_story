# 端到端调用链

本文件保留实施前调用链。节点 execute/execute_selection 已迁到共享执行服务，并新增契约读取、请求收据和派发记录，见[当前实施记录](../../backend/docs/node_execution_rollout.md)。其余未改造链路仍以本文件为盘点依据，精确方法/行号查最新 JSON 索引。

路径均相对工作区根目录。前端根为 `linknow/tapnow-studio/src/`，后端根为 `ai_story/backend/`。这里的调用链来自源码追踪；真实请求、供应商分支和浏览器输出仍须运行验收。函数行号见生成 JSON，避免手写行号在后续改造中失效。

## C01 项目与工作流生命周期

`App/useProjects → Header/StudioMenu → workflowService.listProjects/createProject/updateProject/deleteProject → /api/v1/projects/projects/ → ProjectViewSet + serializers → Project`。

画布侧为 `Header/LeftPanel → FlowCanvas.createAndOpenCanvas/loadCanvasById/renameWorkflow → workflowService → /api/v1/workflows/canvases/ → WorkflowCanvasViewSet → WorkflowCanvas/WorkflowNode/WorkflowEdge`。

项目选择存在用户级 localStorage 记录；画布缓存按登录 token 和 canvas ID 区分。删除当前项目之前 `prepareProjectDeletion` 发出可阻止的离开事件并保存；这属于前端协作保护，后端授权/级联行为仍单独生效。画布删除有基础版本检查。

差距：当前 MCP 图工具选定已有授权画布，不能因此覆盖项目/画布创建、切换、归档、删除。大规模重构前必须保留这些生命周期能力及删除影响反馈。

源码：`hooks/useProjects.js`、`services/projectLeaveGuard.js`、`services/workflowService.js`；后端 `apps/projects/{views,serializers,models}.py`、`apps/workflows/{views,serializers,models}.py`。

## C02 图编辑、保存、恢复、历史

`FlowCanvas 节点/连线/右键/快捷键/拖放 → nodesRef/edgesRef + React state → graphEditing/graphSerialization → persistGraph → queueStateWrite → persistGraphNow → PATCH canvases/{id}/graph/ → WorkflowCanvasViewSet.graph → edit_transaction → WorkflowCanvasGraphSerializer.save → 图记录 + revision + WorkflowStateChange`。

Agent 路径为 `MCP workflow.*_canvas_graph → native_state.handle → authorize(graph) → read_graph/validate_graph/commit_graph → edit_transaction + prepare_graph + 同一 graph serializer`。

两者共用事务和 serializer，但 UI 使用旧整图 PATCH，Agent 使用严格状态文档；Agent 的附加大小、schema 和活动任务检查由 `prepare_graph(agent=True)` 执行，不能直接宣布全路径校验已一致。

前端的布局、批量派生、分组、复制等先构造图，再保存；本地撤销/重做也是图快照。viewport 可通过 canvas PATCH 保存。运行事实由任务路径更新；序列化中已有部分过滤/保护，需要在统一契约时逐字段核对。

反馈：保存回执推进本地版本，浏览器发 `WORKFLOW_CHANGED_EVENT`；409 保留本地草稿并阻止自动覆盖。它不是跨设备持久事件。保存请求中即时生成 request_id，缺少像 CompositionSync 那样完整保留待确认请求的统一机制。

源码：`components/canvas/{FlowCanvas,graphEditing,graphSerialization,canvasStorage}.js[x]`、`services/stateEditing.js`；后端 `apps/workflows/{views,serializers,state_service,graph_state}.py`。

## C03 单节点/所选子图执行与结果同步

```text
TextNode / ImageNode / VideoNode / AudioNode / DynamicSchemaNode
  → 在节点组件和 graphRuntime 中构造输入、解析上游、选择模型和参数
  → runtime.onExecuteWorkflow / onExecuteWorkflowAndWait
  → FlowCanvas.runWorkflowNode（先保存图）
  → workflowService.executeWorkflowNode
  → POST /api/v1/workflows/nodes/{id}/execute/
  → WorkflowNodeViewSet.execute
  → WorkflowNodeExecuteSerializer.save 创建 WorkflowNodeRun
  → enqueue_node_run
  → Celery execute_workflow_node_task
  → prepare_node_run_input_payload + _dispatch_node_execution
  → 对应 execute_* 执行器 / core AI client
  → finalize_success / finalize_failure
  → NodeRun、NodeRunEvent、节点事实和下游 stale
  → SSE / 查询 → FlowCanvas 更新显示
```

类型映射：`text→rewrite`、`image→image_generation`、`video→video_generation`、`dynamicSchema→dynamic_schema`，另有 storyboard/asset_extraction 兼容别名。`custom/group/director` 没有通用异步生成执行分支。

执行器进一步分流：

| 类型 | 执行器内主要链路 | 必须保留的区别 |
|---|---|---|
| rewrite | provider 选择、用户 AI client、媒体输入整理、模型请求、结果标准化 | 编辑正文与调用模型不同；URL 不等于模型确实看过媒体 |
| image_generation | 普通文生图/编辑 → Text2ImageRequest/ImageEditRequest → ImageGenerationService → client factory/provider；grid_split → MultiGridImageService | 切图是本地处理；图片编辑与文生图模型类型不同 |
| video_generation | 输入图片准备 → image2video provider → create_ai_client_for_user → client._generate_video → normalize_video_result | 有供应商差异；默认音轨参数与工作室不完全相同，统一时不能静默改变 |
| storyboard / asset_extraction | 提示词/项目资产上下文 → 模型 → JSON 解析与条目标准化 | 结果会在 apply 链写入领域数据；不能只改展示输出 |
| dynamic_schema | 定义解析 → 提示词 → 模型 → JSON/路径抽取 | 定义版本、输出校验与子图展开需要分别治理 |
| audio | 校验已有 audio_url，标准化为 uploaded-audio 输出 | 目前没有 TTS/音乐模型请求；输入没有 audio_url 会失败 |

供应商 client factory、图片/视频客户端及其轮询和下载分支都已进入后端静态调用索引；本轮没有逐供应商发真实请求。

文本输入含正文、修改要求、上游文本/图/视频；视频上游图片按页面位置排序，必要时向上寻找文本；部分 blob 输入在前端转换/上传。这些规则影响真实生成结果，需要集中成可读可校验的契约。

多选路径：`executeSelectedNodes → executeWorkflowSelection → POST canvases/{id}/execute_selection/ → WorkflowCanvasExecuteSelectionSerializer.validate/save → 拓扑排序 + WorkflowRun/NodeRun → launch_ready_node_runs`。它是按依赖启动，并非简单同时启动所有选中节点。

执行结果：`lifecycle.finalize_success → apply_node_schema_output_normalization → handle_node_run_completed → 按条件 auto_apply`。UI 通过 run/canvas streams 获取变化；`runWorkflowNodeAndWait` 另有查询等待逻辑。

异步回调另有 `postWorkflowCallback → /callbacks/ → WorkflowCallbackEventSerializer.create → idempotency_key 去重 → 更新 NodeRun/节点事实 → handle_node_run_completed/按条件 apply`。回调幂等不等于最初执行提交幂等，迁移时两者都要保留。

差距：输入整理和执行调度尚未成为 UI/MCP 共用的命令服务。NodeRun 的 idempotency_key 被保存并建立普通索引，所查创建链未发现以该键复用原请求的逻辑；不能把“字段存在”当成收费去重已完成。序号分配和重复提交须在生产同型数据库验证，不能直接复用工作室的幂等结论。

源码：节点组件、`graphRuntime.js`、`workflowService.js`、`workflowRunStreamService.js`；后端 `apps/workflows/{views,serializers,tasks,services,node_schema_runtime}.py`、`node_executors/`、`core/ai_client/`。

## C04 结果应用与权威分镜

`NodeRunHistory/历史操作 → applyWorkflowNodeRun → POST node-runs/{id}/apply/ → WorkflowNodeRunViewSet.apply → apply_workflow_node_result → 项目阶段、Storyboard、资产、GeneratedImage/GeneratedVideo、绑定等类型相关记录`。

部分任务成功后由 lifecycle/callback 自动应用；显式 apply 不是唯一领域写入入口。`can_auto_apply_workflow_node_result` 决定自动应用条件。

分镜编辑：`state/storyboards/ HTTP 或 workflow.*_storyboards MCP → read_storyboards/validate_storyboards/commit_storyboards → 锁定 Project → Storyboard → StoryboardStateChange`。revision 是内容/更新时间的哈希字符串，与画布整数 revision 不同。候选必须保留已有 ID 全集，不能增删镜头。

影响分析：`previewStoryboardImpact HTTP / MCP validate → storyboard_impact → 比较字段，列出相关剪辑 clip IDs 和需检查的内容`。只读，不收费，不自动生成。旧项目 `update_storyboard` 兼容写入也需继续纳入 state guard 迁移。

`NativeStatePanel.jsx` 实现了编辑入口，但当前主应用未发现导入链。状态 API/MCP 存在与 UI 可达性分开记录。

源码：`NodeRunHistory.jsx`、`NativeStatePanel.jsx`、`nativeStateService.js`；后端 `apps/workflows/services.py`、`apps/projects/storyboard_state.py`、`apps/content/state_guard.py`、`apps/workflows/production_continuity.py`。

## C05 批量图片、网格与派生

批量：`ImageNode.handleGenerate → FlowCanvas.generateImageBatch → generateImageBatchNodes 构造子节点 → persistGraph → Promise.all(executeWorkflowNode) → 多个独立 NodeRun → streams 汇总进度`。

网格拆切：`ImageNode.handleGridSplitGenerate → onExecuteWorkflowAndWait(operation=grid_split) → execute_image_generation → MultiGridImageService.split_image → normalized_output.tiles → onSplitImageToImageNodes → FlowCanvas.splitImageToImageNodes → 派生节点/图保存`。这里是已有图片裁切，不应默认算成又调用了一次付费生成；裁切已经在后端，派生图编排仍在前端。

差距：浏览器关闭后编排不能自然等价为完整后台任务；创建派生节点与提交所有收费任务不是一个可恢复批次。需记录批次、各子任务幂等键、部分成功和失败位置，重试只处理明确未执行部分。

源码：`ImageNode.jsx`、`FlowCanvas.jsx`、`nodeDataTransforms.js`、后端图片执行器与 `core/ai_client/image_service.py`。

## C06 图片图层编辑和栅格化

`ImageNode → ImageLayerEditor(imageUrl, layerDocument) → imageLayers.renderLayers → 浏览器 Canvas Blob → uploadFile → POST /api/v1/ai/files/upload → FileUploadView → 日期文件存储 → onSave(url, document) → ImageNode.persistNodeData → 图自动保存`。

仅下载时在浏览器直接生成下载，不保存后端项目记录。图层导入图片也走 uploadFile。

差距：图层 JSON 当前嵌于节点配置；图工具能容纳字段不代表已有严格图层契约、授权素材校验或服务端栅格化。渲染文件与保存节点是分离步骤，失败可能留下未引用文件。需建立渲染任务/产物归属和清理策略，保留现有编辑体验。

源码：`ImageNode.jsx` 末尾 onSave、`ImageLayerEditor.jsx`、`imageLayers.js`；后端 `apps/ai_proxy/views.py:FileUploadView`、`core/utils/file_storage.py`。

## C07 动态结构执行、定义与子图展开

定义发现：`FlowCanvas.loadNodeSchemas → listWorkflowNodeSchemas → GET /api/v1/workflows/node-schemas/ → WorkflowNodeSchemaViewSet → WorkflowNodeSchema`。

执行：`DynamicSchemaNode.handleExecute → raw_text/model/node_schema_key → C03 → resolve_node_schema/render_schema_system_prompt → execute_dynamic_schema → parse_json + items_path 等映射 → normalized_output → NodeRun`。

展开：`DynamicSchemaNode.handleRegenerateChildren 或结果处理 → runtime.onMaterializeNodeSchemaGraph → FlowCanvas.materializeNodeSchemaGraph → 读取 materialization.graph 模板 → templateMaterialization 按 item/collection 构图 → 根据选项移除旧后代 → 保存整图`。

后端另有 `materialize_node_schema_subgraph` 和 `system_graph_edit` 保护，但本轮检索只发现定义、说明与测试调用，未发现当前生产执行链调用它。不得把后端保留函数当成已接通。

差距：模板解释存在前后端两套实现；当前执行是按 key/id 解析定义，未形成贯穿执行/产物的不可变结构版本。重新展开有替换旧后代的语义，下一步要先做影响预览和人工修改保护。JSON 解析与字段抽取不等于对任意自定义输出 schema 的完整业务校验。

源码：`DynamicSchemaNode.jsx`、`templateMaterialization.js`、`FlowCanvas.jsx`；后端 `apps/workflows/node_schema_runtime.py`、`node_executors/execute_dynamic_schema.py`、`WorkflowNodeSchemaSerializer`。

## C08 普通画布聊天、上下文和刷新

`App.handleSendMessage → 从 nodeEditorRef 读取引用节点 → prepareAgentEdit → prepareCanvasChat 保存当前图并准备版本保护 → initAgentSession/sendAgentMessage → AgentSessionInitView/MessageView → AgentSessionManager/cache → stream token → GET session/{scope}/stream/ → AgentContextBuilder → AgentGateway.stream_response → OpenCode`。

状态工具通过本轮 state token 调用；`state_auth` 绑定 user/project/canvas/scope/run/capabilities，并在结束/停止时撤销。不是传入任意 canvas ID 就拥有权限。

反馈：App 处理 token/tool/message/ui_intent/done，完成后刷新相关状态；FlowCanvas 在 focus 时读取远端版本，dirty 时保留草稿。部分业务动作仍由回复中的 `agent-ui` JSON 驱动前端执行，再回报 ui-result。

差距：这条路径与工作室独立 worker 路径不同；发送前保存不是共享草稿。选择、筛选、播放位置、草稿版本未形成统一上下文协议，也无业务事件持续通知正在规划的 Agent。

源码：`App.jsx`、`agentService.js`、`FlowCanvas.prepareCanvasChat/refreshAgentState`；后端 `apps/agent/{views,services/context_builder,services/session_manager,services/gateway}.py`、`apps/workflows/state_auth.py`。

## C09 导演台状态、创建、历史与拍摄

已有场景：`DirectorEditor → runtime.onSaveDirectorScene → FlowCanvas.saveDirectorScene → 队列化整图保存 → graph serializer 校验 directorScene`。Agent：`workflow.list/read/validate/commit_director_scene → state_auth.authorize → read_scene/commit_scene → validate_scene → 节点 config_data.directorScene + WorkflowStateChange`。场景使用画布 revision。

新建仍有 `agent-ui.create_director_scene → App → nodeEditorRef.createDirectorScene → 新节点 → persistGraph` 兼容链。应迁为服务端候选图/正式创建回执，保留 UI 聚焦。

历史：`getDirectorHistory/undoDirectorChange → directors/{node}/history/ → DirectorHistoryView → 按基础版本作为新变更提交`。

拍摄：`DirectorEditor WebGL 拍摄 → onCapture(file, aspectRatio) → FlowCanvas.captureDirector → uploadFile → 创建图片节点并更新 directorPreviewUrl → 保存图`。当前 captureDirector 使用原 edges，没有在该函数增加场景到图片的边；来源关联需要单独补齐。场景编辑可用 MCP，不代表拍摄有无页面服务。

源码：`DirectorNode.jsx`、`editor/director/`、`directorStateService.js`、`FlowCanvas.jsx`；后端 `state_views.py`、`state_service.py`、`director_contract.py`、`contracts/director-v2.json`。

## C10 漫剧会话、后台执行、表单、停止

```text
ComicStudio/useComicSessions
  → workspaceService list/create/get/update
  → /api/v1/agent/workspaces/ → WorkspaceSession（project/user + payload）
  → send：保存模型/设置，initAgentSession，sendAgentMessage
  → AgentSessionMessageView._start_workspace
  → 校验引用，begin_workspace_run，保存冻结 request/run
  → Celery queue='agent'：execute_workspace_agent
  → workspace_run.execute_workspace_run
  → AgentContextBuilder + AgentGateway → OpenCode
  → RunEvents Redis Stream + save_run 的数据库快照
  → streamAgentSession(lastEventId) → applyAgentEvent → 界面
```

UI 断线后使用游标重连并从数据库快照恢复；切换会话不等于停止后台执行。`RunEvents.claim` 是带 TTL 的领取标记，不能证明 worker 崩溃后具备完整接续和租约恢复。

授权入口也不同：comic_workspace 上下文提供 media_session_token；画布 state_token 在普通画布 stream 路径签发。本轮未发现工作室后台路径为项目图/分镜签发相应状态授权。MCP 里列出工具不等于当前执行已获准使用这些工具；跨入口接续需显式选择目标和签发授权。

提问：`form.created → AgentForm → replyAgentForm → AgentSessionFormView → runtime form/reply → settle_workspace_form`。这是已有问答通路，不是内容哈希/版本绑定的业务审批。

停止：`abortAgentSession → revoke state grant → run stopping → gateway.abort_session → save_run stopped → 发布 done/结束本轮`。排队媒体任务启动前检查 run，已经在供应商执行的任务不能据此承诺已取消。

模型/设置在发送时写入本轮 request，模型切换提示下轮生效。全项目级连续任务、执行中改要求和阶段确认版本仍需正式对象表达。

源码：`ComicStudio.jsx`、`useComicSessions.js`、`agentMessage.js`、`AgentForm.jsx`；后端 `apps/agent/{views,workspace_views,tasks,models}.py`、`services/{workspace_run,run_events,session_manager,context_builder}.py`。

## C11 素材、引用、发布与上传

资产列表：`LeftPanel → fetchAssets/fetchProjectAssets → /api/v1/prompts/variables/ 或 projects/{id}/available_assets/ → GlobalVariableViewSet/ProjectViewSet → GlobalVariable + project bindings`。

发布：`PublishAssetButton/右键 → FlowCanvas.publishNodeAsset/saveMediaNodeToAsset → publishProjectAsset → projects/{id}/publish_asset/ → ProjectViewSet.publish_asset → GlobalVariableSerializer.save + _ensure_project_asset_binding → 资产记录/文件/绑定`。部分业务组织仍在 view。重命名和删除走 variables PATCH/DELETE；结果通知目前以浏览器事件和重新查询为主。

引用：`ReferencePicker → workspaceUtils` 将资产/画布节点保存为来源 JSON 快照；工作区文件引用则保存 path/version。后端 `reference_context` 重新打开获准文件并核对版本，返回运行时路径。快照不等于实时链接，引用中的媒体仍须实际读取。

通用上传：`uploadFile → FileUploadView → image_storage/video_storage → URL`。工作室上传使用私有文件 API，是不同权限和存储模型。不能仅统一 URL 字段就认为完成资产统一。

差距：统一素材身份、来源、使用者、权限和删除影响；导入/发布是显式命令。Agent 查询目录不应得到连接凭据或无关项目私有文件。

源码：`assetService.js`、`assetReuse.js`、`PublishAssetButton.jsx`、`ReferencePicker.jsx`、`workspaceUtils.js`；后端 `apps/projects/{views,asset_context}.py`、`apps/prompts/{views,serializers,models}.py`、`apps/ai_proxy/views.py`。

## C12 工作室付费媒体任务

`OpenCode → MCP workspace.generate_image/generate_video → submit_generation → authorized_session → request fingerprint + model/settings/reference versions + 可选 storyboard snapshot → 锁定 WorkspaceSession → 每轮任务次数限制 → WorkspaceGeneration.get_or_create(session, request_id) → Celery generate_workspace_media → execute_generation → 检查本轮有效性、模型与引用版本 → 共享 image/video 执行器 → 下载并 write_file 保存私有工件 → result(path/version/input_snapshot)`。

查询：`workspace.generation_status → session 授权下查 job → queued/running/succeeded/failed/cancelled/unknown`；超时 unknown 不等于失败可重发。数据库唯一约束是 session/request_id，参数变化拒绝复用。

已有：任务持久化、逐轮授权、次数上限、冻结模型和引用、源分镜快照、失败提示、启动前取消检查。缺口：金额预算预占/结算、统一供应商任务对账/取消、与画布执行一致的命令服务、完整阶段验收。模型调用成功但文件保存失败也需能恢复交付，不能直接重新付费生成。

源码：`apps/mcp/toolsets/workspace_media.py`、`apps/agent/models.py`、`services/generation.py`、`services/model_capabilities.py`、`apps/agent/tasks.py`。

## C13 工作区文件和人工编辑

`WorkspacePanel → workspaceService → WorkspaceFilesView/WorkspaceFileView → workspace.list_entries/open_file/write_file/rename_file/delete_entry/create_directory`。

目录真实边界：`{root}/{user_id}/{project_id or session_id}`。同用户同项目多会话共享文件，因此冲突不能只按会话判断。

HTTP 写入使用项目目录文件锁、expected_version 和临时文件原子替换；覆盖上传、重命名、删除有条件检查。编辑草稿目前在组件状态保留，离开有保护。私有媒体通过鉴权 blob 读取，不应把临时 blob URL 存为跨设备素材地址。

目录刷新：运行时约 3 秒，非运行时约 8 秒；当前文件变化提示与用户草稿分别维护。Agent 普通文件编辑仍依赖 OpenCode 文件能力，共享文件挂载不能自动让它遵守 HTTP 的 expected_version/锁。

差距：统一版本化文件提交与历史、稳定 file ID、重命名后引用更新、回收/恢复、跨设备草稿，以及按项目运行冲突和目录事件。路径约束已经存在，应复用，不改成任意磁盘访问。

源码：`WorkspacePanel.jsx`、`workspaceService.js`；后端 `workspace_views.py`、`services/workspace.py`、`services/gateway.py:bind_workspace`。

## C14 模型、提示词片段、调用历史

模型列表：`FlowCanvas/ModelPicker → modelMarketplaceService 或 agent/models → AIModelsView / AgentModelListView → ModelProvider、运行时可用性`。

管理：`ModelManager/VendorModelImport → modelManagementService → ModelProviderViewSet → ModelProviderService → 模型、供应商连接配置、OpencodeConfigSyncService`。连接测试可能触发真实模型调用；配置写入不等于运行中的 OpenCode 已加载。

提示词：`PromptSnippetManager/PromptSnippetTextarea → promptSnippetService → PromptSnippetViewSet.quick_save/CRUD → PromptSnippet`。模板服务与后端模板版本/调试存在，但 Linknow 当前未发现 promptTemplateService 的入口导入链。

历史：`ModelCallHistory → usage-logs/ + summary/ → ModelUsageLogViewSet/ModelUsageLogService`；前端轮询。后端 `audit_context`、`audit_request`、`record_agent_message` 等记录跨入口调用，但它不是原子预算账本或完整业务变更审计。

音频：AudioNode 和执行器存在，但默认新增入口注释，模型分类中也有音频排除规则；execute_audio 明确仅支持已上传音频资产直通。新增真实 TTS/音乐生成属于单独功能建设，不能只开放菜单。

源码：`components/models/`、`ModelCallHistory.jsx`、提示词组件、相关 services；后端 `apps/models/{views,services,audit,opencode_config,token_utils}.py`、`apps/prompts/{views,services,models}.py`。

## C15 时间线编辑、素材接入和媒体事实

`CanvasNavigator → App.editor hash → VideoEditor → useCompositionSync → CompositionSync → compositionService → CompositionView → read_composition/save_composition → WorkflowComposition/WorkflowCompositionChange`。

旧本地剪辑/装配草稿通过 `legacyComposition` 形成候选，确认导入才写服务端。CompositionSync 有独立 revision、稳定 pending 请求重试、本地备份、冲突/恢复/离线状态和 700ms 自动保存。应作为其他编辑器的参考基础。

Agent：`workflow.read/list_assets/validate/commit_composition → composition_state.handle → authorize(composition[, media_sources]) → 同一 composition service`。素材包含画布来源，新增授权可接项目视频和工作室私有视频/音频；旧 token 不自动扩权。

素材来源：`composition_assets → production_continuity.project_assets/workspace_assets`。工作室使用 path/version 和生成输入快照；旧项目视频没有可靠生成输入版本时明确未知，不倒填当前分镜版本。

本地导入/重关联、SRT、字幕、轨道和片段操作先构造文档再保存。私有播放走 `usePrivatePlayback → workspaceService.blob(expectedVersion)`，临时地址不作为持久来源。

核验：`AssetLibrary → mediaFacts → CompositionMediaFactsView → inspect_workspace_media → 授权本地文件 + wave/ffprobe → WorkflowMediaInspection`。有来源版本缓存、大小/时间边界，只核验本地工作区媒体。不是远端任意 URL 分析、抽帧或视觉/听觉理解。已核验时长会约束裁剪范围。

交付清单：`exportManifest → 先保存 → delivery_manifest(base_revision) → 缺失/范围/版本警告 + 脱敏来源`。不生成视频。

反馈：当前有明确“载入云端版本”入口；没有统一业务事件自动协调所有前端草稿。Agent 接收的是已提交时间线，不是本地剪辑草稿/播放选择。

源码：`VideoEditor.jsx`、`AssetLibrary.jsx`、`useCompositionSync.js`、`compositionDocument.js`、`services/compositionSync.js`；后端 `composition_{views,service}.py`、`production_continuity.py`、`media_facts.py`。

## C16 成片预览和导出

`CompositionPreview → Compositor` 与 `VideoEditor.exportVideo → exportComposition → Canvas.captureStream + WebAudio + MediaRecorder → Blob → 浏览器下载`。格式支持由浏览器探测；当前存在 10 分钟等边界，页面需保持可见。取消使用 AbortController。

当前链没有创建服务端 render job、保存正式导出产物或给 Agent 返回可查询的渲染回执。因此 timeline commit、manifest 或聊天 done 都不能代表已导出。

旧 `AssemblyPanel/exportAssembly` 是另一条浏览器装配路径，未发现当前主入口导入链。迁移前检查是否仍需兼容旧数据，不复活旧界面作为新架构。

下一步：定义与现有预览一致的渲染语义，提供无页面的受控渲染任务及产物记录；验证字幕、图层顺序、转场、音轨和时长的一致性。

## C17 账号、展示设置与辅助入口

`landing/account.js / LoginPage → authService/AuthContext → users login/register/logout/token-refresh/profile/change-password → 用户/JWT`。普通 api 和部分 blob/Agent stream 有刷新 token 逻辑，工作流 stream 是另一路 fetch；重连与过期处理需统一核对。

`UserSettingsModal → 模型/片段/教程/管理导航`；个人资料保存按钮调用可选的 onUserInfoSave，但当前 Sidebar 未传这个回调，未接通到 profile API。后端 profile/password API 存在不能当成当前设置页已保存成功。主题、浮窗位置、分栏等在页面或本地存储。只把与任务相关的选择/编辑上下文共享给 Agent，凭据管理保留独立授权。

`AdvertisementBar → content/advertisement/`，展示数据与本地关闭状态。帮助/管理跳转不应混成创作能力或自动操作外部系统。

## C18 共享后端的兼容/旁路写入

全量接口候选见 `evidence/endpoints.json`，全部方法调用目标见 `backend-index.json`。需要继续纳入迁移的主要边界：

- Projects：阶段执行/重试、暂停/恢复、回滚、更新阶段数据/改写/分镜/运镜、pipeline、资产提取确认/图片生成、模板保存、导出与剪映草稿。
- Workflows：定义/结构 CRUD、节点/边独立 CRUD、run start/pause/resume/retry、callbacks、结果自动/手动应用。
- Prompts：模板集与版本、变量资产、调试会话/run/artifacts、保存模板。
- Scripts：Screenplay/ScreenplayEpisode CRUD。
- AI proxy：聊天、图片/视频直接生成及通用上传。
- Content/storage：素材列表、图片/视频读取、广告。

这些并非都在 Linknow 暴露，但共享数据库和领域服务可能被它们写入。保留兼容入口并路由到共享服务，避免新协议保护被旧调用链绕开。不能因为 Vue 不改造而忽略后端兼容写入。

源码：各 app 的 `urls.py/views.py/serializers.py`、projects services/tasks/queue、content state_guard；数据库写候选已附 owner 和行号。索引中的 `.save/.update` 也包含 serializer/普通对象方法，需人工判别，不自动当作数据库旁路。

## C19 MCP 注册、通用工具和 OpenCode

`/mcp/ → MCPServerView/MCPSSEMessageView → check_mcp_auth → registry.list_tools/call_tool → 6 个 toolset → 业务服务或旧工具处理器`。tools.py 只是 registry 的 re-export，并非另一套注册表。19 个实际工具名已展开循环生成部分。

状态工具额外校验逐轮 token；工作室媒体额外校验 session/run。旧 `image.generate` 直接调用图片执行器，`artifact.save` 写日期目录 JSON；没有相同的逐轮工作室/画布授权参数。下一步统一作用域治理和私有产物归属，保留所需兼容，不把共享 MCP 连接凭据当用户业务授权。

OpenCode：`gateway._is_v2 → 两套 HTTP 分支 → remote session/model/MCP registration/prompt/event/message/form/abort`。`_stream_v2` 手工转换事件，权限请求当前会中止并提示去控制台，普通表单已有产品内回答路径。SDK 不能替代业务审批。

运行配置：`ai_story_agent/Dockerfile` 固定 `2.6.4`；compose 共享工作区，prompt/skill 文件由后端读取。实际运行版本、配置继承、部署挂载、OS 隔离和 SDK 覆盖范围尚未验证。

运行提示词、MCP initialize instructions、旧文档之间有过时描述，应与真实能力契约一起更新。配置和默认凭据不在本报告复制。

## C20 实现存在但不能宣称已接通

- `aiService.js` 中 analyzeVideo/extractKeyframes 指向客户端封装路径，本仓库 AI proxy urls 没有对应路由，且未发现主入口导入链；不能称为已具备视频理解。
- cacheService、外部图床 helper、promptTemplateService 的存在不等于当前页面有调用。
- NativeStatePanel、AssemblyPanel、ArtisticProgress、旧 context hooks 等无主入口静态导入链。`frontend-index.json` 列出全部候选，静态结果仍需运行确认。
- 后端子图生成保留函数有测试，不等于任务成功时在生产调用。
- AudioNode 已注册渲染，但默认新增菜单注释；恢复老图与新建功能分开验收。

这些标为“潜在/旧路径”，不删除、不当作已上线，也不在新能力覆盖统计中冒充完成。

# 动态结构节点共享展开（2026-12-22）

本轮完成：UI 和 Agent 使用同一套服务从真实服务端结构结果构造完整候选图，通过既有画布状态提交保存。支持逐项子图和集合子图、稳定 ID、人工修改与产物保护、来源固定、幂等回执。Vue 不变，不调用模型，不部署。

## 用户看到的变化

动态结构节点执行只产生结构结果。点击“预览展开结果”后，会看到使用的结构定义、节点/连线增删改数量、节点名称与正文/提示词摘要、保护提示，再确认展开。浏览器不再解释模板或自动删除重建旧子图；原 `templateMaterialization.js` 及其导出已移除。

再次预览没有差异时，不重复提交。模板更新、结构结果变化或重新排列数据时，已有子节点不会简单全部删除。确认提交的回执丢失，可以“核对原提交”，沿用原请求 ID 和参数；未知结果或冲突会阻止旧本地图继续覆盖服务端，保留草稿并提供重新载入入口。

这是一处明确的兼容行为变化：旧的“生成后自动展开”和“再次生成子节点”改为显式预览确认，避免长任务完成时后台替换用户已经编辑的子图。图片批量派生、九宫格拆图、成片渲染不属于本轮。

## 统一调用链

- HTTP 预览：`POST /api/v1/workflows/canvases/{canvas_id}/nodes/{node_id}/expansion/preview/`，body 为 `schema_version: 1`、`base_revision`，可选 `run_id`。
- MCP 预览：`workflow.preview_node_expansion`，增加当前 `state_token` 和 `node_id`，画布从授权确定。
- 统一服务：`apps.workflows.expansion_service.preview_expansion` 只读、校验和构造候选，不写图、不创建任务。
- 提交：既有 HTTP `PUT .../state/graph/` 或 MCP `workflow.commit_canvas_graph`，原样提交预览返回的 `document`、`expansion`、基础版本，并附稳定 `request_id`。不新增专用的 Agent 写库逻辑。
- Linknow 沿用可恢复的 `saveCanvasGraph` 请求留存。旧 `/graph/` PATCH 在请求含 expansion 时转成同一状态提交，和 MCP 可重放同一回执。

完整候选仍是普通 nodes/edges 状态。`expansion` 引用包含源节点、选中的已完成 run（旧数据可为空）、定义摘要、结果摘要和候选指纹。提交在画布锁内重新构造并比对，拒绝被篡改或已经过时的候选。自定义编辑仍可用普通图状态协议完成；不把每一种模板调整增加为新 Action。

预览响应还提供 changes、node_changes、protected_fields、warnings、identity_strategy、requires_baseline 和来源说明。原样提交才登记共享展开基线；若要额外改候选内容，应先提交展开，再用普通图协议编辑，避免将人工调整误记为自动生成基线。

## 来源和契约

默认使用该源节点最近完成的 run，可指定同一节点的历史已完成 run。优先读取 run 固定的 node_schema 快照及 normalized_output；后续修改定义不会悄悄改变历史执行的展开含义。仍核验定义可访问、用户/画布/节点归属和当前授权。

没有执行记录的旧节点可以读取服务端 latest_output；没有定义快照的旧 run 使用当前可见定义。预览明确区分“执行时固定定义”和“当前兼容定义”，不声称已知旧定义版本。客户端不能上传 items、latestOutput、schema 或所有权替代服务端来源。

支持：

- materialization.mode 为 per_item_subgraph 或 collection_subgraph。
- output_schema.items_path/itemsPath，及既有 items、schema_output.items、storyboards 数组回退。
- 常见模板字段别名：template_node_id/id/node_key/key，type/node_type，data_mapping/dataMapping/data/config_data，source/target 及端点/handle 别名。
- 仅点路径模板，例如 `{{ item.text }}`、`{{ items }}`、`{{ parent.summary }}`、`{{ index }}`。整值引用保留数组、对象等 JSON 类型，嵌入字符串时序列化；支持嵌套数据映射。缺失路径显示警告并留空，不编造媒体链接。
- 固定数值的模板位置与尺寸、既有默认布局尺寸和间距。未知节点类型、无效端点、环、非法导演台、运行事实注入等明确拒绝，不静默跳过。

不执行任意 JavaScript/Jinja 表达式、过滤器或代码。若旧模板依赖这些非点路径语法，需先整理定义，不能因兼容而执行不可信模板代码。

限制：单次最多 500 个对象数据项、100 个节点模板、300 个边模板，展开最多 1500 个节点、2000 条边；源与模板、生成候选及最终画布分别受 2 MB 限制，现有画布整体数量/字段契约继续生效。所有校验在写入前完成。

## 稳定身份与保护规则

有 materialization.item_key_path 时使用该相对路径；否则，所有项有 id 时使用 id；再否则按索引识别并显示警告。稳定键必须存在、非空、唯一。没有稳定键时，不保证重排后仍对应同一业务项，不能把索引伪装成业务身份。

新 ID 由画布、源节点、定义 ID、数据项稳定键和模板标识确定。模板建议设置稳定 template_node_id 和边 id；修改正文/重试不会生成一套新身份。已登记子节点沿用原 ID；正常业务编辑后，其他未请求修改的节点和连线保持原值。

既有 WorkflowStateChange 在同一次原子提交中记录 expansion_state，保存上次生成的基线。它是历史快照，不是 Agent 的第二份业务状态；实际画布仍是唯一权威数据。没有新增数据库表或迁移。

再次展开进行三方比对：上次生成基线、当前画布、此次候选。未被改动的字段可更新；人工改过的正文、布局、参数和手工删除意图保留并报告。结果项移除时，只自动移除未修改、没有外部引用、没有执行历史/真实产物的托管对象。带实际输出或执行历史的子节点保留；已有连线、分组或嵌套展开引用也阻止自动级联删除。模板展开不替用户删除已经生成的成果。

能可靠识别的旧浏览器子节点和连线按现有元数据登记，不重新创建，不覆盖当前内容；预览 requires_baseline 时可确认仅登记基线。无法可靠对应或重复的旧记录会提示核对，不提供强制覆盖。旧内部分支 materialize_node_schema_subgraph 已委托共享预览/提交，只接受持久化的 completed 结果，不再直接 update_or_create 覆盖子图，也不在 worker 成功回调中自动运行。

请在将来的历史清理策略中保留最后一次展开基线；如果基线缺失，服务回到保守识别/人工核对，而不是猜测并覆盖。

## 授权和结果语义

预览工具是当前 graph 范围内的候选构造；提交仍使用既有图写入授权、基础版本和 request_id。撤销/结束后 MCP 授权失效。新增能力没有增加模型执行、跨画布或跨用户权限。

展开产生的子节点不会继承父节点的 node_execution 授权；生成子节点媒体必须独立获准。展开不会调用模型、不会把模板里的 URL 写成 verified/latest_output、不会把节点标成 completed。页面应称“已展开”，不能称“图片/视频已生成”。

生成结果、最新完成 run 或兼容定义在预览后发生变化，即使 edit_revision 未变，也会使原引用失效；冲突重读，不强制覆盖。预检成功不表示提交成功，只有回执确认才表示保存。旧回执重放先于新状态校验，响应丢失不会因后续变化重复建图。

## 本地验证与证据

- Django 384 项，19 项因条件跳过，零失败。
- 隔离 MariaDB 11.8.6：36 项通过，其中两项使用真实双连接，验证不同展开请求争用同版本只有一个成功、同请求并发只记一次历史并返回同一回执。现有四项条件唯一约束警告保留，不等同生产 MySQL 精确版本验收。
- 前端 19 项通过，lint/build 通过，构建保留既有大包提示。
- 真实 Chromium + 实际本地 Django：6 项通过，覆盖预览不写图、真实成功提交但回执丢失后的原请求重放、稳定子图落库、没有新增模型任务、重复预览无差异、浏览器人工修改子节点后保护。使用独立库中的**合成 completed 结构结果**，不是本轮真实模型生成。
- HTTP MCP 与 UI 预览/提交一致性、授权撤销、来源变化、历史失败原子回滚、遗留登记、已有产物/历史保留、展开子节点不继承执行授权均有测试。
- 不依赖模型响应，不调用付费模型，未部署，未修改原有业务数据。

[浏览器结果与截图](../../docs/verification/node-expansion-2026-12-22/summary.json)、[预览截图](../../docs/verification/node-expansion-2026-12-22/expansion-preview.png)、[完成截图](../../docs/verification/node-expansion-2026-12-22/expansion-complete.png)。

复跑脚本：`ai_story/scripts/seed_native_expansion_acceptance.py` 在 ACCEPTANCE_ROOT 内的隔离 SQLite 库创建合成结构；`linknow/tapnow-studio/scripts/verify-expansion-browser.cjs` 访问本地 8010/5176，使用真实 UI 和 API，仅对成功请求丢弃回执来检验恢复。需要已有的测试用户 private/fixture.json、隔离设置和凭据，显式设置 ACCEPTANCE_ALLOW_WRITES=1，PLAYWRIGHT_MODULE 指向 Playwright；不修改产品依赖。

```sh
# backend 目录；隔离设置及 base fixture 的格式承接 native_live_acceptance.md。
ACCEPTANCE_ALLOW_WRITES=1 ACCEPTANCE_ROOT=/path/to/isolated-fixture \
  PYTHONPATH=/path/to/isolated-fixture:. DJANGO_SETTINGS_MODULE=acceptance_settings \
  uv run --no-sync python ../scripts/seed_native_expansion_acceptance.py
# Linknow tapnow-studio 目录
ACCEPTANCE_ALLOW_WRITES=1 ACCEPTANCE_ROOT=/path/to/isolated-fixture \
  PLAYWRIGHT_MODULE=/path/to/playwright-core node scripts/verify-expansion-browser.cjs
```

日志：`/tmp/expansion-full-regression.log`、`/tmp/expansion-mysql.log`、`/tmp/expansion-js-tests.log`、`/tmp/expansion-lint.log`、`/tmp/expansion-build.log`、`/tmp/expansion-browser.log`。临时服务验收后停止，隔离数据保留；日志/截图不包含测试凭据。

## 启用与回退

无需新增 migration，依赖已有状态历史和上一轮 0015_node_execution。部署时 backend 与 Linknow 同步更新，MCP 重新发现工具；本轮未执行部署。后端旧图 API 兼容保留，不恢复无版本覆盖。

回退时可隐藏预览入口/工具，保留已展开图、稳定 ID、历史和请求回执；不要恢复旧的自动删除重建逻辑，不清空展开历史。不在回退过程中重新执行模型。批次编排、完整草稿与业务事件同步、全产品写入收口仍是后续任务。

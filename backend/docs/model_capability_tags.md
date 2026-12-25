# 模型能力标签

模型管理新增固定能力标签：文本生成、图片理解、多图理解、视频理解、图片生成、参考图生成、图片编辑、视频生成、语音识别、语音合成。标签用于产品选模与节点提前过滤，不代表接口已通过真实能力验证。

## 使用

- ai_story：模型列表可查看和按能力过滤；创建/编辑模型时在“支持的能力”选择固定标签。
- linknow：模型超市同样展示标签和能力过滤，创建/编辑/克隆模型均可调整。供应商批量导入的模型默认自动识别，导入后可逐个编辑。
- 自动模式根据模型 ID（`model_name`）及已有模型类型推断标签；已知视觉模型、图片模型等使用保守的名称规则，未知或不透明端点不推断视觉及参考图能力。识别不准时手动调整，不会阻止保存。
- 手动修改后，改名不会覆盖标签。清空全部标签也是有效的手动状态。点击“恢复自动识别”后重新跟随模型名称。
- 旧的 `extra_config.supports_vision`、`supports_reference_images` 在自动模式继续兼容；手动标签优先于这些旧字段。前端自动预览也合并这两个兼容字段。新用户不必再编辑 JSON 来声明视觉/参考图能力。

## 数据与接口

`ModelProvider.capabilities` 是 nullable JSON 列表。数据库 `null` 表示自动模式，列表（包括 `[]`）是显式手动覆盖。API 输出 `capabilities` 总是返回当前有效标签，另以 `capabilities_source=auto|manual` 标明模式。更新时省略 capabilities 保持原模式，提交 null 恢复自动，提交固定选项列表切换为手动。未知标签、重复标签、错误类型均返回 400。

`GET /api/v1/models/providers/capability_options/` 返回固定 options、node_requirements 和名称推断的 inferred。可传 model_name、provider_type，并可传旧字段 supports_vision/supports_reference_images 的 true/false 字符串以预览兼容配置。不会调用供应商或产生模型费用。

列表、active_providers、simple_list、by_type 以及 `/api/v1/ai/models` 支持 `capabilities=image_understanding,multi_image_understanding`，多个条件为 AND；也支持 `node_type=video_analysis` 等固定节点需求。未知标签或节点名返回 400。类型、启用状态等原有过滤可同时使用。统一工作流能力目录给每个模型附带 capabilities，并为节点契约提供 required_model_capabilities。

视频分析上传、角色归一选模要求图片理解与多图理解；复刻图片要求图片生成与参考图生成。复刻视频仍保留可关闭音轨的执行器和时长约束，标签不绕过实际协议限制。提示词阶段选模按对应节点需求过滤，linknow 画布基础选模按生成类型过滤，统一节点执行入口也检查基础能力，显式选择不匹配模型时不会自动切换为其他付费模型。

标签只标记模型能力，不代表当前执行器已支持该模型的全部输入方式。例如视频理解标签不自动将“视频 URL 的文字提示”变成真实视频输入。

## 部署与验证

新增迁移：`models.0009_modelprovider_capabilities`。运行 `uv run python manage.py migrate`，更新 API/worker 并重新构建两套前端。旧模型不需要重新导入或批量改写，读取时即可获得有效标签。未执行迁移不能先启动依赖新字段的代码。

测试覆盖名称推断、未知名称、手动覆盖、空列表、恢复自动、旧字段兼容、固定词表校验、各列表多能力过滤、认证、视频解读筛选和原有模型/工作流回归。真实模型能力测试、浏览器手动交互和线上部署不在本地自动测试范围内。

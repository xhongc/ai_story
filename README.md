# AI Story - AI驱动的故事视频自动化生成平台

[English Version](README_EN.md)

![logo](docs/images/logo.png)

<div class="column" align="middle">
    <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/Python-3.11-blue.svg" alt=""></a>
   <img src="https://img.shields.io/github/stars/xhongc/ai_story?color=informational&label=Stars">
  <img src="https://img.shields.io/docker/pulls/xhongc/ai_story-backend" alt="docker-pull-count" />
  <img src="https://img.shields.io/badge/platform-amd64/arm64-pink?style=plastic" alt="docker-platform" />
</div>


> 🎬 **从文案到视频，一键生成** - 让AI帮你创作专业的故事视频

## 产品简介

AI Story 是一个基于人工智能的故事视频自动化生成平台。只需输入一个故事主题,系统就能自动完成文案创作、分镜设计、图片生成、运镜规划和视频制作的全流程,让视频创作变得简单高效。

---

## 💎 Sponsors赞助商

<table>
  <tr>
    <td width="190" align="center">
      <a href="https://metaso.cn/minimax-h3/?s=ai_story" target="_blank" rel="noopener"><img src="docs/images/sota.jpg" width="163" alt="秘塔科技 MetaSota"></a>
    </td>
    <td>
      <strong>视频生成 API｜秘塔科技</strong><br>
      【MiniMax H3】视频生成1分钱一秒，我们准备了8000张GPU支撑服务：<br>
      768P 低至0.01元/秒，1080P 低至0.016元/秒。<br>
      支持直出30秒视频、API 兼容 OpenAI 协议、ComfyUI，比本地部署还便宜。<br>
      【HappyWan】限时折扣：5.8折！<br><br>
      🎁 通过 <a href="https://metaso.cn/minimax-h3/?s=ai_story" target="_blank" rel="noopener noreferrer">ai_story专属链接注册</a>，即可领取赠送额度及专属优惠。
    </td>
  </tr>
  <tr>
    <td width="190" align="center">
      <a href="https://www.compshare.cn/video-studio?ytag=GPU_YY_YX_git_ai_story" target="_blank" rel="noopener"><img src="docs/images/UCloud.png" width="163" alt="优云智算 by UCloud"></a>
    </td>
    <td>
      <strong>优云智算 H3 视频生成服务</strong> 优云智算提供高性价比 H3 视频生成服务，涵盖文生视频、首尾帧及全能参考。支持最长 30s 视频、4K 画质，<strong>768P 仅 0.08 元/秒</strong>。支持 API 调用、企业高并发、自助开票。通过<a href="https://www.compshare.cn/video-studio?ytag=GPU_YY_YX_git_ai_story" target="_blank" rel="noopener noreferrer">专属链接</a>注册，即可领取免费赠送额度。
    </td>
  </tr>
  <tr>
    <td width="190" align="center">
      <a href="https://5gtoken.com/login?dist=0494ce61a85d0e25" target="_blank" rel="noopener"><img src="docs/images/5g.png" width="163" alt="AI 超级工厂"></a>
    </td>
    <td>
      <strong>AI 超级工厂聚合多款模型</strong> 驱动无限可能,一站式 AI 模型 API 聚合平台，兼容 OpenAI 接口标准，<strong>兼容 OpenAI 接口标准，
支持 GPT-5 / Claude 4.7 / DeepSeek / Gemini 等百余款主流模型 <a href="https://5gtoken.com/login?dist=0494ce61a85d0e25" target="_blank" rel="noopener noreferrer">
    </td>
  </tr>
  <tr>
    <td width="190" align="center">
      <a href="https://www.volcengine.com/activity/ai618?utm_source=OWO&utm_medium=devrel-1&utm_campaign=hw&utm_term=ai_story&utm_content=hw" target="_blank" rel="noopener"><img src="docs/images/volc.png" width="163" alt="火山方舟"></a>
    </td>
    <td>
      <strong>感谢字节火山引擎赞助本项目！</strong> 火山方舟 Agent/Coding Plan 国模套餐首购 9.9，支持 GLM-5.3、Kimi-K3、DeepSeek、MiniMax、Doubao等，注册免费领2500w Token，统一 API，适配编码与智能体开发。<a href="https://www.volcengine.com/activity/ai618?utm_source=OWO&utm_medium=devrel-1&utm_campaign=hw&utm_term=ai_story&utm_content=hw" target="_blank" rel="noopener noreferrer">立即前往</a>
    </td>
  </tr>
</table>

---
## 🚀 快速开始

### 使用 Docker Compose 一键启动
本地创建一个 compose yml 文件
```yml
services:

  # Redis缓存和消息队列
  redis:
    image: redis:7-alpine
    restart: unless-stopped


  # Django后端
  backend:
    image: xhongc/ai_story-backend
    restart: unless-stopped
    volumes:
      - ./data/backend:/app/backend/data
      - ./storage:/app/storage
    environment:
      - DJANGO_SETTINGS_MODULE=config.settings.production
      - REDIS_HOST=redis
    depends_on:
      - redis

  # Celery Worker
  celery:
    image: xhongc/ai_story-backend
    working_dir: /app/backend
    command: celery -A config worker -l info -P gevent
    restart: unless-stopped
    volumes:
      - ./data/backend:/app/backend/data
      - ./storage:/app/storage
    environment:
      - DJANGO_SETTINGS_MODULE=config.settings.production
      - REDIS_HOST=redis
    depends_on:
      - redis

  # Vue前端
  frontend:
    image: xhongc/ai_story-frontend
    restart: unless-stopped
    ports:
      - "3000:3000"
    depends_on:
      - backend
```

> 注意：Celery 服务需要在 `/app/backend` 目录下启动，否则会报 `Unable to load celery application. The module config was not found.`。

```bash
# 启动所有服务
docker-compose up -d

或者

docker compose up -d

# 创建管理员账号
docker-compose exec backend python backend/manage.py createsuperuser
```

**访问地址:**
- 前端应用: http://localhost:3000
---

## 界面预览

LinkNow 将 AI 剧本创作、分镜设计、可视化节点工作流、3D 场景预演与多轨视频剪辑连接在同一个创作空间。以下以《云海来信》演示项目展示从故事企划到成片编辑的操作界面。

### AI 视频工作流与无限画布

在画布上组织故事企划、分镜脚本、场景参考与视频片段，通过节点连线梳理创作流程，并将 3D 导演台的拍摄画面带回画布。

![LinkNow AI 视频工作流：剧本、分镜、场景图片、视频片段与 3D 导演台的无限画布](docs/images/linknow/ai-video-workflow-canvas.png)

### AI 漫剧工作室与剧本工作区

围绕创作会话整理故事方向，在工件工作区浏览场景参考、镜头素材与脚本文件，支持文件预览、编辑和引用到对话。

![LinkNow AI 漫剧工作室：云海来信创作会话与场景参考素材库](docs/images/linknow/ai-comic-studio.png)

![LinkNow 漫剧剧本工作区：故事梗概、角色设定与分镜脚本文件预览](docs/images/linknow/comic-script-workspace.png)

### 3D 导演台：场景布置与人物摆姿

布置角色、背景和道具，设置多个机位并查看构图预览；通过人物关节与姿态预设调整动作，拍摄结果可保存到画布。

![LinkNow 3D 导演台：双人对话场景、角色道具布置与相机机位预览](docs/images/linknow/3d-director-scene.png)

![LinkNow 3D 人物摆姿：角色关节调整、举手姿态与镜头构图预演](docs/images/linknow/3d-character-pose.png)

### 成片编辑台：多轨视频剪辑与字幕

将镜头素材编排到时间线，调整片段起止、转场与字幕，在合成预览中查看画面和文字的位置关系。

![LinkNow 成片编辑台：视频素材库、多轨时间线、镜头预览与片段属性](docs/images/linknow/multitrack-video-editor.png)

![LinkNow 视频字幕编辑：字幕轨道、字幕内容与湖畔镜头合成预览](docs/images/linknow/video-editor-captions.png)

### 画布图片编辑：图层与海报文字

在图片节点中打开图层编辑，将文字与图片组合，调整字号、颜色和位置，用于场景标注或短剧封面设计。

![LinkNow 画布图片图层编辑器：云海来信封面文字、图层列表与图片合成](docs/images/linknow/canvas-image-layer-editor.png)

> 截图为本地运行的真实界面，故事、对话与脚本为人工编排的演示内容；风景参考来自 Unsplash，视频素材由风景静帧制作，不代表 AI 模型生成质量或完整成片效果。摄影素材：[群山](https://images.unsplash.com/photo-1464822759023-fed622ff2c3b)、[湖畔](https://images.unsplash.com/photo-1470770841072-f978cf4d019e)、[森林](https://images.unsplash.com/photo-1441974231531-c6227db76b6e)。

---

## 核心功能

### 1. 智能文案改写
输入故事主题或大纲，AI自动改写成适合视频呈现的完整脚本。

**特点:**
- 支持多种文案风格（叙事、科普、情感等）
- 自定义提示词模板
- 多个AI模型可选（OpenAI、Claude等）
- 保存历史版本，支持对比

### 2. 自动分镜生成
根据改写后的文案，AI自动拆分场景，生成详细的分镜脚本。

**特点:**
- 智能场景划分
- 自动生成画面描述和旁白
- 为每个分镜生成专业的图片提示词
- 支持手动调整分镜顺序和内容
- 可设置每个镜头的时长

### 3. AI图片生成
基于分镜提示词，自动调用AI绘图服务生成高质量图片。

**特点:**
- 支持多个图片生成平台（Stable Diffusion、DALL-E、Midjourney等）
- 批量生成，实时显示进度
- 失败自动重试
- 图片预览和管理
- 支持修改提示词重新生成

### 4. 智能运镜规划
AI分析每个场景，自动生成合适的镜头运动方案。

**特点:**
- 多种运镜效果（推拉摇移、缩放、静态等）
- 根据场景内容智能匹配运镜类型
- 可自定义运镜参数（速度、强度等）
- 运镜效果预设库

### 5. 图片转视频
将静态图片和运镜参数结合，生成动态视频片段。

**特点:**
- 支持多个视频生成平台（Runway、Pika等）
- 自定义分辨率和帧率
- 批量生成，实时进度追踪
- 视频预览和播放
- 失败自动重试

### 6. 项目管理
完整的项目生命周期管理，让创作井井有条。

**特点:**
- 项目创建、编辑、删除
- 工作流状态实时追踪
- 支持暂停、恢复、重试
- 阶段回滚功能
- 项目导出（视频合成、字幕生成）
- 项目模板保存和复用

### 7. 提示词管理
灵活的提示词系统，让AI更懂你的需求。

**特点:**
- 创建和管理提示词集
- 支持模板变量（如主题、风格、长度等）
- 提示词版本管理
- 效果评估和优化建议
- 提示词测试和预览

### 8. 模型配置
统一管理所有AI服务，灵活切换。

**特点:**
- 支持多个AI服务商
- 每个阶段可配置多个模型
- 负载均衡（轮询、随机、权重、最少负载）
- API连接测试
- 使用量统计和成本分析
- 限流配置

---

## 工作流程

```
输入主题 → 文案改写 → 分镜生成 → 图片生成 → 运镜规划 → 视频生成 → 完成
   ↓          ↓          ↓          ↓          ↓          ↓
 实时进度显示，支持暂停、恢复、重试任意阶段
```

**全程自动化** - 一键启动，自动完成所有步骤
**实时反馈** - 实时显示生成进度
**灵活控制** - 每个阶段都可以手动调整和重新生成

---

## 技术特点

- **模块化架构** - 基于Pipeline责任链模式，易于扩展
- **异步处理** - Celery任务队列，不阻塞用户操作
- **实时通信** - 实时反馈进度
- **负载均衡** - 多模型智能调度，提高稳定性
- **容错机制** - 自动重试、故障转移、错误恢复
- **容器化部署** - Docker一键启动，环境隔离

---

## 适用场景

- 📱 **短视频创作** - 快速生成抖音、快手等平台的故事视频
- 📚 **知识科普** - 将文字内容转化为可视化视频
- 🎨 **创意展示** - 艺术创作、概念设计的视频化呈现
- 📖 **儿童故事** - 将童话故事转化为动画视频
- 🎬 **视频原型** - 快速制作视频脚本原型和分镜预览

---
## 场景灵感
- 娃听完上次编的故事死活不睡，我偷摸用了这个万能睡前故事库。

- 把孩子的涂鸦变成一本10页的绘本，当了妈才知道这个功能有多香。

- 我把我家猫写成了一部宫斗大剧，真的笑拥了。

- 5分钟生成一条画面绝美的微短剧，原来做导演从没那么简单过！

- 恋爱纪念日礼物我送了本我们自己的小说，效果炸了。

- 我把我的离谱梦境喂给AI，它给我生成了一本盗梦空间2.0。


## 许可证

本项目采用 [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) 许可证。

- ✅ 允许个人学习和非商业用途
- ✅ 允许修改和二次创作（需使用相同许可证）
- ❌ 禁止商业用途（需获得商业授权）

如需商业授权，请联系：408737515@qq.com

---

## 联系方式
<div>
<img  src="docs/images/wechat.png" width="250">  &nbsp;
</div>

- 视频号：小小方圆669

- 作者微信：charlesnowed （添加好友请备注 **AI Story**）

- [TG发布频道](https://t.me/+YwhET7N5a0E3M2E1)

- [TG交流群](https://t.me/+HHlaG6o3hYFjYjI1)

- 项目地址：https://github.com/xhongc/ai_story

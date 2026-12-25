"""
项目管理领域模型
遵循单一职责原则(SRP)
"""

import uuid
from django.db import models
from django.contrib.auth import get_user_model

User = get_user_model()


class Series(models.Model):
    """
    作品/系列聚合根
    职责: 管理顶层作品信息,组织多个分集项目
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField('作品名称', max_length=255)
    description = models.TextField('作品描述', blank=True)

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        verbose_name='创建者',
        related_name='series_projects'
    )

    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)

    class Meta:
        db_table = 'series'
        verbose_name = '作品'
        verbose_name_plural = '作品'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', '-created_at'], name='series_user_created_idx'),
        ]

    def __str__(self):
        return self.name


class ProjectDeleteProposal(models.Model):
    id = models.UUIDField(primary_key=True)
    actor = models.ForeignKey(User, on_delete=models.CASCADE)
    project_id = models.UUIDField()
    project_name = models.CharField(max_length=255)
    base_revision = models.CharField(max_length=64)
    status = models.CharField(max_length=12, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)


class ProjectDeleteReceipt(models.Model):
    actor = models.ForeignKey(User, on_delete=models.CASCADE)
    project_id = models.UUIDField()
    request_id = models.UUIDField()
    base_revision = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['actor', 'project_id', 'request_id'],
                                    name='unique_project_delete_request'),
        ]


class ProjectCreateReceipt(models.Model):
    actor = models.ForeignKey(User, on_delete=models.CASCADE)
    project = models.ForeignKey('Project', null=True, on_delete=models.SET_NULL)
    request_id = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    result = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['actor', 'request_id'], name='unique_project_create_request'),
        ]


class ProjectMetadataChange(models.Model):
    project = models.ForeignKey('Project', on_delete=models.CASCADE)
    request_id = models.CharField(max_length=100)
    fingerprint = models.CharField(max_length=64)
    source = models.CharField(max_length=10)
    before = models.JSONField()
    after = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['project', 'request_id'], name='unique_project_metadata_request'),
        ]


class Project(models.Model):
    """
    项目聚合根
    职责: 管理项目生命周期和基本信息
    """

    STATUS_CHOICES = [
        ('draft', '草稿'),
        ('queued', '等待中'),
        ('processing', '处理中'),
        ('completed', '已完成'),
        ('failed', '失败'),
        ('paused', '已暂停'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField('项目名称', max_length=255)
    description = models.TextField('项目描述', blank=True)

    series = models.ForeignKey(
        Series,
        on_delete=models.CASCADE,
        related_name='episodes',
        verbose_name='所属作品',
        null=True,
        blank=True
    )
    screenplay = models.ForeignKey(
        'scripts.Screenplay',
        on_delete=models.SET_NULL,
        related_name='projects',
        verbose_name='关联剧本',
        null=True,
        blank=True
    )
    episode_number = models.IntegerField('分集序号', null=True, blank=True)
    episode_title = models.CharField('分集标题', max_length=255, blank=True, default='')
    sort_order = models.IntegerField('排序值', default=0)

    # 业务字段
    original_topic = models.TextField('原始主题')
    status = models.CharField('状态', max_length=20, choices=STATUS_CHOICES, default='draft')
    storyboard_state_enforced = models.BooleanField(default=False)
    pause_requested_at = models.DateTimeField(null=True, blank=True, db_index=True)
    jianying_draft_path = models.CharField('剪映草稿路径', max_length=500, blank=True, default='')

    # 关联配置
    prompt_template_set = models.ForeignKey(
        'prompts.PromptTemplateSet',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name='提示词集',
        related_name='projects'
    )

    # 所有者
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        verbose_name='创建者',
        related_name='projects'
    )

    # 时间戳
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)
    completed_at = models.DateTimeField('完成时间', null=True, blank=True)

    class Meta:
        db_table = 'projects'
        verbose_name = '项目'
        verbose_name_plural = '项目'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'status', '-created_at'], name='projects_user_id_5d20b1_idx'),
            models.Index(fields=['series', 'sort_order', 'episode_number'], name='projects_series_sort_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['series', 'episode_number'],
                condition=models.Q(series__isnull=False, episode_number__isnull=False),
                name='uniq_series_episode_number',
            ),
        ]

    def __str__(self):
        return self.name


class ProjectStage(models.Model):
    """
    项目阶段
    职责: 追踪工作流各阶段状态
    """

    STAGE_TYPES = [
        ('rewrite', '剧本精修'),
        ('asset_extraction', '资产抽取'),
        ('storyboard', '分镜生成'),
        ('image_generation', '文生图'),
        ('multi_grid_image', '多宫格图片'),
        ('camera_movement', '运镜生成'),
        ('video_generation', '图生视频'),
        ('image_edit', '图片编辑'),
    ]

    STATUS_CHOICES = [
        ('pending', '待处理'),
        ('processing', '处理中'),
        ('completed', '已完成'),
        ('failed', '失败'),
        ('skipped', '已跳过'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name='stages',
        verbose_name='项目'
    )

    stage_type = models.CharField('阶段类型', max_length=20, choices=STAGE_TYPES)
    status = models.CharField('状态', max_length=20, choices=STATUS_CHOICES, default='pending')

    # 数据字段
    input_data = models.JSONField('输入数据', default=dict, blank=True)
    output_data = models.JSONField('输出数据', default=dict, blank=True)

    # 重试机制
    retry_count = models.IntegerField('重试次数', default=0)
    max_retries = models.IntegerField('最大重试次数', default=3)
    error_message = models.TextField('错误信息', blank=True)

    # 时间戳
    started_at = models.DateTimeField('开始时间', null=True, blank=True)
    completed_at = models.DateTimeField('完成时间', null=True, blank=True)
    created_at = models.DateTimeField('创建时间', auto_now_add=True)

    class Meta:
        db_table = 'project_stages'
        verbose_name = '项目阶段'
        verbose_name_plural = '项目阶段'
        unique_together = [('project', 'stage_type')]
        ordering = ['created_at']

    def __str__(self):
        return f'{self.project.name} - {self.get_stage_type_display()}'


class ProjectModelConfig(models.Model):
    """
    项目模型配置
    职责: 管理项目使用的AI模型配置
    """

    LOAD_BALANCE_STRATEGIES = [
        ('round_robin', '轮询'),
        ('random', '随机'),
        ('weighted', '权重随机'),
        ('least_loaded', '最少负载'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.OneToOneField(
        Project,
        on_delete=models.CASCADE,
        related_name='model_config',
        verbose_name='项目'
    )

    # 负载均衡策略
    load_balance_strategy = models.CharField(
        '负载均衡策略',
        max_length=20,
        choices=LOAD_BALANCE_STRATEGIES,
        default='weighted'
    )

    # 模型关联 - 使用ManyToMany支持多模型配置
    rewrite_providers = models.ManyToManyField(
        'models.ModelProvider',
        related_name='rewrite_configs',
        verbose_name='文案改写模型',
        blank=True
    )

    storyboard_providers = models.ManyToManyField(
        'models.ModelProvider',
        related_name='storyboard_configs',
        verbose_name='分镜生成模型',
        blank=True
    )

    image_providers = models.ManyToManyField(
        'models.ModelProvider',
        related_name='image_configs',
        verbose_name='文生图模型',
        blank=True
    )

    camera_providers = models.ManyToManyField(
        'models.ModelProvider',
        related_name='camera_configs',
        verbose_name='运镜生成模型',
        blank=True
    )

    video_providers = models.ManyToManyField(
        'models.ModelProvider',
        related_name='video_configs',
        verbose_name='图生视频模型',
        blank=True
    )

    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)

    class Meta:
        db_table = 'project_model_configs'
        verbose_name = '项目模型配置'
        verbose_name_plural = '项目模型配置'

    def __str__(self):
        return f'{self.project.name} - 模型配置'


class EpisodeTaskQueue(models.Model):
    """
    分集任务队列
    职责: 维护同一作品下分集任务的串行执行顺序
    """

    TASK_TYPE_CHOICES = [
        ('pipeline', '完整流程'),
        ('stage', '单阶段'),
    ]

    STATUS_CHOICES = [
        ('waiting', '等待中'),
        ('running', '执行中'),
        ('completed', '已完成'),
        ('failed', '失败'),
        ('cancelled', '已取消'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    series = models.ForeignKey(
        Series,
        on_delete=models.CASCADE,
        related_name='episode_tasks',
        verbose_name='所属作品'
    )
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name='queue_tasks',
        verbose_name='分集项目'
    )
    task_type = models.CharField('任务类型', max_length=20, choices=TASK_TYPE_CHOICES, default='pipeline')
    stage_name = models.CharField('阶段名称', max_length=32, blank=True, default='')
    status = models.CharField('队列状态', max_length=20, choices=STATUS_CHOICES, default='waiting')
    payload = models.JSONField('任务参数', default=dict, blank=True)
    celery_task_id = models.CharField('Celery任务ID', max_length=255, blank=True, default='')
    created_by = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='episode_task_queues',
        verbose_name='创建者'
    )
    started_at = models.DateTimeField('开始时间', null=True, blank=True)
    completed_at = models.DateTimeField('完成时间', null=True, blank=True)
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)

    class Meta:
        db_table = 'episode_task_queue'
        verbose_name = '分集任务队列'
        verbose_name_plural = '分集任务队列'
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['series', 'status', 'created_at'], name='episode_tas_series__18f8c7_idx'),
            models.Index(fields=['project', 'status', 'created_at'], name='episode_tas_project_7152ad_idx'),
            models.Index(fields=['celery_task_id'], name='episode_tas_celery__c73a3a_idx'),
        ]

    def __str__(self):
        return f'{self.series.name} - {self.project.name} - {self.get_status_display()}'


class ProjectAssetBindingChange(models.Model):
    project = models.ForeignKey(Project, on_delete=models.CASCADE)
    request_id = models.UUIDField()
    submitter_id = models.CharField(max_length=64, blank=True, null=True)
    fingerprint = models.CharField(max_length=64)
    result = models.JSONField()
    preview_context = models.JSONField(default=dict, blank=True)
    preview_check_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def belongs_to_submitter(self, user):
        owner = self.submitter_id or self.preview_context.get('user_id')
        return not owner or owner == str(user.pk)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['project', 'request_id'], name='unique_asset_binding_request'),
        ]


class ProjectAssetBinding(models.Model):
    """
    项目资产绑定
    职责: 管理项目在画布和模板中显式使用的资产集合
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name='asset_bindings',
        verbose_name='项目'
    )
    asset = models.ForeignKey(
        'prompts.GlobalVariable',
        on_delete=models.CASCADE,
        related_name='project_bindings',
        verbose_name='资产'
    )
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)

    class Meta:
        db_table = 'project_asset_bindings'
        verbose_name = '项目资产绑定'
        verbose_name_plural = '项目资产绑定'
        ordering = ['created_at']
        unique_together = [('project', 'asset')]
        indexes = [
            models.Index(fields=['project', 'created_at'], name='proj_asset_proj_created_idx'),
        ]

    def __str__(self):
        return f'{self.project.name} - {self.asset.key}'


class StoryboardStateChange(models.Model):
    """Receipts for edits to the authoritative storyboard domain rows."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='storyboard_changes')
    actor = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    request_id = models.CharField(max_length=100)
    fingerprint = models.CharField(max_length=64)
    base_revision = models.CharField(max_length=64)
    revision = models.CharField(max_length=64)
    source = models.CharField(max_length=20, default='ui')
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['project', 'actor', 'request_id'],
                                               name='unique_storyboard_state_request')]


class StoryboardEvent(models.Model):
    project = models.ForeignKey(Project, on_delete=models.CASCADE)
    change = models.OneToOneField(StoryboardStateChange, on_delete=models.CASCADE)

    class Meta:
        indexes = [models.Index(fields=['project', 'id'], name='story_event_cursor_idx')]


class ProductionRecord(models.Model):
    """Immutable brief revisions, approvals, assessments and delivery receipts."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='production_records')
    actor = models.ForeignKey(User, on_delete=models.PROTECT)
    kind = models.CharField(max_length=24)
    request_id = models.CharField(max_length=100)
    fingerprint = models.CharField(max_length=64)
    data = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']
        constraints = [models.UniqueConstraint(fields=['project', 'actor', 'request_id'],
                                               name='unique_production_request')]
        indexes = [models.Index(fields=['project', 'kind', 'created_at'], name='production_kind_created')]

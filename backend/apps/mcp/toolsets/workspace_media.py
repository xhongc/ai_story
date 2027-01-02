"""Media generation tools restricted to the invoking comic workspace."""
from apps.agent.services.generation import generation_status, submit_generation


COMMON_PROPERTIES = {
    'session_token': {'type': 'string', 'description': '本轮系统上下文提供的 media_session_token，不展示给用户。'},
    'request_id': {'type': 'string', 'description': '一次生成的唯一标识，如 shot-001-image-v1；同一任务重试使用相同标识以免重复生成。'},
    'output_name': {'type': 'string', 'minLength': 1, 'maxLength': 40,
                    'description': '生成文件的简短描述名，约 10 个汉字，使用角色、场景或动作命名，例如 林夏雨夜公交首帧；不含目录或扩展名。'},
    'prompt': {'type': 'string', 'maxLength': 20000},
    'reference_paths': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 4,
                        'description': '当前工作区真实图片相对路径，不接受 URL 或其他会话路径。'},
    'aspect_ratio': {'type': 'string', 'enum': ['1:1', '3:4', '4:3', '9:16', '16:9'], 'default': '9:16'},
    'storyboard': {'type': 'object', 'additionalProperties': False, 'required': ['id', 'base_revision'],
                   'properties': {'id': {'type': 'string'}, 'base_revision': {'type': 'string'}},
                   'description': '可选的当前项目分镜引用；固定生成输入版本，不能凭序号推断 ID。'},
}


TOOL_DEFINITIONS = [
    {
        'name': 'workspace.generate_image',
        'description': '用当前漫剧会话所选文生图模型异步生成一张图，可传角色/场景参考图。返回 job_id；用 workspace.generation_status 查询，成功后返回已保存的工件路径。',
        'inputSchema': {
            'type': 'object', 'required': ['session_token', 'request_id', 'prompt'],
            'additionalProperties': False,
            'properties': {**COMMON_PROPERTIES, 'resolution': {'type': 'string', 'enum': ['1k', '2k', '4k'], 'default': '2k'}},
        },
        'handler': lambda arguments: submit_generation(arguments, 'text2image'),
    },
    {
        'name': 'workspace.generate_video',
        'description': '用当前漫剧会话所选图生视频模型异步生成一个镜头；reference_paths 必须为一张已有首帧。音轨默认值以当前模型能力为准。返回 job_id，成功后保存到工件区。',
        'inputSchema': {
            'type': 'object', 'required': ['session_token', 'request_id', 'prompt', 'reference_paths'],
            'additionalProperties': False,
            'properties': {**COMMON_PROPERTIES,
                           'reference_paths': {**COMMON_PROPERTIES['reference_paths'], 'minItems': 1, 'maxItems': 1},
                           'duration_seconds': {'type': 'integer', 'minimum': 1, 'maximum': 45, 'default': 5, 'description': '必须符合当前 video_model_capabilities 的时长范围；秘塔 H3 的 2K 最长 15 秒。'},
                           'resolution': {'type': 'string', 'enum': ['480p', '720p', '768P', '1080p', '2K', '4K', '4k'], 'description': '以当前 video_model_capabilities.resolutions 为准；秘塔 H3 不支持 720p，支持 480p、768P、1080p、2K。省略时使用当前模型默认值。'}},
        },
        'handler': lambda arguments: submit_generation(arguments, 'image2video'),
    },
    {
        'name': 'workspace.generation_status',
        'description': '查询当前会话的媒体任务。queued/running 时继续等待，不要重新生成；unknown 表示供应商结果未知，须查询或对账，不能重发；succeeded 返回工件相对路径；failed/cancelled 时停止，依据 error 中的原因和建议说明并附 job_id。不要声称有未返回的工件，不要自动重试付费生成。查询连接失败不代表生成失败。',
        'inputSchema': {'type': 'object', 'required': ['session_token', 'job_id'], 'additionalProperties': False,
                        'properties': {'session_token': COMMON_PROPERTIES['session_token'], 'job_id': {'type': 'string'}}},
        'handler': generation_status,
    },
]

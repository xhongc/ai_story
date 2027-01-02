"""
开发环境配置
"""

from .base import *  # noqa: F403

CELERY_ALWAYS_EAGER = False
CELERY_TASK_ALWAYS_EAGER = False

DEBUG = True
ALLOWED_HOSTS = ['*']

# CORS配置 - 开发环境允许所有源
CORS_ALLOW_ALL_ORIGINS = True

# 数据库 - 开发环境使用SQLite
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': os.getenv('SQLITE_DB_PATH', str(BASE_DIR / 'data' / 'ai_story.db')),  # noqa: F405
    }
}

# 仅开发环境使用的本地默认凭据；生产环境不会加载本文件。
AGENT_SERVER_PASSWORD = os.getenv('AGENT_SERVER_PASSWORD', 'test').strip()
MCP_ACCESS_TOKEN = os.getenv('MCP_ACCESS_TOKEN', 'test').strip()
LINKNOW_REGISTRATION_INVITE_CODE = os.getenv('LINKNOW_REGISTRATION_INVITE_CODE', 'charles').strip()

# 日志配置
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'DEBUG',
    },
}

JIANYING_DRAFT_FOLDER = os.getenv('JIANYING_DRAFT_FOLDER') or os.path.expanduser('~/Documents/JianyingPro Drafts')

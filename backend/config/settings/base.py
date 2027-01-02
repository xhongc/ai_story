"""
Django基础配置
遵循SOLID原则,使用分层设置
"""

import os
from datetime import date, timedelta
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

# 项目根目录
BASE_DIR = Path(__file__).resolve().parent.parent.parent
load_dotenv(BASE_DIR.parent / '.env', override=False)

# 安全配置
SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', 'django-insecure-dev-key-change-in-production')
DEBUG = True
ALLOWED_HOSTS = []

# 应用定义
INSTALLED_APPS = [

    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    # 第三方应用
    'rest_framework',
    'rest_framework_simplejwt',
    'rest_framework_simplejwt.token_blacklist',
    'corsheaders',
    'django_celery_beat',

    # 本地应用
    'apps.projects',
    'apps.video_analysis',
    'apps.prompts',
    'apps.models',
    'apps.content',
    'apps.users',
    'apps.mock_api',
    'apps.agent',
    'apps.mcp',
    'apps.ai_proxy',
    'apps.scripts',
    'apps.workflows',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'apps.workflows.middleware.WorkflowGZipMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

def build_database_config(require_mysql=False):
    mysql_db_name = (os.getenv('MYSQL_DB_NAME') or '').strip()
    mysql_password = os.getenv('MYSQL_PASSWORD') or ''
    mysql_host = (os.getenv('MYSQL_HOST') or '').strip()

    if mysql_db_name and mysql_password and mysql_host:
        return {
            'default': {
                'ENGINE': 'django.db.backends.mysql',
                'NAME': mysql_db_name,
                'USER': os.getenv('MYSQL_USER', 'root'),
                'PASSWORD': mysql_password,
                'HOST': mysql_host,
                'PORT': int(os.getenv('MYSQL_PORT', '3306')),
                'OPTIONS': {
                    'charset': 'utf8mb4',
                },
            }
        }

    if require_mysql:
        missing = [name for name, value in (
            ('MYSQL_DB_NAME', mysql_db_name),
            ('MYSQL_PASSWORD', mysql_password),
            ('MYSQL_HOST', mysql_host),
        ) if not value]
        raise ImproperlyConfigured(
            'Production requires MySQL. Missing environment variables: ' + ', '.join(missing)
        )

    return {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': os.getenv('SQLITE_DB_PATH', str(BASE_DIR / 'data' / 'ai_story.db')),
        }
    }

# 数据库配置
DATABASES = build_database_config()

# 密码验证
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# 国际化
LANGUAGE_CODE = 'zh-hans'
TIME_ZONE = 'Asia/Shanghai'
USE_I18N = True
USE_TZ = True

# 静态文件
STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

# 媒体文件
MEDIA_URL = 'media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Private files: never serve this directory through MEDIA_URL or STORAGE_URL.
VIDEO_ANALYSIS_ROOT = os.getenv('VIDEO_ANALYSIS_ROOT', str(BASE_DIR / 'data' / 'private_video_analysis'))
VIDEO_ANALYSIS_MAX_BYTES = 500 * 1024 * 1024
VIDEO_ANALYSIS_MAX_SECONDS = 180
VIDEO_ANALYSIS_MAX_SHOTS = 120

# Storage文件 (用于存储生成的图片、视频等)
STORAGE_URL = 'storage/'
STORAGE_ROOT = BASE_DIR.parent / 'storage'  # 仓库根目录的storage文件夹

# 默认主键字段
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# REST Framework配置
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework_simplejwt.authentication.JWTAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 20,
    'DEFAULT_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
    ],
}

# Redis配置 - 使用不同的数据库避免冲突
REDIS_HOST = os.getenv('REDIS_HOST', 'localhost')
MEDIA_FFPROBE_EXECUTABLE = os.getenv('MEDIA_FFPROBE_EXECUTABLE', '')
MEDIA_FFMPEG_EXECUTABLE = os.getenv('MEDIA_FFMPEG_EXECUTABLE', '')
MEDIA_WHISPER_EXECUTABLE = os.getenv('MEDIA_WHISPER_EXECUTABLE', '')
MEDIA_WHISPER_MODEL = os.getenv('MEDIA_WHISPER_MODEL', '')
AGENT_MAX_MEDIA_JOBS_PER_RUN = max(1, int(os.getenv('AGENT_MAX_MEDIA_JOBS_PER_RUN', '20')))
AGENT_WORKSPACE_MEDIA_QUEUE = os.getenv('AGENT_WORKSPACE_MEDIA_QUEUE', '').strip()
AGENT_WORKSPACE_MEDIA_BUDGET = os.getenv('AGENT_WORKSPACE_MEDIA_BUDGET', '').strip()
WORKFLOW_IMAGE_BATCH_BUDGET = os.getenv('WORKFLOW_IMAGE_BATCH_BUDGET', '').strip()
DIRECTOR_CAPTURE_SCRIPT = os.getenv('DIRECTOR_CAPTURE_SCRIPT', '').strip()
COMPOSITION_RENDER_SCRIPT = os.getenv('COMPOSITION_RENDER_SCRIPT', '').strip()
WORKFLOW_NODE_EXECUTION_BUDGET = os.getenv('WORKFLOW_NODE_EXECUTION_BUDGET', '').strip()
MODEL_CONNECTION_TEST_BUDGET = os.getenv('MODEL_CONNECTION_TEST_BUDGET', '').strip()
AGENT_CANVAS_BACKGROUND = os.getenv('AGENT_CANVAS_BACKGROUND', '0') == '1'
AGENT_CANVAS_MAX_ACTIVE_PER_USER = max(1, int(os.getenv('AGENT_CANVAS_MAX_ACTIVE_PER_USER', '4')))
REDIS_PORT = int(os.getenv('REDIS_PORT', 6379))

# Celery配置
BROKER_URL = f'redis://{REDIS_HOST}:{REDIS_PORT}/0'  # 数据库0: Celery任务队列
CELERY_BROKER_URL = f'redis://{REDIS_HOST}:{REDIS_PORT}/0'  # 数据库0: Celery任务队列
CELERY_RESULT_BACKEND = f'redis://{REDIS_HOST}:{REDIS_PORT}/1'  # 数据库1: Celery结果存储
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERYBEAT_SCHEDULE = {
    'recover-project-pauses': {
        'task': 'apps.projects.tasks.recover_project_pauses',
        'schedule': 30.0,
    },
    'recover-composition-renders': {
        'task': 'apps.workflows.tasks.recover_composition_renders',
        'schedule': 60.0,
    },
    'recover-director-captures': {
        'task': 'apps.workflows.tasks.recover_director_captures',
        'schedule': 60.0,
    },
    'reconcile-workspace-media': {
        'task': 'apps.agent.tasks.reconcile_workspace_media',
        'schedule': 60.0,
    },
    'reconcile-asset-previews': {
        'task': 'apps.projects.tasks.reconcile_asset_previews',
        'schedule': 60.0,
        'options': {'expires': 60},
    },
    'expire-canvas-agent-runs': {
        'task': 'apps.agent.tasks.expire_canvas_agent_runs',
        'schedule': 30.0,
    },
    'workflow-pending-dispatch': {
        'task': 'apps.workflows.tasks.dispatch_pending_workflow_nodes',
        'schedule': 10.0,
    },
}
CELERY_RESULT_SERIALIZER = 'json'
AGENT_EVENT_PRUNE_ENABLED = os.getenv('AGENT_EVENT_PRUNE_ENABLED', '0') == '1'
if AGENT_EVENT_PRUNE_ENABLED:
    CELERYBEAT_SCHEDULE['prune-canvas-agent-events'] = {
        'task': 'apps.agent.tasks.prune_canvas_agent_events',
        'schedule': 86400.0,
        'options': {'expires': 3600},
    }
CELERY_TIMEZONE = TIME_ZONE
CELERY_BROKER_VISIBILITY_TIMEOUT = int(os.getenv('CELERY_BROKER_VISIBILITY_TIMEOUT', 3600 * 3))  # 3小时，需大于最长任务执行时间

# Redis Pub/Sub配置 (用于实时流式推送)
REDIS_PUBSUB_URL = os.getenv('REDIS_PUBSUB_URL', f'redis://{REDIS_HOST}:{REDIS_PORT}/2')  # 数据库2: Pub/Sub专用

# CORS配置
CORS_ALLOW_ALL_ORIGINS = False
CORS_ALLOWED_ORIGINS = [
    "http://127.0.0.1:3000",
    "http://localhost:3000",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
]

# Both services must mount these files; container mount paths may differ.
AGENT_WORKSPACE_ROOT = Path(os.getenv('AGENT_WORKSPACE_ROOT', str(BASE_DIR / 'data' / 'agent_workspaces')))
AGENT_RUNTIME_WORKSPACE_ROOT = os.getenv('AGENT_RUNTIME_WORKSPACE_ROOT', str(AGENT_WORKSPACE_ROOT))

AGENT_SERVER_BASE_URL = os.getenv('AGENT_SERVER_BASE_URL', 'http://127.0.0.1:9002').strip()
AGENT_SERVER_USERNAME = os.getenv('AGENT_SERVER_USERNAME', 'opencode').strip()
AGENT_SERVER_PASSWORD = os.getenv('AGENT_SERVER_PASSWORD', '').strip()
AGENT_SERVER_WORKSPACE_PATH = os.getenv('AGENT_SERVER_WORKSPACE_PATH', '/home/opencode/app').strip()
AGENT_RUNTIME_MOUNT_WORKSPACES = os.getenv('AGENT_RUNTIME_MOUNT_WORKSPACES', '0') == '1'
MCP_ACCESS_TOKEN = os.getenv('MCP_ACCESS_TOKEN', '').strip()
MCP_ENABLE_LEGACY_UNSCOPED_TOOLS = os.getenv('MCP_ENABLE_LEGACY_UNSCOPED_TOOLS', '0') == '1'
LINKNOW_REGISTRATION_INVITE_CODE = os.getenv('LINKNOW_REGISTRATION_INVITE_CODE', '').strip()
AGENT_COMIC_PROMPT_FILE = os.getenv('AGENT_COMIC_PROMPT_FILE', str(BASE_DIR.parent.parent / 'ai_story_agent' / 'prompts' / 'comic_director.md'))

AGENT_COMIC_SKILL_FILE = os.getenv('AGENT_COMIC_SKILL_FILE', str(BASE_DIR.parent.parent / 'ai_story_agent' / '.opencode' / 'skills' / 'comic-production' / 'SKILL.md'))
AGENT_MCP_SERVER_URL = os.getenv('AGENT_MCP_SERVER_URL', 'http://host.docker.internal:8010/mcp/').strip()

AGENT_MODEL_PROVIDER_ID = os.getenv('AGENT_MODEL_PROVIDER_ID', 'opencode').strip()
AGENT_MODEL_ID = os.getenv('AGENT_MODEL_ID', 'big-pickle').strip()
AGENT_MODEL_VARIANT = os.getenv('AGENT_MODEL_VARIANT', '').strip()
AGENT_REMOTE_AGENT_NAME = os.getenv('AGENT_REMOTE_AGENT_NAME', 'build').strip()
AGENT_SHOW_FREE_MODELS = os.getenv('AGENT_SHOW_FREE_MODELS', 'false').strip()
OPENCODE_CONFIG_FILE = os.getenv('OPENCODE_CONFIG_FILE', str(Path.home() / '.config' / 'opencode' / 'opencode.json')).strip()
OPENCODE_MANAGED_PROVIDER_PREFIX = os.getenv('OPENCODE_MANAGED_PROVIDER_PREFIX', 'ai_story').strip()
OPENCODE_DEFAULT_PROVIDER_NPM = os.getenv('OPENCODE_DEFAULT_PROVIDER_NPM', '@ai-sdk/openai-compatible').strip()

# JWT配置
SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(hours=8),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'UPDATE_LAST_LOGIN': True,

    'ALGORITHM': 'HS256',
    'SIGNING_KEY': SECRET_KEY,
    'VERIFYING_KEY': None,
    'AUDIENCE': None,
    'ISSUER': None,

    'AUTH_HEADER_TYPES': ('Bearer',),
    'AUTH_HEADER_NAME': 'HTTP_AUTHORIZATION',
    'USER_ID_FIELD': 'id',
    'USER_ID_CLAIM': 'user_id',

    'AUTH_TOKEN_CLASSES': ('rest_framework_simplejwt.tokens.AccessToken',),
    'TOKEN_TYPE_CLAIM': 'token_type',

    'JTI_CLAIM': 'jti',
}

# 缓存配置
CACHES = {
    'default': {
        'BACKEND': 'django_redis.cache.RedisCache',
        'LOCATION': f'redis://{REDIS_HOST}:{REDIS_PORT}/4',  # 数据库4: Django缓存
        'OPTIONS': {
            'CLIENT_CLASS': 'django_redis.client.DefaultClient',
        }
    }
}

# Small MCP discovery prefix by default; set false for the legacy full tool listing.
AGENT_MCP_DISCOVERY_ENABLED = os.getenv('AGENT_MCP_DISCOVERY_ENABLED', 'true').lower() == 'true'


def parse_service_cutoff_date(raw):
    value = (raw or '').strip()
    if not value:
        return date(2027, 12, 30)
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ImproperlyConfigured('SERVICE_CUTOFF_DATE must use YYYY-MM-DD format') from exc


# Business cutoff for limited services (agent/mcp/workflows). Override with
# SERVICE_CUTOFF_DATE in the deployment environment; see .env.example.
SERVICE_CUTOFF_DATE = parse_service_cutoff_date(os.getenv('SERVICE_CUTOFF_DATE', '2027-12-30'))

"""
生产环境配置

Fail-fast: 关键安全/数据库配置缺失时拒绝启动，避免带默认凭据上线。
"""

import os

from django.core.exceptions import ImproperlyConfigured

from .base import *  # noqa: F403

DEBUG = False

_INSECURE_PLACEHOLDERS = {
    '',
    'your-secret-key-here',
    'django-insecure-dev-key-change-in-production',
    'change-me',
}


def _require_env(name):
    value = (os.getenv(name) or '').strip()
    if value in _INSECURE_PLACEHOLDERS:
        raise ImproperlyConfigured(
            f'{name} must be set to a non-placeholder value when using config.settings.production'
        )
    return value


def _split_env_list(name):
    return [item.strip() for item in (os.getenv(name) or '').split(',') if item.strip()]


SECRET_KEY = _require_env('DJANGO_SECRET_KEY')
SIMPLE_JWT = {**SIMPLE_JWT, 'SIGNING_KEY': SECRET_KEY}  # noqa: F405

ALLOWED_HOSTS = _split_env_list('ALLOWED_HOSTS')
if not ALLOWED_HOSTS:
    raise ImproperlyConfigured('ALLOWED_HOSTS must be a comma-separated list of hostnames in production')

# CORS: 默认关闭，显式配置白名单/开关
CORS_ALLOW_ALL_ORIGINS = os.getenv('CORS_ALLOW_ALL_ORIGINS', 'false').strip().lower() == 'true'
CORS_ALLOWED_ORIGINS = _split_env_list('CORS_ALLOWED_ORIGINS')
if not CORS_ALLOW_ALL_ORIGINS and not CORS_ALLOWED_ORIGINS:
    raise ImproperlyConfigured(
        'Set CORS_ALLOWED_ORIGINS (comma-separated) or explicitly set CORS_ALLOW_ALL_ORIGINS=true'
    )

# 数据库 - 生产环境强制 MySQL，缺失配置不再静默回退 SQLite
DATABASES = build_database_config(require_mysql=True)  # noqa: F405

# 日志配置：支持 LOG_LEVEL 环境变量，输出统一走 logging
LOG_LEVEL = os.getenv('LOG_LEVEL', 'INFO').upper()
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'standard': {
            'format': '%(asctime)s %(levelname)s [%(name)s] %(message)s',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'standard',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': LOG_LEVEL,
    },
    'loggers': {
        'django.request': {
            'handlers': ['console'],
            'level': 'WARNING',
            'propagate': False,
        },
        'celery': {
            'handlers': ['console'],
            'level': LOG_LEVEL,
            'propagate': False,
        },
    },
}

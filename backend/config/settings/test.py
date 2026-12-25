"""Isolated local tests; never use production storage or a shared Redis database.

Use production-type database settings explicitly for multi-connection lock tests.
LocMemCache tests functional cache semantics, not Redis streams or worker recovery.
"""
from .development import *  # noqa: F403

CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
CELERY_TASK_ALWAYS_EAGER = True
EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
LOGGING = {'version': 1, 'disable_existing_loggers': False,
           'handlers': {'console': {'class': 'logging.StreamHandler'}},
           'root': {'handlers': ['console'], 'level': 'WARNING'}}

# Durable event semantics are tested without contacting a shared Redis instance.
AGENT_MEDIA_EVENT_PUSH_ENABLED = False

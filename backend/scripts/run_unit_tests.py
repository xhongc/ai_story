"""Run all backend unit tests with disposable SQLite, cache and file storage.

Usage (backend directory):
    uv run python scripts/run_unit_tests.py
    uv run --with coverage python -m coverage run scripts/run_unit_tests.py

Production database row-lock checks live in integration_tests and run separately.
"""
import os
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings.development')


def main():
    # Test labels like 'apps' and 'core' resolve relative to the backend directory,
    # so make the script independent of the caller's working directory.
    os.chdir(BACKEND)

    from django.conf import settings

    with tempfile.TemporaryDirectory(prefix='ai-story-unit-') as directory:
        root = Path(directory)
        settings.DATABASES = {'default': {
            'ENGINE': 'django.db.backends.sqlite3', 'NAME': str(root / 'unit.sqlite3'),
        }}
        settings.CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
        settings.CELERY_BROKER_URL = 'memory://'
        settings.CELERY_RESULT_BACKEND = 'cache+memory://'
        settings.CELERY_TASK_STORE_EAGER_RESULT = True
        settings.PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
        settings.MEDIA_ROOT = root / 'media'
        settings.STORAGE_ROOT = root / 'storage'
        settings.AGENT_WORKSPACE_ROOT = root / 'workspaces'
        settings.AGENT_RUNTIME_WORKSPACE_ROOT = str(settings.AGENT_WORKSPACE_ROOT)
        # Unit tests must not become time bombs on the business service cutoff date.
        from datetime import date
        settings.SERVICE_CUTOFF_DATE = date(2099, 12, 31)
        settings.LOGGING = {
            'version': 1, 'disable_existing_loggers': False,
            'handlers': {'console': {'class': 'logging.StreamHandler'}},
            'root': {'handlers': ['console'], 'level': 'CRITICAL'},
            'loggers': {'django.request': {
                'handlers': ['console'], 'level': 'CRITICAL', 'propagate': False,
            }},
        }
        import django
        django.setup()
        from config.celery_app import app
        app.conf.update(broker_url='memory://', result_backend='cache+memory://',
                        task_store_eager_result=True)
        from django.core.management import call_command
        call_command('test', *(sys.argv[1:] or ['apps', 'core']), interactive=False, verbosity=1)


if __name__ == '__main__':
    main()

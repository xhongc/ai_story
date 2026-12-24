"""Opt-in isolated MySQL/MariaDB lock tests; requires an explicit test socket."""
import os
from django.core.exceptions import ImproperlyConfigured
from .test import *  # noqa: F403

socket_path = os.environ.get('TEST_MYSQL_SOCKET')
if not socket_path:
    raise ImproperlyConfigured('TEST_MYSQL_SOCKET must point to an isolated test server')
DATABASES = {'default': {'ENGINE': 'django.db.backends.mysql', 'NAME': 'ai_story_acceptance',
    'USER': 'root', 'HOST': 'localhost',
    'OPTIONS': {'unix_socket': socket_path, 'charset': 'utf8mb4'},
    'TEST': {'NAME': 'test_ai_story_acceptance'}}}

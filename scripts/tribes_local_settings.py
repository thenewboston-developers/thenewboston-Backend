"""Credential-free settings for the disposable Tribes rehearsal cluster.

Load only through scripts/tribes-local, which removes inherited credentials.
No application local settings, external broker, storage or payment keys are used.
"""

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'tribes_rehearsal',
        'USER': 'tribes_local',
        'PASSWORD': '',
        'HOST': '/tmp/tribes-504-local',
        'PORT': '55404',
        'ATOMIC_REQUESTS': True,
        'TEST': {'NAME': 'test_tribes_rehearsal'},
    }
}
SECRET_KEY = 'disposable-tribes-local-validation-only'
ENV_NAME = 'tribes-disposable-local'
IS_DEPLOYED = False
ACCOUNT_NUMBER = None
SIGNING_KEY = None
AWS_ACCESS_KEY_ID = ''
AWS_SECRET_ACCESS_KEY = ''
AWS_STORAGE_BUCKET_NAME = ''
SENTRY_DSN = None
POSTHOG_ENABLED = False
POSTHOG_API_KEY = ''
POSTHOG_HOST = ''
CELERY_BROKER_URL = 'memory://'
CELERY_RESULT_BACKEND = 'cache+memory://'
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True
CHANNEL_LAYERS = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}
EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}
CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
MEDIA_ROOT = '/tmp/tribes-504-local/media'
STATIC_ROOT = '/tmp/tribes-504-local/static'

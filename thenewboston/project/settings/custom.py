"""
Settings specific to this application only (no Django or third party settings)
"""

IN_DOCKER = False

# TODO(dmu) MEDIUM: Do we need both `ACCOUNT_NUMBER` and `SIGNING_KEY`.
#                   Can't we derive `ACCOUNT_NUMBER` from `SIGNING_KEY`?
ACCOUNT_NUMBER = None
SIGNING_KEY = None

ENV_NAME = 'unknown'

SENTRY_EVENT_LEVEL = 'WARNING'
SENTRY_DSN = None
SENTRY_TRACES_SAMPLE_RATE = 0.1

POSTHOG_ENABLED = False
POSTHOG_API_KEY = ''
POSTHOG_HOST = ''

LOGGING_MIDDLEWARE_SKIPPED_REQUEST_MEDIA_TYPES = ('multipart/form-data',)
LOGGING_MIDDLEWARE_SKIPPED_RESPONSE_MEDIA_TYPES = ('text/html', 'text/javascript')

ORDER_PROCESSING_REDIS_URL = 'redis://localhost:6379'
ORDER_PROCESSING_CHANNEL_NAME = 'order_processing'
ORDER_PROCESSING_CHANNEL_GET_MESSAGE_TIMEOUT_SECONDS = 10  # None is an option for infinite timeout
ONE_TRADE_PER_ITERATION = False

# Private user streams require that user's REST access token. A temporary false override accepts legacy clients
# and logs connections that would be rejected; use it only for the coordinated rollout/rollback in DEPLOY.md.
ENFORCE_WEBSOCKET_AUTHENTICATION = True

# Set to false to stop new bounties from being published (funded). Everything else keeps working, so bounties funded
# before keep their path to payment, refund, expiry and dispute resolution.
MARKETPLACE_PUBLISHING_ENABLED = True

# Misc
DEFAULT_CURRENCY_TICKER = 'TNB'
IS_DEPLOYED = False
LOG_DATABASE_QUERIES = False

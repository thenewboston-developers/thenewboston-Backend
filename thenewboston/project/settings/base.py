from corsheaders.defaults import default_headers

DEBUG = False
SECRET_KEY = NotImplemented

ALLOWED_HOSTS: list[str] = ['*']
CORS_ALLOW_ALL_ORIGINS = True
CORS_ALLOW_HEADERS = (
    *default_headers,
    'sentry-trace',
    'baggage',
    'x-guest-token',
    'x-posthog-distinct-id',
    'x-posthog-session-id',
    'x-posthog-opt-out',
    'x-posthog-internal-traffic',
    'x-posthog-game',
    'x-posthog-game-source',
    'x-posthog-game-match-id',
    'x-posthog-reward-offer-seen',
    'x-posthog-reward-signup-clicked',
)
CSRF_TRUSTED_ORIGINS: list[str] = []

INTERNAL_IPS = ['127.0.0.1']

APPEND_SLASH = False

INSTALLED_APPS = [
    'daphne',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    # Third party
    'corsheaders',
    'rest_framework',
    'rest_framework_simplejwt',
    'django_filters',
    'storages',
    # Apps
    'thenewboston.authentication.apps.AuthenticationConfig',
    'thenewboston.backgammon.apps.BackgammonConfig',
    'thenewboston.battleship.apps.BattleshipConfig',
    'thenewboston.blackjack.apps.BlackjackConfig',
    'thenewboston.casino.apps.CasinoConfig',
    'thenewboston.chat_rooms.apps.ChatRoomsConfig',
    'thenewboston.checkers.apps.CheckersConfig',
    'thenewboston.chess.apps.ChessConfig',
    'thenewboston.cometline.apps.CometlineConfig',
    'thenewboston.connect_five.apps.ConnectFiveConfig',
    'thenewboston.currencies.apps.CurrenciesConfig',
    'thenewboston.direct_messages.apps.DirectMessagesConfig',
    'thenewboston.dots_and_boxes.apps.DotsAndBoxesConfig',
    'thenewboston.exchange.apps.ExchangeConfig',
    'thenewboston.general.apps.GeneralConfig',
    'thenewboston.game_hub',
    'thenewboston.game_rewards.apps.GameRewardsConfig',
    'thenewboston.hearthfront.apps.HearthfrontConfig',
    'thenewboston.hex.apps.HexConfig',
    'thenewboston.invitations.apps.InvitationsConfig',
    'thenewboston.let_it_ride.apps.LetItRideConfig',
    'thenewboston.mancala.apps.MancalaConfig',
    'thenewboston.notifications.apps.NotificationsConfig',
    'thenewboston.plinko.apps.PlinkoConfig',
    'thenewboston.product_analytics.apps.ProductAnalyticsConfig',
    'thenewboston.reversi.apps.ReversiConfig',
    'thenewboston.roulette.apps.RouletteConfig',
    'thenewboston.saved_items.apps.SavedItemsConfig',
    'thenewboston.slots.apps.SlotsConfig',
    'thenewboston.social.apps.SocialConfig',
    'thenewboston.startrail',
    'thenewboston.texas_holdem',
    'thenewboston.tribes.apps.TribesConfig',
    'thenewboston.users.apps.UsersConfig',
    'thenewboston.video_poker.apps.VideoPokerConfig',
    'thenewboston.wallets.apps.WalletsConfig',
    'thenewboston.web',
]

# MIDDLEWARE is list because we need to insert a middleware in `post.py`
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.middleware.gzip.GZipMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'thenewboston.product_analytics.context.AnalyticsContextMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'thenewboston.project.urls'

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

ASGI_APPLICATION = 'thenewboston.project.asgi.application'
WSGI_APPLICATION = 'thenewboston.project.wsgi.application'

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'thenewboston',
        'USER': 'thenewboston',
        'PASSWORD': 'thenewboston',
        'HOST': 'localhost',
        'PORT': '5432',
        'ATOMIC_REQUESTS': True,
        'CONN_MAX_AGE': 0,
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

AUTH_USER_MODEL = 'users.User'

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'  # type: ignore # noqa: F821

STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'  # type: ignore # noqa: F821

DATA_UPLOAD_MAX_MEMORY_SIZE = 10485760  # 10MB
FILE_UPLOAD_MAX_MEMORY_SIZE = 10485760  # 10MB

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

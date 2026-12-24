import os

from celery import Celery

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'thenewboston.project.settings')

app = Celery(
    'thenewboston.project',
    include=[
        'thenewboston.backgammon.tasks',
        'thenewboston.battleship.tasks',
        'thenewboston.blackjack.tasks',
        'thenewboston.casino.tasks',
        'thenewboston.chat_rooms.tasks',
        'thenewboston.checkers.tasks',
        'thenewboston.chess.tasks',
        'thenewboston.connect_five.tasks',
        'thenewboston.dots_and_boxes.tasks',
        'thenewboston.exchange.tasks',
        'thenewboston.game_hub.tasks',
        'thenewboston.general.tasks',
        'thenewboston.hearthfront.tasks',
        'thenewboston.hex.tasks',
        'thenewboston.let_it_ride.tasks',
        'thenewboston.mancala.tasks',
        'thenewboston.product_analytics.tasks',
        'thenewboston.reversi.tasks',
        'thenewboston.social.tasks',
        'thenewboston.texas_holdem.tasks',
        'thenewboston.tribes.tasks',
        'thenewboston.users.tasks',
        'thenewboston.video_poker.tasks',
    ],
)
app.config_from_object('django.conf:settings', namespace='CELERY')

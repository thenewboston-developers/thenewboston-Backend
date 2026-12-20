from django.apps import AppConfig


class ChatRoomsConfig(AppConfig):
    name = 'thenewboston.chat_rooms'

    def ready(self):
        from .signals import connect_signals

        connect_signals()

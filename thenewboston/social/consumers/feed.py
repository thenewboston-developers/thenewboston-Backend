from asgiref.sync import async_to_sync
from channels.generic.websocket import JsonWebsocketConsumer
from channels.layers import get_channel_layer


class FeedConsumer(JsonWebsocketConsumer):
    """
    Streams what happens to the posts of the home feed. Anyone can read those posts, so anyone can connect. A message
    must therefore never hold something that only one viewer may know, such as whether they liked the post.
    """

    GROUP_NAME = 'feed'

    def connect(self):
        self.accept()
        async_to_sync(get_channel_layer().group_add)(self.GROUP_NAME, self.channel_name)

    def disconnect(self, close_code):
        async_to_sync(get_channel_layer().group_discard)(self.GROUP_NAME, self.channel_name)

    def feed_message(self, event):
        self.send_json(event['message'])

    def receive(self, text_data=None, bytes_data=None, **kwargs):
        """The stream goes one way, there is nothing a client can ask for."""

    @classmethod
    def stream(cls, message):
        async_to_sync(get_channel_layer().group_send)(cls.GROUP_NAME, {'message': message, 'type': 'feed.message'})

from channels.generic.websocket import AsyncWebsocketConsumer


class UnknownPathConsumer(AsyncWebsocketConsumer):
    """Turns away a connection to a path that nothing serves.

    Without it the router raises for such a path, and Daphne logs that as an error, which Sentry reports: scanners
    probing for `socket.io/` and the like made issues out of nothing. The client is refused all the same.
    """

    async def connect(self):
        await self.close()

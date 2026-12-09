import pytest
from channels.testing import WebsocketCommunicator

from thenewboston.project.asgi import application

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('path', ('/socket.io/?EIO=4&transport=websocket', '/', '/ws/unknown', '/ws/wallet/abc'))
async def test_paths_nothing_serves_are_refused_without_an_error(path):
    # Scanners probe for such paths. Raising for them made Daphne log an error that Sentry reported as an issue.
    communicator = WebsocketCommunicator(application, path)

    is_connected, _ = await communicator.connect()

    assert not is_connected
    # The application ends without an exception once Daphne has closed the connection, so there is nothing to log
    await communicator.disconnect()
    assert communicator.future.exception() is None


async def test_served_paths_still_connect():
    communicator = WebsocketCommunicator(application, '/ws/trades')

    is_connected, _ = await communicator.connect()

    assert is_connected
    await communicator.disconnect()

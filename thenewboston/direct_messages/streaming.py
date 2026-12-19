"""
Tell the pages the two members of a conversation have open what happened in it. Each of them gets the conversation the
way they see it, with their own count of unread messages. The messages go out once the change is committed, and a
failure to send one is only logged: the change itself stands, and the pages catch up when they next load.
"""

import logging

from django.db import transaction

from .consumers import DirectMessageConsumer
from .serializers import ConversationReadSerializer
from .services import get_blocks, get_total_unread_count

logger = logging.getLogger(__name__)


def serialize_conversation(conversation, *, viewer_id, request, blocks=None, online_user_ids=None):
    if blocks is None:
        blocks = get_blocks(viewer_id, [conversation.get_other_user_id(viewer_id)])

    context = {'blocks': blocks, 'online_user_ids': online_user_ids, 'request': request, 'viewer_id': viewer_id}
    return ConversationReadSerializer(conversation, context=context).data


def stream_to_members(*, conversation, message_type, request, **details):
    blocks = get_blocks(conversation.user_one_id, [conversation.user_two_id])
    # Put together now, while the conversation is locked, and sent when everyone can read what they describe
    messages = {
        viewer_id: {
            **details,
            'conversation': serialize_conversation(conversation, blocks=blocks, request=request, viewer_id=viewer_id),
            'total_unread_count': get_total_unread_count(viewer_id),
            'type': message_type.value,
        }
        for viewer_id in {conversation.user_one_id, conversation.user_two_id}
    }

    def stream():
        for viewer_id, message in messages.items():
            try:
                DirectMessageConsumer.stream(viewer_id, message)
            except Exception:
                # One member is still told when telling the other one fails
                logger.exception('Unable to stream a direct message event to user %s', viewer_id)

    transaction.on_commit(stream, robust=True)

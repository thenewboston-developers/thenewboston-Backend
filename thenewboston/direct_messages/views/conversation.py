from django.db.models import Q
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from thenewboston.general.enums import MessageType
from thenewboston.general.pagination import CustomPageNumberPagination
from thenewboston.users.presence import online_user_ids

from ..models import Conversation
from ..serializers import (
    ConversationReadSerializer,
    DirectMessageReadSerializer,
    DirectMessageUpdateSerializer,
    DirectMessageWriteSerializer,
    MessagePageSerializer,
    ReadReceiptSerializer,
)
from ..services import (
    block,
    delete_message,
    edit_message,
    find_conversation,
    get_blocks,
    get_other_user,
    get_total_unread_count,
    mark_read,
    new_conversation,
    send_message,
    unblock,
)
from ..streaming import serialize_conversation, stream_to_members
from ..throttling import DirectMessageSendThrottle


class ConversationListView(APIView):
    """The conversations of the member, the one with the latest message first."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        conversations = (
            # A conversation whose messages were all deleted is in nobody's inbox
            Conversation.objects.filter(Q(user_one=user) | Q(user_two=user), last_message__isnull=False)
            .select_related('last_message__price_currency', 'user_one', 'user_two')
            .order_by('-last_message_date', '-pk')
        )
        paginator = CustomPageNumberPagination()
        page = paginator.paginate_queryset(conversations, request, view=self)
        context = {
            'blocks': get_blocks(user.pk, [conversation.get_other_user_id(user.pk) for conversation in page]),
            'online_user_ids': online_user_ids(),
            'request': request,
            'viewer_id': user.pk,
        }
        response = paginator.get_paginated_response(ConversationReadSerializer(page, context=context, many=True).data)
        response.data['unread_count'] = get_total_unread_count(user.pk)
        return response


class ConversationUnreadCountView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({'unread_count': get_total_unread_count(request.user.pk)})


class ConversationMessagesView(APIView):
    """
    The messages of the conversation with a member. Reading works before the two ever wrote to each other, the
    conversation is then empty and has no id. It starts with the first message that is sent.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, user_id):
        page = MessagePageSerializer(data=request.query_params)
        page.is_valid(raise_exception=True)
        limit = page.validated_data['limit']
        other_user = get_other_user(request.user, user_id)
        conversation = find_conversation(request.user, other_user)
        messages = []

        if conversation:
            queryset = conversation.messages.select_related('price_currency').order_by('-id')
            if before := page.validated_data.get('before'):
                queryset = queryset.filter(id__lt=before)
            # One more than asked for tells whether older messages are left
            messages = list(queryset[: limit + 1])

        return Response(
            {
                'conversation': serialize_conversation(
                    conversation or new_conversation(request.user, other_user),
                    online_user_ids=online_user_ids(),
                    request=request,
                    viewer_id=request.user.pk,
                ),
                'has_more': len(messages) > limit,
                # Oldest first, the order they are read in
                'results': DirectMessageReadSerializer(
                    reversed(messages[:limit]), context={'request': request}, many=True
                ).data,
            }
        )

    def get_throttles(self):
        return [DirectMessageSendThrottle()] if self.request.method == 'POST' else []

    def post(self, request, user_id):
        serializer = DirectMessageWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        recipient = get_other_user(request.user, user_id, active_only=True)
        message, conversation, is_new = send_message(
            recipient=recipient, sender=request.user, **serializer.validated_data
        )
        message_data = DirectMessageReadSerializer(message, context={'request': request}).data

        if is_new:
            stream_to_members(
                conversation=conversation,
                message=message_data,
                message_type=MessageType.CREATE_DIRECT_MESSAGE,
                request=request,
            )

        return Response(
            {
                'conversation': serialize_conversation(conversation, request=request, viewer_id=request.user.pk),
                'message': message_data,
            },
            status=status.HTTP_201_CREATED if is_new else status.HTTP_200_OK,
        )


class ConversationMessageView(APIView):
    """One message of a conversation, which only its sender can change or delete."""

    permission_classes = [IsAuthenticated]

    def delete(self, request, user_id, message_id):
        conversation, message = self.get_own_message(request, user_id, message_id)
        delete_message(conversation=conversation, message=message)
        stream_to_members(
            conversation=conversation,
            message_id=message_id,
            message_type=MessageType.DELETE_DIRECT_MESSAGE,
            request=request,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @staticmethod
    def get_own_message(request, user_id, message_id):
        other_user = get_other_user(request.user, user_id)
        conversation = find_conversation(request.user, other_user, for_update=True)
        message = conversation.messages.filter(pk=message_id).first() if conversation else None

        if message is None:
            raise NotFound('This message does not exist.')
        if message.sender_id != request.user.pk:
            raise PermissionDenied('Only the sender of a message can change it.')

        if message.price_amount is not None:
            raise PermissionDenied('Coin transfers cannot be edited or deleted.')

        return conversation, message

    def patch(self, request, user_id, message_id):
        serializer = DirectMessageUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        conversation, message = self.get_own_message(request, user_id, message_id)

        # An edit reaches the other member like a new message does, so a block stops it as well. Deleting stays
        # possible: it takes words back, it does not send any.
        if get_blocks(request.user.pk, [conversation.get_other_user_id(request.user.pk)]):
            raise PermissionDenied('Messages in this conversation cannot be changed while it is blocked.')

        is_changed = edit_message(content=serializer.validated_data['content'], message=message)
        message_data = DirectMessageReadSerializer(message, context={'request': request}).data

        if is_changed:
            if conversation.last_message_id == message.pk:
                conversation.last_message = message
            stream_to_members(
                conversation=conversation,
                message=message_data,
                message_type=MessageType.UPDATE_DIRECT_MESSAGE,
                request=request,
            )

        return Response(message_data)


class ConversationReadView(APIView):
    """Records that the member has read the conversation, which also tells the other member how far."""

    permission_classes = [IsAuthenticated]

    def post(self, request, user_id):
        serializer = ReadReceiptSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        other_user = get_other_user(request.user, user_id)
        conversation = find_conversation(request.user, other_user, for_update=True)

        if conversation and mark_read(
            conversation=conversation, message_id=serializer.validated_data.get('message_id'), user=request.user
        ):
            stream_to_members(conversation=conversation, message_type=MessageType.UPDATE_CONVERSATION, request=request)

        return Response(
            {
                'conversation': serialize_conversation(
                    conversation or new_conversation(request.user, other_user),
                    request=request,
                    viewer_id=request.user.pk,
                ),
                'unread_count': get_total_unread_count(request.user.pk),
            }
        )


class ConversationBlockView(APIView):
    """
    Blocks the messages of a member, or lets them through again. While one of the two blocks the other, neither can
    write. Nothing is deleted, and a member can be blocked before ever writing.
    """

    permission_classes = [IsAuthenticated]

    def delete(self, request, user_id):
        other_user = get_other_user(request.user, user_id, allow_self=False)
        return self.respond(request, other_user, is_changed=unblock(other_user=other_user, user=request.user))

    def post(self, request, user_id):
        other_user = get_other_user(request.user, user_id, allow_self=False)
        return self.respond(request, other_user, is_changed=block(other_user=other_user, user=request.user))

    @staticmethod
    def respond(request, other_user, *, is_changed):
        conversation = find_conversation(request.user, other_user) or new_conversation(request.user, other_user)

        if is_changed:
            # To the other member as well, whose page stops offering to write
            stream_to_members(conversation=conversation, message_type=MessageType.UPDATE_CONVERSATION, request=request)

        return Response(
            {'conversation': serialize_conversation(conversation, request=request, viewer_id=request.user.pk)}
        )

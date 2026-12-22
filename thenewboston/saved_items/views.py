from django.db.models import Q
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from thenewboston.chat_rooms.models import RoomMessage, RoomMessageComment
from thenewboston.chat_rooms.services import visible_rooms
from thenewboston.direct_messages.models import Conversation, DirectMessage
from thenewboston.social.models import Comment, Post

from .models import TARGETS, SavedItem
from .serializers import SavedItemSerializer


def visible_conversations(user):
    return Conversation.objects.filter(Q(user_one=user) | Q(user_two=user))


def visible_items(user):
    # Membership can change after saving. Apply the same visibility rules to the count, keys and message bodies.
    return SavedItem.objects.filter(owner=user).filter(
        Q(post__isnull=False)
        | Q(comment__isnull=False)
        | Q(direct_message__conversation__in=visible_conversations(user))
        | Q(room_message__room__in=visible_rooms(user))
        | Q(room_comment__message__room__in=visible_rooms(user))
    )


class SavedItemPagination(LimitOffsetPagination):
    default_limit = 30
    max_limit = 100


@method_decorator(never_cache, name='dispatch')
class PrivateView(APIView):
    permission_classes = [IsAuthenticated]


class SavedItemsView(PrivateView):
    def get(self, request):
        items = (
            visible_items(request.user)
            .select_related(
                'post__owner',
                'post__price_currency',
                'comment__owner',
                'comment__price_currency',
                'room_message__room',
                'room_message__sender',
                'room_comment__message__room',
                'room_comment__sender',
                'room_comment__price_currency',
                'direct_message__conversation__user_one',
                'direct_message__conversation__user_two',
                'direct_message__sender',
                'direct_message__price_currency',
            )
            .prefetch_related('post__images', 'room_message__images')
            .order_by('-pk')
        )
        paginator = SavedItemPagination()
        page = paginator.paginate_queryset(items, request, view=self)
        return paginator.get_paginated_response(SavedItemSerializer(page, many=True, context={'request': request}).data)


class SavedItemKeysView(PrivateView):
    def get(self, request):
        # Keep the bookmark controls in sync without fetching any message contents or sender profiles.
        keys = visible_items(request.user).values_list(*TARGETS)
        return Response(
            [
                {'kind': kind, 'target_id': target_id}
                for row in keys.iterator()
                for kind, target_id in zip(TARGETS, row, strict=True)
                if target_id is not None
            ]
        )


class SavedItemView(PrivateView):
    def put(self, request, kind, target_id):
        user = request.user
        sources = {
            'post': Post.objects.all(),
            'comment': Comment.objects.all(),
            'direct_message': DirectMessage.objects.filter(conversation__in=visible_conversations(user)),
            'room_message': RoomMessage.objects.filter(room__in=visible_rooms(user)),
            'room_comment': RoomMessageComment.objects.filter(message__room__in=visible_rooms(user)),
        }
        if kind not in sources or not 0 < target_id < 2**63:
            raise NotFound()
        # Keep the source from disappearing until the reference has been written in this request's transaction.
        if not sources[kind].filter(pk=target_id).select_for_update().exists():
            raise NotFound()
        SavedItem.objects.get_or_create(owner=user, **{f'{kind}_id': target_id})
        return Response(status=status.HTTP_204_NO_CONTENT)

    def delete(self, request, kind, target_id):
        if kind not in TARGETS or not 0 < target_id < 2**63:
            raise NotFound()
        # Removing one's own reference is always safe and need not reveal whether the original still exists.
        SavedItem.objects.filter(owner=request.user, **{f'{kind}_id': target_id}).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

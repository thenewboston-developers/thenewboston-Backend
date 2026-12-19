from django.db.models import Q
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from thenewboston.general.pagination import CustomPageNumberPagination
from thenewboston.social.models import Comment, Post

from .activity import DirectMessageSource
from ..serializers.activity import DIRECTION_IN, DIRECTION_OUT
from ..serializers.transfer import TransferSerializer

RECEIVED = 'received'
SENT = 'sent'


def _direct_message_transfers(user, currency_id, direction):
    source = DirectMessageSource(user, currency_id)
    messages = source.get_queryset({SENT: DIRECTION_OUT, RECEIVED: DIRECTION_IN}.get(direction))
    for message in messages.select_related(*source.related_fields).order_by('-id'):
        yield {
            'post_id': None,
            'comment_id': None,
            'amount': source.get_amount(message),
            'currency': message.price_currency_id,
            'timestamp': message.created_date,
            'content': '',
            **source.get_extra(message),
        }


class TransferListView(APIView):
    permission_classes = [IsAuthenticated]
    pagination_class = CustomPageNumberPagination

    def get(self, request):
        user = request.user
        currency_id = request.query_params.get('currency')
        # Optional: only the transfers the user received, or only the ones the user sent
        direction = request.query_params.get('direction')

        if not currency_id:
            return Response({'error': 'currency parameter is required'}, status=status.HTTP_400_BAD_REQUEST)

        if direction and direction not in {RECEIVED, SENT}:
            return Response(
                {'error': f'direction must be "{RECEIVED}" or "{SENT}"'}, status=status.HTTP_400_BAD_REQUEST
            )

        include_received = direction != SENT
        include_sent = direction != RECEIVED
        transfers = []

        # A post counts as sent when the user owns it, so a received post is one somebody else owns
        if not include_received:
            post_filter = Q(owner=user)
        elif not include_sent:
            post_filter = Q(recipient=user) & ~Q(owner=user)
        else:
            post_filter = Q(owner=user) | Q(recipient=user)

        # Get posts where user sent or received funds
        posts = (
            Post.objects.filter(post_filter, price_amount__isnull=False, price_currency_id=currency_id)
            .select_related('owner__connect_five_stats', 'recipient__connect_five_stats', 'price_currency')
            .order_by('-created_date')
        )

        for post in posts:
            is_sent = post.owner == user
            transfer = {
                'post_id': post.id,
                'comment_id': None,
                'amount': -post.price_amount if is_sent else post.price_amount,
                'currency': post.price_currency_id,
                'timestamp': post.created_date,
                'content': post.content,
                'counterparty': post.recipient if is_sent else post.owner,
            }
            transfers.append(transfer)

        if include_sent:
            # Get comments where user sent funds
            comments = (
                Comment.objects.filter(owner=user, price_amount__isnull=False, price_currency_id=currency_id)
                .select_related('owner', 'post__owner__connect_five_stats', 'price_currency')
                .order_by('-created_date')
            )

            for comment in comments:
                transfer = {
                    'post_id': comment.post_id,
                    'comment_id': comment.id,
                    'amount': -comment.price_amount,  # Negative for sent
                    'currency': comment.price_currency_id,
                    'timestamp': comment.created_date,
                    'content': comment.content,
                    'counterparty': comment.post.owner,
                }
                transfers.append(transfer)

        if include_received:
            # Get comments where user received funds (as post owner)
            received_comments = (
                Comment.objects.filter(post__owner=user, price_amount__isnull=False, price_currency_id=currency_id)
                .exclude(owner=user)
                .select_related('owner__connect_five_stats', 'price_currency')
                .order_by('-created_date')
            )

            for comment in received_comments:
                transfer = {
                    'post_id': comment.post_id,
                    'comment_id': comment.id,
                    'amount': comment.price_amount,  # Positive for received
                    'currency': comment.price_currency_id,
                    'timestamp': comment.created_date,
                    'content': comment.content,
                    'counterparty': comment.owner,
                }
                transfers.append(transfer)

        transfers.extend(_direct_message_transfers(user, currency_id, direction))
        transfers.sort(key=lambda x: x['timestamp'], reverse=True)
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(transfers, request, view=self)

        if page is not None:
            serializer = TransferSerializer(page, many=True, context={'request': request})
            return paginator.get_paginated_response(serializer.data)

        serializer = TransferSerializer(transfers, many=True, context={'request': request})
        return Response(serializer.data)

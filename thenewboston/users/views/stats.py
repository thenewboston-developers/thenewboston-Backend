from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import BigIntegerField, BooleanField, Count, Exists, IntegerField, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import IsAuthenticatedOrReadOnly
from rest_framework.response import Response
from rest_framework.views import APIView

from thenewboston.social.models import Follower, Post
from thenewboston.wallets.models import Wallet

from ..presence import online_user_ids
from ..serializers.stats import StatsSerializer


def _count(queryset, field):
    """How many rows of `queryset` name the member in `field`, read with the member instead of after them."""
    rows = queryset.filter(**{field: OuterRef('pk')}).order_by().values(field).annotate(total=Count('pk'))
    return Coalesce(Subquery(rows.values('total'), output_field=IntegerField()), 0)


def _default_wallet_balance():
    wallets = Wallet.objects.filter(owner=OuterRef('pk'), currency__ticker=settings.DEFAULT_CURRENCY_TICKER)
    return Coalesce(Subquery(wallets.values('balance')[:1], output_field=BigIntegerField()), 0)


def _is_following(follower_id, following_id):
    return Exists(Follower.objects.filter(follower_id=follower_id, following_id=following_id))


class StatsAPIView(APIView):
    """The numbers at the top of a member's profile, and how the member who is asking stands to them."""

    permission_classes = [IsAuthenticatedOrReadOnly]

    def get(self, request, user_id):
        viewer = request.user if request.user.is_authenticated else None

        if viewer:
            relationships = {
                'follows_self': _is_following(OuterRef('pk'), viewer.pk),
                'self_following': _is_following(viewer.pk, OuterRef('pk')),
            }
        else:
            # A visitor follows nobody and is followed by nobody
            relationships = {
                name: Value(False, output_field=BooleanField()) for name in ('follows_self', 'self_following')
            }

        # One query reads the member with everything the profile shows about them
        users = get_user_model().objects.annotate(
            default_wallet_balance=_default_wallet_balance(),
            followers_count=_count(Follower.objects, 'following'),
            following_count=_count(Follower.objects, 'follower'),
            posts_count=_count(Post.objects, 'owner'),
            **relationships,
        )
        user = get_object_or_404(users, id=user_id)

        online_ids = online_user_ids()
        # A member's own profile can be asked for before their browser's socket has connected
        if viewer and viewer.is_active:
            online_ids.add(viewer.pk)
        user.is_online = user.is_active and user.pk in online_ids

        serializer = StatsSerializer(user, context={'request': request})
        return Response(serializer.data, status=status.HTTP_200_OK)

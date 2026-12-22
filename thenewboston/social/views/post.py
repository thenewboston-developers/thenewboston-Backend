from django.db import transaction
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticatedOrReadOnly
from rest_framework.response import Response

from thenewboston.general.pagination import CustomPageNumberPagination
from thenewboston.general.permissions import IsObjectOwnerOrReadOnly
from thenewboston.product_analytics.events import record_post_created, safely_record

from ..filters.post import PostFilter
from ..models import Post
from ..serializers.popular_post import PopularPostSerializer
from ..serializers.post import PostReadSerializer, PostWriteSerializer
from ..utils.live import stream_post
from ..utils.mentions import notify_mentioned_users_in_post
from ..utils.querysets import get_popular_posts_queryset, get_post_read_queryset


class PostViewSet(viewsets.ModelViewSet):
    filter_backends = [DjangoFilterBackend]
    filterset_class = PostFilter
    pagination_class = CustomPageNumberPagination
    parser_classes = (JSONParser, MultiPartParser, FormParser)
    permission_classes = [IsAuthenticatedOrReadOnly, IsObjectOwnerOrReadOnly]
    queryset = Post.objects.all().order_by('-created_date')

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        post = serializer.save()
        mentioned_user_ids = getattr(post, '_new_mention_ids', None)
        post = get_post_read_queryset().get(pk=post.pk)
        safely_record(record_post_created, post)
        read_serializer = PostReadSerializer(post, context={'request': request})
        stream_post(is_new=True, post=post, post_data=read_serializer.data)

        if mentioned_user_ids:
            transaction.on_commit(
                lambda post=post, mentioned_user_ids=mentioned_user_ids: notify_mentioned_users_in_post(
                    post=post, mentioned_user_ids=mentioned_user_ids, request=request
                )
            )

        return Response(read_serializer.data, status=status.HTTP_201_CREATED)

    def get_serializer_class(self):
        if self.action in ['create', 'partial_update', 'update']:
            return PostWriteSerializer

        return PostReadSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action in ['retrieve', 'list', 'tip_amounts']:
            queryset = get_post_read_queryset().order_by('-created_date')

        return queryset

    @action(detail=False)
    def popular(self, request):
        posts = get_popular_posts_queryset(request.user)
        return Response(PopularPostSerializer(posts, many=True, context={'request': request}).data)

    @action(detail=True, methods=['get'], url_path='tip-amounts')
    def tip_amounts(self, request, pk=None):
        post = self.get_object()
        serializer = PostReadSerializer(post, context={'request': request})
        tip_amounts = serializer.get_tip_amounts(post)

        return Response({'tip_amounts': tip_amounts})

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, context={'request': request}, partial=partial)
        serializer.is_valid(raise_exception=True)
        post = serializer.save()

        new_mention_ids = getattr(post, '_new_mention_ids', None)
        post = get_post_read_queryset().get(pk=post.pk)
        if new_mention_ids:
            transaction.on_commit(
                lambda post=post, mentioned_user_ids=new_mention_ids: notify_mentioned_users_in_post(
                    post=post, mentioned_user_ids=mentioned_user_ids, request=request
                )
            )

        read_serializer = PostReadSerializer(post, context={'request': request})
        stream_post(is_new=False, post=post, post_data=read_serializer.data)

        return Response(read_serializer.data)

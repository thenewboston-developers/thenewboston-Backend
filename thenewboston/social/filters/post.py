import django_filters
from django.db import models

from ..models import Post, PostImage


class PostFilter(django_filters.FilterSet):
    # The feed loads history and catches up independently, even when new posts shift page boundaries.
    after_id = django_filters.NumberFilter(method='filter_after_id', min_value=0, decimal_places=0)
    before_id = django_filters.NumberFilter(method='filter_before_id', min_value=1, decimal_places=0)
    has_image = django_filters.BooleanFilter(method='filter_has_image')
    is_transfer = django_filters.BooleanFilter(field_name='recipient', lookup_expr='isnull', exclude=True)
    owner = django_filters.CharFilter(field_name='owner', lookup_expr='exact')
    user = django_filters.CharFilter(method='filter_user')

    class Meta:
        model = Post
        fields = ('after_id', 'before_id', 'has_image', 'is_transfer', 'owner', 'user')

    @staticmethod
    def filter_after_id(queryset, name, value):
        # A busy feed can have more than one page of new posts. Deliver the first unseen ones first.
        return queryset.filter(pk__gt=value).order_by('pk')

    @staticmethod
    def filter_before_id(queryset, name, value):
        return queryset.filter(pk__lt=value).order_by('-pk')

    @staticmethod
    def filter_has_image(queryset, name, value):
        if value is None:
            return queryset

        has_image = models.Exists(PostImage.objects.filter(post=models.OuterRef('pk')))
        return queryset.filter(has_image if value else ~has_image)

    @staticmethod
    def filter_user(queryset, name, value):
        return queryset.filter(models.Q(owner=value) | models.Q(recipient=value))

import django_filters

from ..models import Follower


class FollowerFilter(django_filters.FilterSet):
    follower = django_filters.CharFilter(field_name='follower', lookup_expr='exact')
    # Part of a username, to find one member in a long list of followers (or of followed members, below)
    follower_username = django_filters.CharFilter(field_name='follower__username', lookup_expr='icontains')
    following = django_filters.CharFilter(field_name='following', lookup_expr='exact')
    following_username = django_filters.CharFilter(field_name='following__username', lookup_expr='icontains')

    class Meta:
        model = Follower
        fields = ('follower', 'follower_username', 'following', 'following_username')

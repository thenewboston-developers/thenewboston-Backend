import django_filters
from django.db.models import Q

from .constants import MAX_REWARD
from .models import BountyCategory, BountyDifficulty, BountyStatus
from .validators import SKILL

MAX_SEARCH_LENGTH = 100
MAX_FILTER_SKILLS = 5


def _choices(value, allowed):
    # Unknown values are ignored instead of reaching the database
    return [item for item in dict.fromkeys(value.split(',')) if item in allowed]


class BountyFilter(django_filters.FilterSet):
    category = django_filters.CharFilter(method='filter_category')
    creator = django_filters.NumberFilter(field_name='creator_id')
    difficulty = django_filters.CharFilter(method='filter_difficulty')
    reward_max = django_filters.NumberFilter(field_name='reward', lookup_expr='lte', max_value=MAX_REWARD)
    reward_min = django_filters.NumberFilter(field_name='reward', lookup_expr='gte', min_value=0)
    search = django_filters.CharFilter(method='filter_search')
    # Bounties that need all of these skills, comma separated
    skill = django_filters.CharFilter(method='filter_skill')
    status = django_filters.CharFilter(method='filter_status')

    @staticmethod
    def filter_category(queryset, name, value):
        return queryset.filter(category__in=_choices(value, BountyCategory.values))

    @staticmethod
    def filter_difficulty(queryset, name, value):
        return queryset.filter(difficulty__in=_choices(value, BountyDifficulty.values))

    @staticmethod
    def filter_search(queryset, name, value):
        if not (value := value.strip()[:MAX_SEARCH_LENGTH]):
            return queryset
        return queryset.filter(Q(title__icontains=value) | Q(description__icontains=value))

    @staticmethod
    def filter_skill(queryset, name, value):
        skills = [
            skill for skill in (' '.join(part.split()).lower() for part in value.split(',')) if SKILL.match(skill)
        ]
        for skill in skills[:MAX_FILTER_SKILLS]:
            # JSON containment, served by the GIN index on skills
            queryset = queryset.filter(skills__contains=[skill])
        return queryset

    @staticmethod
    def filter_status(queryset, name, value):
        return queryset.filter(status__in=_choices(value, BountyStatus.values))

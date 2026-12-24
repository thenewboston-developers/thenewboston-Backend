from django.contrib.auth import get_user_model
from django.db import transaction

from .models import StartrailResult
from .rules import RULES_VERSION


def personal_best(user, day):
    if not user.is_authenticated:
        return None
    return (
        StartrailResult.objects.filter(user=user, date=day, rules_version=RULES_VERSION)
        .values('stars', 'moves')
        .first()
    )


@transaction.atomic
def save_result(user, day, path, score):
    # Lock an existing row even on the member's first submission. Locking only an
    # absent score row would permit concurrent initial requests to race.
    get_user_model().objects.select_for_update().only('pk').get(pk=user.pk)
    best, created = StartrailResult.objects.get_or_create(
        user=user,
        date=day,
        rules_version=RULES_VERSION,
        defaults={**score, 'path': path},
    )
    improved = created or (-score['stars'], score['moves']) < (-best.stars, best.moves)
    if improved and not created:
        best.stars = score['stars']
        best.moves = score['moves']
        best.path = path
        best.save(update_fields=['stars', 'moves', 'path', 'modified_date'])
    return {'result': score, 'personal_best': {'stars': best.stars, 'moves': best.moves}, 'improved': improved}

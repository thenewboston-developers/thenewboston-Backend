from datetime import timedelta

from django.utils import timezone

from thenewboston.project.celery import app

from .models import GameInvite


@app.task(name='tasks.delete_expired_game_invites')
def delete_expired_game_invites():
    # Keep a short window for retries and stale link previews. The matches themselves are independent.
    stale = GameInvite.objects.filter(expires_at__lte=timezone.now() - timedelta(days=1)).order_by('expires_at')
    GameInvite.objects.filter(pk__in=stale.values('pk')[:1000]).delete()

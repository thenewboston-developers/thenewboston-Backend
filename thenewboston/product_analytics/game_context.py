"""Persist consent for work that may finish without the initiating HTTP request."""

from .context import request_context
from .events import participant_identity, user_identity
from .models import GameAnalyticsContext


def remember_identity(key, user_id):
    """Only the actor can provide or refresh their own analytics identity."""
    context = request_context()
    if not context or context['user_id'] != user_id:
        return {'enabled': False}
    identity = user_identity(user_id)
    previous = GameAnalyticsContext.objects.filter(key=key).first()
    # A unique operation belongs to one actor for its entire lifetime.
    if previous and previous.user_id != user_id:
        return {'enabled': False}
    if previous:
        identity['internal_traffic'] = identity['internal_traffic'] or previous.internal_traffic
    GameAnalyticsContext.objects.update_or_create(key=key, defaults=identity)
    return identity


def saved_identity(key, *, background=False):
    snapshot = GameAnalyticsContext.objects.filter(key=key).first()
    if snapshot is None:
        return {'enabled': False}
    identity = participant_identity(snapshot)
    context = request_context()
    # A request can advance overdue work before middleware records a new opt-out.
    if context and context['user_id'] == snapshot.user_id and context['opt_out']:
        identity['enabled'] = False
    if background:
        # A worker completion is not a new browser visit, nor part of an old replay.
        identity['session_id'] = ''
    return identity

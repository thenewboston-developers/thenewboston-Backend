"""Advance game deadlines through the site's existing Celery workers."""

import logging

import sentry_sdk
from django.db import close_old_connections
from django.utils import timezone

from thenewboston.project.celery import app

from .alliance_wars import tick_wars
from .crafting import tick_alliances
from .models import Match
from .services import get_match

logger = logging.getLogger(__name__)


@app.task(name='tasks.sweep_hearthfront', ignore_result=True)
def sweep_hearthfront():
    """Retry independent deadlines; domain row locks make duplicate runs safe."""
    processed = 0
    try:
        expired = list(
            Match.objects.filter(status='active', deadline__lte=timezone.now())
            .select_related('player')
            .order_by('deadline')[:200]
        )
        for match in expired:
            try:
                get_match(match.player, match.id)
                processed += 1
            except Exception as exc:
                sentry_sdk.capture_exception(exc)
                logger.error('Could not resolve Hearthfront match %s (%s). Will retry.', match.id, type(exc).__name__)
    except Exception as exc:
        sentry_sdk.capture_exception(exc)
        logger.error('Could not query Hearthfront deadlines (%s). Will retry.', type(exc).__name__)
    finally:
        close_old_connections()
    for operation, tick in (('advance wars', tick_wars), ('advance crafting', tick_alliances)):
        try:
            tick()
        except Exception as exc:
            sentry_sdk.capture_exception(exc)
            logger.error('Could not %s in Hearthfront (%s). Will retry.', operation, type(exc).__name__)
        finally:
            close_old_connections()
    return processed

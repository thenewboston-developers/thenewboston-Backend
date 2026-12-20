import logging

from django.db import transaction
from django.utils import timezone

from thenewboston.project.celery import app

from .models import PokerTable
from .services import Room

logger = logging.getLogger(__name__)


@app.task(name='tasks.sweep_poker_turns')
def sweep_poker_turns():
    # A disconnected player can't block the rest of the table. Recheck after locking, since
    # a browser may have submitted a move or advanced the same deadline in the meantime.
    due = PokerTable.live().filter(deadline__lte=timezone.now()).order_by('deadline')
    for table_id in list(due.values_list('pk', flat=True)[:200]):
        try:
            with transaction.atomic():
                table = due.select_for_update(skip_locked=True).filter(pk=table_id).first()
                if table:
                    Room(table, None).advance_deadline()
        except Exception:
            logger.exception('Could not advance poker table %s', table_id)

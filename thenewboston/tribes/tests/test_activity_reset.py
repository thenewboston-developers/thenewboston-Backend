"""Remove only the authorized playtests' old activity using their exact restart boundary."""

import copy
from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from freezegun import freeze_time
from model_bakery import baker

from thenewboston.tribes.models import (
    ActionReceipt,
    Activity,
    MoneyEntry,
    Tournament,
    TournamentParticipant,
    TournamentRestart,
)
from thenewboston.wallets.models import Wallet

pytestmark = pytest.mark.django_db(transaction=True)

cleanup = import_module('thenewboston.tribes.migrations.0007_clear_restarted_playtest_activity')


@pytest.fixture
def restarted_playtests():
    historical = MigrationExecutor(connection).loader.project_state([('tribes', '0006_tournament_restart')]).apps
    actor = baker.make('users.User', is_staff=True)
    wallet = baker.make('wallets.Wallet', owner=actor, balance=5000)
    old_ids, marker_ids, current_ids = {}, {}, {}
    # Every row deliberately shares a timestamp, including the receipt created last.
    # Only the restart markers' IDs distinguish the discarded round from the new one.
    with freeze_time('2026-11-30T04:45:00Z'):
        now = timezone.now()
        for tournament_id in (1, 2, 3):
            tribe_ids = [tournament_id * 10 + 1, tournament_id * 10 + 2]
            tournament = Tournament.objects.create(
                pk=tournament_id,
                title=f'Playtest {tournament_id}',
                max_players=6,
                starts_at=now + timedelta(hours=1),
                ends_at=now + timedelta(days=6),
                currency=wallet.currency,
                total_deposited=100,
                total_withdrawn=20,
                state={
                    'tribes': [{'id': tribe_id, 'inventory': {'lumber': 7}} for tribe_id in tribe_ids],
                    'messages': [
                        {
                            'id': 1,
                            'user_id': actor.pk,
                            'to_tribe_id': tribe_ids[0],
                            'text': 'Keep our team coordination.',
                            'reactions': {'thumbs_up': [actor.pk]},
                        }
                    ],
                    'jobs': [{'id': 2, 'kind': 'gather', 'status': 'queued'}],
                    'next_id': 3,
                },
            )
            old_ids[tournament_id] = [
                Activity.objects.create(
                    tournament=tournament, tribe_id=tribe_id, user=actor, text='Gathered during the old round.'
                ).pk
                for tribe_id in tribe_ids
            ]
            marker_ids[tournament_id] = [
                Activity.objects.create(
                    tournament=tournament, tribe_id=tribe_id, user=actor, text=cleanup.LEGACY_MARKER
                ).pk
                for tribe_id in tribe_ids
            ]
            current_ids[tournament_id] = [
                Activity.objects.create(
                    tournament=tournament, tribe_id=tribe_id, user=actor, text='Activity after the restart.'
                ).pk
                for tribe_id in tribe_ids
            ]
            MoneyEntry.objects.create(tournament=tournament, wallet=wallet, amount=100, reason='deposit')
            MoneyEntry.objects.create(tournament=tournament, wallet=wallet, amount=-20, reason='withdrawal')
            ActionReceipt.objects.create(
                tournament=tournament, actor=actor, request_id=uuid4(), fingerprint='a' * 64, action='deposit'
            )
            TournamentParticipant.objects.create(tournament=tournament, user=actor)
        receipt = TournamentRestart.objects.create(
            operation_key=cleanup.OPERATION_KEY,
            actor=actor,
            specification={'tournament_ids': [1, 2], 'start_date': '2026-11-30'},
            snapshot={
                str(tournament.pk): {'state': copy.deepcopy(tournament.state)}
                for tournament in Tournament.objects.filter(pk__in=[1, 2])
            },
            result={'applied': True, 'total_topup': 0},
        )
    return {
        'apps': historical,
        'receipt': receipt,
        'old_ids': old_ids,
        'marker_ids': marker_ids,
        'current_ids': current_ids,
    }


def apply_cleanup(game):
    cleanup.clear_restarted_playtest_activity(game['apps'], SimpleNamespace(connection=connection))


def database_snapshot():
    return {
        model._meta.model_name: list(model.objects.order_by('pk').values())
        for model in (Tournament, Activity, Wallet, MoneyEntry, ActionReceipt, TournamentParticipant, TournamentRestart)
    }


def test_cleanup_preserves_restart_markers_new_activity_chat_and_ledger(restarted_playtests):
    game = restarted_playtests
    before = database_snapshot()
    assert {row['created_at'] for row in before['activity']} == {game['receipt'].created_at}
    apply_cleanup(game)

    expected = copy.deepcopy(before)
    old_ids = set(game['old_ids'][1] + game['old_ids'][2])
    marker_ids = set(game['marker_ids'][1] + game['marker_ids'][2])
    expected['activity'] = [row for row in expected['activity'] if row['id'] not in old_ids]
    for row in expected['activity']:
        if row['id'] in marker_ids:
            row['text'] = cleanup.RESTART_MARKER
    for row in expected['tournament']:
        if row['id'] in (1, 2):
            row['state']['activity_start_id'] = min(game['marker_ids'][row['id']])
    # This also checks every other state field, chat reactions, roster, wallet,
    # ledger entry, action receipt, restart archive, and unrelated tournament.
    assert database_snapshot() == expected
    assert not Activity.objects.filter(pk__in=old_ids).exists()
    assert Activity.objects.filter(pk__in=game['current_ids'][1] + game['current_ids'][2]).count() == 4


def test_cleanup_can_be_repeated_without_further_changes(restarted_playtests):
    apply_cleanup(restarted_playtests)
    after = database_snapshot()
    apply_cleanup(restarted_playtests)
    assert database_snapshot() == after


@pytest.mark.parametrize('other_receipt', [False, True])
def test_cleanup_does_nothing_without_the_authorized_receipt(restarted_playtests, other_receipt):
    receipt = restarted_playtests['receipt']
    if other_receipt:
        receipt.operation_key = uuid4()
        receipt.save(update_fields=['operation_key'])
    else:
        receipt.delete()
    before = database_snapshot()
    apply_cleanup(restarted_playtests)
    assert database_snapshot() == before


@pytest.mark.parametrize('invalid_marker', ['missing', 'duplicate'])
def test_invalid_second_tournament_markers_roll_back_both_cleanups(restarted_playtests, invalid_marker):
    game = restarted_playtests
    marker = Activity.objects.get(pk=game['marker_ids'][2][0])
    if invalid_marker == 'missing':
        marker.delete()
    else:
        duplicate = Activity.objects.create(
            tournament_id=2, tribe_id=marker.tribe_id, user_id=marker.user_id, text=marker.text
        )
        Activity.objects.filter(pk=duplicate.pk).update(created_at=marker.created_at)
    before = database_snapshot()
    with pytest.raises(RuntimeError, match='Tournament 2: cannot identify every restart activity marker'):
        apply_cleanup(game)
    assert database_snapshot() == before
    assert Activity.objects.filter(pk__in=game['old_ids'][1]).count() == 2
    assert 'activity_start_id' not in Tournament.objects.get(pk=1).state

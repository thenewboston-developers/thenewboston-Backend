"""Production worker integration and safe local playtest setup."""

from datetime import timedelta
from io import StringIO
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.utils import timezone

from thenewboston.hearthfront import alliance_wars, alliances, crafting, services
from thenewboston.hearthfront.alliance_models import Alliance, AllianceWar, CraftProject
from thenewboston.hearthfront.models import Card
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db(transaction=True)


def test_background_worker_completes_personal_project_without_browser():
    player = create_player('WorkerCrafter', 'Testing!Workers!493')
    services.grant_coins(player.user.username, 100)
    crafting.buy_supplies(player, 'herbs', 2, str(uuid4()))
    result = crafting.start_project(player, 'healing-potion', str(uuid4()))
    project = CraftProject.objects.get(pk=result['project']['id'])
    CraftProject.objects.filter(pk=project.pk).update(
        updated_at=timezone.now() - timedelta(seconds=project.duration_seconds + 5)
    )
    call_command('tick_matches', stdout=StringIO())
    call_command('tick_matches', stdout=StringIO())
    project.refresh_from_db()
    assert project.status == 'completed'
    assert Card.objects.filter(owner=player, definition_id='healing-potion').count() == 1
    assert services.me(player)['account']['balance'] == 94


def test_background_worker_ends_stalled_war_without_loot():
    teams = []
    for username in ('QuietFirst', 'QuietSecond'):
        player = create_player(username, 'Testing!Workers!493')
        services.grant_coins(username, 200)
        alliance_id = alliances.create(player, username)['alliance']['id']
        alliances.bank(player, alliance_id, direction='deposit', kind='coins', amount=200, request_id=str(uuid4()))
        alliances.set_stance(player, alliance_id, 'ready')
        teams.append((player, alliance_id))
    result = alliance_wars.declare_war(teams[0][0], teams[1][1])
    AllianceWar.objects.filter(pk=result['id']).update(deadline=timezone.now() - timedelta(seconds=1))
    call_command('tick_matches', stdout=StringIO())
    war = AllianceWar.objects.get(pk=result['id'])
    assert war.status == 'finished'
    assert war.winner_id is None
    assert list(Alliance.objects.values_list('bank_coins', flat=True)) == [200, 200]
    assert all(a.state == 'peaceful' and a.cooldown_until > timezone.now() for a in Alliance.objects.all())

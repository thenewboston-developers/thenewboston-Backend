"""The battle introduction is sent once per account, only after its first start."""

import pytest
from django.test import Client
from django.utils import timezone

from thenewboston.hearthfront import services
from thenewboston.hearthfront.models import Match
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db

START_PATHS = {
    'skirmish': '/api/hearthfront/matches',
    'campaign': '/api/hearthfront/campaign/oddwick/stages/1/start',
}


@pytest.fixture
def player():
    return create_player('first-battle-notice', 'Lanterns!And!Acorns!842')


def signed_in_client(player):
    client = Client()
    client.force_login(player.user)
    return client


def start(client, kind='skirmish'):
    response = client.post(START_PATHS[kind], data='{}', content_type='application/json')
    assert response.status_code == 200, response.content
    return response.json()


@pytest.mark.parametrize(
    'first_kind,later_kind',
    [
        ('skirmish', 'skirmish'),
        ('campaign', 'campaign'),
        ('skirmish', 'campaign'),
        ('campaign', 'skirmish'),
    ],
)
def test_notice_only_on_first_successful_start_across_modes_and_sessions(player, first_kind, later_kind):
    first = start(signed_in_client(player), first_kind)
    assert first['show_start_notice'] is True
    services.concede_match(player, first['id'])

    # A fresh session represents a new browser/device; history still suppresses it.
    later = start(signed_in_client(player), later_kind)
    assert later['show_start_notice'] is False
    assert Match.objects.filter(player=player).count() == 2


@pytest.mark.parametrize('history_kind', ['skirmish', 'campaign'])
def test_existing_history_without_notice_metadata_suppresses_intro(player, history_kind):
    Match.objects.create(
        player=player,
        status='finished',
        state={'status': 'finished', 'winner': 'opponent'},
        chapter_id='oddwick' if history_kind == 'campaign' else '',
        stage_number=1 if history_kind == 'campaign' else None,
        deadline=timezone.now(),
        finished_at=timezone.now(),
    )

    assert start(signed_in_client(player))['show_start_notice'] is False


@pytest.mark.parametrize('failure', ['locked_chapter', 'serialization'])
def test_failed_start_does_not_consume_first_notice(player, monkeypatch, failure):
    client = signed_in_client(player)
    path = START_PATHS['skirmish']
    with monkeypatch.context() as patch:
        if failure == 'locked_chapter':
            path = '/api/hearthfront/campaign/starfall/stages/1/start'
        else:
            # Even a failure after saving the match must roll back the transaction.
            def unavailable_response(_match):
                raise services.GameError('Temporary response failure.')

            patch.setattr(services, 'match_json', unavailable_response)

        failed = client.post(path, data='{}', content_type='application/json')

    assert failed.status_code in (400, 403)
    assert 'show_start_notice' not in failed.json()
    assert not Match.objects.filter(player=player).exists()
    assert start(client)['show_start_notice'] is True


def test_automatic_deck_refill_still_shows_first_battle_notice(player):
    player.deck = []
    player.save(update_fields=['deck'])
    first = start(signed_in_client(player))
    player.refresh_from_db()
    assert first['show_start_notice'] is True
    assert len(player.deck) == 24 and player.deck_refill
    services.concede_match(player, first['id'])
    assert start(signed_in_client(player))['show_start_notice'] is False


def test_notice_eligibility_is_independent_for_each_account(player):
    first = start(signed_in_client(player))
    other = create_player('another-first-battle', 'Mushrooms!And!Embers!943')
    other_first = start(signed_in_client(other), 'campaign')

    assert first['show_start_notice'] is True
    assert other_first['show_start_notice'] is True
    services.concede_match(player, first['id'])
    assert start(signed_in_client(player))['show_start_notice'] is False


@pytest.mark.parametrize('kind', ['skirmish', 'campaign'])
def test_notice_is_response_only_and_current_or_detail_reads_never_reissue_it(player, kind):
    client = signed_in_client(player)
    empty = client.get('/api/hearthfront/matches/current')
    assert empty.status_code == 200
    assert 'show_start_notice' not in empty.json()
    first = start(client, kind)
    assert first['show_start_notice'] is True
    match = Match.objects.get(pk=first['id'])
    assert 'show_start_notice' not in match.state
    assert 'show_start_notice' not in services.match_json(match)

    resumed_client = signed_in_client(player)
    for path in ('/api/hearthfront/matches/current', f'/api/hearthfront/matches/{first["id"]}'):
        resumed = resumed_client.get(path)
        assert resumed.status_code == 200, resumed.content
        assert resumed.json()['id'] == first['id']
        assert 'show_start_notice' not in resumed.json()

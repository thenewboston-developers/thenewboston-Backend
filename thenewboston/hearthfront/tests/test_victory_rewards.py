"""Real combat victories credit once and roll back atomically with their match."""

from copy import deepcopy
from datetime import timedelta

import pytest
from django.utils import timezone

from thenewboston.hearthfront import services
from thenewboston.hearthfront.models import ChapterProgress, Match, WalletEvent
from thenewboston.hearthfront.tests.helpers import create_player
from thenewboston.hearthfront.tests.test_engine import battle

pytestmark = pytest.mark.django_db


@pytest.fixture
def player(settings):
    settings.BATTLE_WIN_REWARD = 10
    return create_player('victory-reward-player', 'Lanterns!And!Acorns!482')


def winning_match(player, mode='skirmish', completion='submit'):
    started = services.start_match(player, 'oddwick', 1) if mode == 'campaign' else services.start_match(player)
    match = Match.objects.get(pk=started['id'])
    gary = player.cards.filter(definition_id='gary-the-gnome').first()
    state = battle()
    state['sides']['player']['lanes'][0] = services.card_json(gary)
    state['sides']['opponent']['fort'] = 2
    match.state, match.ai_plan = state, {}
    match.save(update_fields=['state', 'ai_plan'])
    plan = {'round': state['round'], 'orders': {str(gary.id): 'attack'}}
    if completion == 'expiry':
        services.submit_plan(player, match.id, plan, draft=True)
        Match.objects.filter(pk=match.id).update(deadline=timezone.now() - timedelta(seconds=1))
    match.refresh_from_db()

    def resolve():
        if completion == 'expiry':
            return services.get_match(player, match.id)
        return services.submit_plan(player, match.id, plan)

    return match, gary, resolve


def rewards(player):
    return WalletEvent.objects.filter(player=player, kind='battle_reward')


@pytest.mark.parametrize('mode', ['skirmish', 'campaign'])
@pytest.mark.parametrize('completion', ['submit', 'expiry'])
def test_resolved_victory_awards_ten_coins_once_even_after_repeated_reads(player, mode, completion):
    match, gary, resolve = winning_match(player, mode, completion)

    won = resolve()

    assert won['status'] == 'finished' and won['winner'] == 'player'
    assert won['finish_reason'] == 'fort_destroyed'
    assert any(event['type'] == 'attack' and event['health_lost'] == 2 for event in won['replay']['events'])
    assert won['coin_reward'] == {'amount': 10}
    for _ in range(3):
        assert services.get_match(player, match.id)['coin_reward'] == {'amount': 10}
    assert services.get_match(player) is None
    player.account.refresh_from_db()
    assert player.account.balance == 10
    assert list(rewards(player).values_list('amount', 'reference')) == [(10, str(match.id))]
    gary.refresh_from_db()
    assert (gary.matches, gary.wins, gary.xp) == (1, 1, 2)
    if mode == 'campaign':
        assert ChapterProgress.objects.get(player=player, edition_id='oddwick').completed_stages == 1


@pytest.mark.parametrize('completion', ['submit', 'expiry'])
@pytest.mark.parametrize('failure', ['wallet_save', 'wallet_event', 'match_save'])
def test_reward_failure_rolls_back_the_entire_victory_and_can_retry_once(player, monkeypatch, failure, completion):
    match, gary, resolve = winning_match(player, 'campaign', completion)
    before_state = deepcopy(match.state)
    before_deadline = match.deadline
    before_cards = list(player.cards.order_by('id').values())
    before_deck = list(player.deck)

    def fail(*_args, **_kwargs):
        raise RuntimeError('Simulated persistence failure')

    with monkeypatch.context() as patch:
        if failure == 'wallet_save':
            patch.setattr(services.Account, 'save', fail)
        elif failure == 'wallet_event':
            patch.setattr(WalletEvent.objects, 'create', fail)
        else:
            patch.setattr(Match, 'save', fail)
        with pytest.raises(RuntimeError, match='Simulated persistence failure'):
            resolve()

    match.refresh_from_db()
    player.refresh_from_db()
    player.account.refresh_from_db()
    assert match.status == 'active' and match.finished_at is None
    assert match.state == before_state and match.deadline == before_deadline
    assert player.deck == before_deck
    assert list(player.cards.order_by('id').values()) == before_cards
    assert player.account.balance == 0
    assert not rewards(player).exists()
    assert not ChapterProgress.objects.filter(player=player).exists()

    assert resolve()['coin_reward'] == {'amount': 10}
    assert services.get_match(player, match.id)['coin_reward'] == {'amount': 10}
    player.account.refresh_from_db()
    gary.refresh_from_db()
    assert player.account.balance == 10
    assert list(rewards(player).values_list('amount', 'reference')) == [(10, str(match.id))]
    assert (gary.matches, gary.wins, gary.xp) == (1, 1, 2)


@pytest.mark.parametrize('headroom,expected', [(10, 10), (3, 3), (0, 0)])
def test_victory_rewards_respect_protocol_balance_cap_without_overcredit(player, headroom, expected):
    player.account.balance = services.MAX_COINS - headroom
    player.account.save(update_fields=['balance'])
    match, _gary, resolve = winning_match(player)

    result = resolve()

    assert result['status'] == 'finished' and result['winner'] == 'player'
    assert result['coin_reward'] == ({'amount': expected} if expected else None)
    services.get_match(player, match.id)
    player.account.refresh_from_db()
    assert player.account.balance == services.MAX_COINS
    expected_events = [(expected, str(match.id))] if expected else []
    assert list(rewards(player).values_list('amount', 'reference')) == expected_events

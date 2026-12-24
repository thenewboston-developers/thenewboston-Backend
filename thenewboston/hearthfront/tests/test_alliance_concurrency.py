"""Real row-lock checks for shared money and exclusive war participation."""

from uuid import uuid4

import pytest
from django.db import connection

from thenewboston.hearthfront import alliance_wars, alliances, services
from thenewboston.hearthfront.alliance_models import (
    Alliance,
    AllianceJoinRequest,
    AllianceMembership,
    AllianceMutation,
    AllianceWar,
    WarBattle,
)
from thenewboston.hearthfront.models import Card, Match, WalletEvent
from thenewboston.hearthfront.tests.helpers import create_player
from thenewboston.hearthfront.tests.test_concurrency import race

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def postgres_only():
    if connection.vendor != 'postgresql':
        pytest.skip('Shared bank races require PostgreSQL row locks.')


def make_alliance(name, *, ready=False, bank=600):
    player = create_player(name, 'Alliance!Testing!493')
    services.grant_coins(name, 2000)
    created = alliances.create(player, name)['alliance']
    alliance = Alliance.objects.get(pk=created['id'])
    alliances.bank(player, alliance.id, direction='deposit', kind='coins', amount=bank, request_id=str(uuid4()))
    if ready:
        alliances.set_stance(player, alliance.id, 'ready')
    return player, alliance


def total_coins(*players):
    return sum(services.me(player)['account']['balance'] for player in players) + sum(
        Alliance.objects.values_list('bank_coins', flat=True)
    )


def test_parallel_bank_withdrawals_cannot_overdraw_or_mint():
    player, alliance = make_alliance('BankRacer')
    before = total_coins(player)
    outcomes = race(
        [
            lambda: alliances.bank(
                player, alliance.id, direction='withdraw', kind='coins', amount=500, request_id=str(uuid4())
            ),
            lambda: alliances.bank(
                player, alliance.id, direction='withdraw', kind='coins', amount=500, request_id=str(uuid4())
            ),
        ]
    )
    assert sorted(outcomes) == ['rejected', 'success']
    alliance.refresh_from_db()
    assert alliance.bank_coins == 100
    assert total_coins(player) == before


def test_concurrent_retry_of_same_withdrawal_credits_only_once():
    player, alliance = make_alliance('RetryRacer')
    before = total_coins(player)
    request_id = str(uuid4())

    def operation():
        return alliances.bank(
            player, alliance.id, direction='withdraw', kind='coins', amount=500, request_id=request_id
        )

    assert race([operation, operation]) == ['success', 'success']
    alliance.refresh_from_db()
    assert alliance.bank_coins == 100
    assert AllianceMutation.objects.filter(player=player, request_id=request_id).count() == 1
    assert WalletEvent.objects.filter(player=player, kind='alliance_bank', amount=500).count() == 1
    assert total_coins(player) == before


def test_two_declarations_cannot_capture_the_same_ready_alliance():
    first, first_alliance = make_alliance('FirstArmy', ready=True)
    defender, defended = make_alliance('DefendedArmy', ready=True)
    other, other_alliance = make_alliance('OtherArmy', ready=True)
    outcomes = race(
        [
            lambda: alliance_wars.declare_war(first, defended.id),
            lambda: alliance_wars.declare_war(other, defended.id),
        ]
    )
    assert sorted(outcomes) == ['rejected', 'success']
    assert AllianceWar.objects.filter(status='active').count() == 1
    assert Alliance.objects.filter(state='war').count() == 2
    assert total_coins(first, defender, other) == 6000


def test_two_players_cannot_claim_one_defender():
    first, attackers = make_alliance('FirstFighter', ready=True)
    second = create_player('SecondFighter', 'Alliance!Testing!493')
    request = alliances.request_join(second, attackers.id)['request']
    alliances.resolve_request(first, attackers.id, request['id'], 'accept')
    defender, defended = make_alliance('OnlyDefender', ready=True)
    war = alliance_wars.declare_war(first, defended.id)
    outcomes = race(
        [
            lambda: alliance_wars.start_battle(first, war['id'], defender.id),
            lambda: alliance_wars.start_battle(second, war['id'], defender.id),
        ]
    )
    assert sorted(outcomes) == ['rejected', 'success']
    assert WarBattle.objects.filter(status='active').count() == 1
    assert AllianceMembership.objects.filter(alliance=attackers).count() == 2


def test_concurrent_finishes_settle_bank_once_without_battle_rewards():
    winner, winners = make_alliance('LootWinner', ready=True, bank=700)
    loser, losers = make_alliance('LootLoser', ready=True, bank=900)
    war = alliance_wars.declare_war(winner, losers.id)
    battle = alliance_wars.start_battle(winner, war['id'], loser.id)
    before = total_coins(winner, loser)

    def operation():
        return alliance_wars.concede_battle(loser, battle['id'])

    assert race([operation, operation]) == ['success', 'success']
    winners.refresh_from_db()
    losers.refresh_from_db()
    assert winners.bank_coins == 1600
    assert losers.bank_coins == 0
    assert total_coins(winner, loser) == before
    assert AllianceWar.objects.filter(status='finished', winner=winners).count() == 1
    assert not WalletEvent.objects.filter(kind='battle_reward').exists()


def test_concurrent_empty_alliance_rejoins_restore_membership_only_once():
    player, alliance = make_alliance('ReturningMember')
    before = total_coins(player)
    alliances.leave(player, alliance.id)
    outcomes = race(
        [
            lambda: alliances.request_join(player, alliance.id),
            lambda: alliances.request_join(player, alliance.id),
        ]
    )
    assert sorted(outcomes) == ['rejected', 'success']
    assert alliance.memberships.count() == 1
    assert alliance.events.filter(kind='rejoined', actor=player).count() == 1
    alliance.refresh_from_db()
    assert alliance.bank_coins == 600
    assert total_coins(player) == before


def test_creation_and_acceptance_cannot_leave_two_memberships_or_pending_offers():
    host, alliance = make_alliance('InvitationHost')
    applicant = create_player('CreatingApplicant', 'Alliance!Testing!493')
    invitation = alliances.invite(host, alliance.id, applicant.user.username)['request']
    outcomes = race(
        [
            lambda: alliances.create(applicant, 'Created while accepting'),
            lambda: alliances.resolve_request(applicant, alliance.id, invitation['id'], 'accept'),
        ]
    )
    assert sorted(outcomes) == ['rejected', 'success']
    assert AllianceMembership.objects.filter(player=applicant).count() == 1
    assert not AllianceJoinRequest.objects.filter(player=applicant, status='pending').exists()


def test_withdrawal_and_approval_resolve_one_application_only_once():
    host, alliance = make_alliance('ApplicationHost')
    applicant = create_player('WithdrawingApplicant', 'Alliance!Testing!493')
    application = alliances.request_join(applicant, alliance.id)['request']
    outcomes = race(
        [
            lambda: alliances.resolve_request(applicant, alliance.id, application['id'], 'withdraw'),
            lambda: alliances.resolve_request(host, alliance.id, application['id'], 'accept'),
        ]
    )
    assert sorted(outcomes) == ['rejected', 'success']
    request = AllianceJoinRequest.objects.get(pk=application['id'])
    assert request.status in {'accepted', 'withdrawn'}
    assert AllianceMembership.objects.filter(player=applicant).exists() == (request.status == 'accepted')


def test_deck_save_racing_incoming_battle_uses_one_complete_selection():
    attacker, attackers = make_alliance('SharedDeckAttacker', ready=True)
    defender, defenders = make_alliance('SharedDeckDefender', ready=True)
    war = alliance_wars.declare_war(attacker, defenders.id)
    old_ids = list(defender.deck)
    item = Card.objects.create(owner=defender, definition_id='ward')
    new_ids = [str(item.pk), *old_ids[:-1]]
    outcomes = race(
        [
            lambda: services.save_deck(defender, new_ids),
            lambda: alliance_wars.start_battle(attacker, war['id'], defender.id),
        ]
    )
    assert outcomes == ['success', 'success']
    defender.refresh_from_db()
    assert defender.deck == new_ids
    battle = WarBattle.objects.get(war_id=war['id'])
    cards = list(alliance_wars._cards({'sides': {'opponent': battle.state['sides']['opponent']}}))
    prefix = f'war-{war["id"]}-{defender.pk}-'
    used_ids = {card['id'].removeprefix(prefix) for card in cards}
    assert used_ids in [set(old_ids), set(new_ids)]
    assert len(cards) == 24


def test_campaign_consumption_and_incoming_war_start_cannot_deadlock_or_leave_partial_deck():
    attacker, attackers = make_alliance('ConsumingAttacker', ready=True)
    defender, defenders = make_alliance('ConsumingDefender', ready=True)
    war = alliance_wars.declare_war(attacker, defenders.id)
    item = Card.objects.create(owner=defender, definition_id='ward')
    services.save_deck(defender, [str(item.pk), *defender.deck[:-1]])
    started = services.start_match(defender)
    match = Match.objects.get(pk=started['id'])
    board = match.state['sides']['player']
    for zone in ('hand', 'deck'):
        consumed = next((card for card in board[zone] if card['id'] == str(item.pk)), None)
        if consumed:
            board[zone].remove(consumed)
            board['spent'].append(consumed)
            break
    match.save(update_fields=['state'])
    outcomes = race(
        [
            lambda: services.concede_match(defender, match.id),
            lambda: alliance_wars.start_battle(attacker, war['id'], defender.id),
        ]
    )
    assert outcomes == ['success', 'success']
    defender.refresh_from_db()
    assert len(defender.deck) == 24 and str(item.pk) not in defender.deck
    assert defender.deck_refill['removed_cards'] == [{'id': str(item.pk), 'name': 'Ward'}]
    battle = WarBattle.objects.get(war_id=war['id'])
    assert len(list(alliance_wars._cards({'sides': {'opponent': battle.state['sides']['opponent']}}))) == 24
    assert Match.objects.get(pk=match.pk).status == 'finished'


def test_campaign_consumption_racing_deck_save_preserves_new_selection():
    player, _ = make_alliance('EditingWhileConsuming')
    consumed = Card.objects.create(owner=player, definition_id='ward')
    replacement = Card.objects.create(owner=player, definition_id='healing-potion')
    original = list(player.deck)
    services.save_deck(player, [str(consumed.pk), *original[:-1]])
    started = services.start_match(player)
    match = Match.objects.get(pk=started['id'])
    board = match.state['sides']['player']
    for zone in ('hand', 'deck'):
        card = next((card for card in board[zone] if card['id'] == str(consumed.pk)), None)
        if card:
            board[zone].remove(card)
            board['spent'].append(card)
            break
    match.save(update_fields=['state'])
    latest = [str(replacement.pk), *original[:-1]]
    assert race(
        [
            lambda: services.concede_match(player, match.id),
            lambda: services.save_deck(player, latest),
        ]
    ) == ['success', 'success']
    player.refresh_from_db()
    assert player.deck == latest

"""Membership, conserved bank assets, and war-deck setup."""

import json
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.test import Client
from django.utils import timezone

from thenewboston.hearthfront import alliances, catalog, crafting, services
from thenewboston.hearthfront.alliance_models import (
    Alliance,
    AllianceJoinRequest,
    AllianceMembership,
    AllianceMutation,
    CraftInventory,
    CraftProject,
)
from thenewboston.hearthfront.models import Card, Listing, Match, PlayerCrest, PlayerImage, WalletEvent
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db


@pytest.fixture
def players():
    result = [create_player(name, 'Alliance!Castle!37291') for name in ('Founder', 'Member', 'Outsider')]
    for player in result:
        services.grant_coins(player.user.username, 5000)
    return result


@pytest.fixture
def team(players):
    result = alliances.create(players[0], 'The Unlikely Brigade')
    alliance = Alliance.objects.get(pk=result['alliance']['id'])
    request = alliances.request_join(players[1], alliance.pk)['request']
    alliances.resolve_request(players[0], alliance.pk, request['id'], 'accept')
    return alliance


def move(player, team, direction='deposit', kind='coins', amount=200, **kwargs):
    return alliances.bank(
        player,
        team.pk,
        direction=direction,
        kind=kind,
        amount=amount,
        request_id=kwargs.pop('request_id', str(uuid4())),
        **kwargs,
    )


def test_every_member_can_manage_and_withdraw_but_nonmembers_cannot(players, team):
    founder, member, outsider = players
    move(founder, team, amount=400)
    move(member, team, direction='withdraw', amount=75)
    assert services.me(member)['account']['balance'] == 5075
    invitation = alliances.invite(member, team.pk, outsider.user.username)['request']
    with pytest.raises(services.GameError):
        alliances.resolve_request(founder, team.pk, invitation['id'], 'accept')
    alliances.resolve_request(outsider, team.pk, invitation['id'], 'accept')
    assert team.memberships.count() == 3
    assert team.events.filter(kind='bank_withdraw', actor=member).exists()


def test_requests_wait_during_war_and_any_member_can_accept_afterwards(players, team):
    request = alliances.request_join(players[2], team.pk)['request']
    team.state = 'war'
    team.save()
    with pytest.raises(services.GameError, match='wait'):
        alliances.resolve_request(players[1], team.pk, request['id'], 'accept')
    assert AllianceJoinRequest.objects.get(pk=request['id']).status == 'pending'
    team.state = 'peaceful'
    team.save()
    alliances.resolve_request(players[1], team.pk, request['id'], 'accept')
    assert team.memberships.filter(player=players[2]).exists()


def test_bank_reserve_and_war_lock_apply_to_every_member_and_direction(players, team):
    move(players[0], team, amount=500)
    alliances.set_stance(players[1], team.pk, 'ready')
    move(players[1], team, direction='withdraw', amount=300)
    with pytest.raises(services.GameError, match='reserve'):
        move(players[0], team, direction='withdraw', amount=1)
    team.refresh_from_db()
    team.state = 'war'
    team.save()
    for direction in ('deposit', 'withdraw'):
        with pytest.raises(services.GameError, match='locked'):
            move(players[0], team, direction=direction, amount=1)
    team.refresh_from_db()
    assert team.bank_coins == 200


def test_bank_idempotency_and_conflicting_request_keys(players, team):
    key = str(uuid4())
    move(players[0], team, amount=250, request_id=key)
    assert move(players[0], team, amount=250, request_id=key)['replayed']
    with pytest.raises(services.GameError, match='different'):
        move(players[0], team, amount=251, request_id=key)
    team.refresh_from_db()
    assert team.bank_coins == 250
    assert WalletEvent.objects.filter(kind='alliance_bank').count() == 1
    assert AllianceMutation.objects.count() == 1


def test_bank_failure_rolls_back_coins_ledger_and_mutation_receipt(players, team):
    key = str(uuid4())
    with patch(
        'thenewboston.hearthfront.alliances.event', side_effect=services.GameError('Simulated downstream failure')
    ):
        with pytest.raises(services.GameError):
            move(players[0], team, request_id=key)
    team.refresh_from_db()
    assert team.bank_coins == 0
    assert services.me(players[0])['account']['balance'] == 5000
    assert not WalletEvent.objects.filter(kind='alliance_bank').exists()
    assert not AllianceMutation.objects.exists()
    move(players[0], team, request_id=key)
    team.refresh_from_db()
    assert team.bank_coins == 200


@pytest.mark.parametrize('amount', [True, False, 0, -1, 2.5, '5', [], {}, 9_007_199_254_740_992])
def test_bank_rejects_nonwhole_or_unsafe_coin_quantities(players, team, amount):
    with pytest.raises(services.GameError):
        move(players[0], team, amount=amount)
    team.refresh_from_db()
    assert team.bank_coins == 0


def test_materials_and_items_move_without_duplicating_cards(players, team):
    crafting.buy_supplies(players[0], 'herbs', 4, str(uuid4()))
    move(players[0], team, kind='material', amount=3, material_id='herbs')
    move(players[1], team, 'withdraw', 'material', 2, material_id='herbs')
    assert CraftInventory.objects.get(player=players[0]).materials == {'herbs': 1}
    assert CraftInventory.objects.get(player=players[1]).materials == {'herbs': 2}
    item = Card.objects.create(owner=players[0], definition_id='healing-potion')
    key = str(uuid4())
    move(players[0], team, kind='item', amount=1, card_id=str(item.pk), request_id=key)
    move(players[0], team, kind='item', amount=1, card_id=str(item.pk), request_id=key)
    item.refresh_from_db()
    assert item.destroyed_at is not None
    move(players[1], team, 'withdraw', 'item', 1, definition_id='healing-potion')
    assert players[1].cards.filter(definition_id='healing-potion', destroyed_at__isnull=True).count() == 1
    team.refresh_from_db()
    assert team.items == {}


def test_deposit_rejects_characters_starters_listings_and_active_campaign_items(players, team):
    for card in (
        players[0].cards.first(),
        Card.objects.create(owner=players[0], definition_id='gary-the-gnome'),
        Card.objects.create(owner=players[0], definition_id='healing-potion', starter=True),
    ):
        with pytest.raises(services.GameError):
            move(players[0], team, kind='item', amount=1, card_id=str(card.pk))
    item = Card.objects.create(owner=players[0], definition_id='healing-potion')
    listing = Listing.objects.create(card=item, seller=players[0], price=10)
    with pytest.raises(services.GameError, match='listing'):
        move(players[0], team, kind='item', amount=1, card_id=str(item.pk))
    listing.status = 'cancelled'
    listing.save()
    Match.objects.create(player=players[0], state={}, deadline=timezone.now(), card_ids=[str(item.pk)])
    with pytest.raises(services.GameError, match='campaign'):
        move(players[0], team, kind='item', amount=1, card_id=str(item.pk))
    item.refresh_from_db()
    assert item.destroyed_at is None


def test_bank_item_withdrawal_requires_crest_and_rolls_back(players, team):
    definition = next(
        d for d in catalog.CARD_DEFINITIONS.values() if d['type'] == 'item' and d['edition_id'] != 'hearthlands'
    )
    team.items = {definition['definition_id']: 1}
    team.save()
    with pytest.raises(services.GameError, match='Complete'):
        move(players[0], team, 'withdraw', 'item', 1, definition_id=definition['definition_id'])
    team.refresh_from_db()
    assert team.items[definition['definition_id']] == 1
    PlayerCrest.objects.create(player=players[0], edition_id=definition['edition_id'])
    move(players[0], team, 'withdraw', 'item', 1, definition_id=definition['definition_id'])


def test_ready_and_member_admission_use_shared_deck_with_automatic_refill(players, team):
    move(players[0], team)
    alliances.set_stance(players[1], team.pk, 'ready')
    assert len(AllianceMembership.objects.get(player=players[0]).war_deck) == 24
    players[0].deck = []
    players[0].save(update_fields=['deck'])
    detail = alliances.update_war_deck(players[0], team.pk)['alliance']
    assert detail['current_deck_size'] == 24
    assert len(detail['deck_refill']['added_cards']) == 24
    request = alliances.request_join(players[2], team.pk)['request']
    players[2].deck = []
    players[2].save(update_fields=['deck'])
    alliances.resolve_request(players[1], team.pk, request['id'], 'accept')
    players[2].refresh_from_db()
    assert team.memberships.filter(player=players[2]).exists()
    assert len(players[2].deck) == 24


def test_last_member_leaving_ready_keeps_bank_exposed_during_exit(players):
    team = Alliance.objects.get(pk=alliances.create(players[0], 'Lonely keep')['alliance']['id'])
    move(players[0], team)
    alliances.set_stance(players[0], team.pk, 'ready')
    alliances.leave(players[0], team.pk)
    team.refresh_from_db()
    assert team.state == 'ready' and team.peace_at > timezone.now()
    assert not team.memberships.exists()


def test_api_authentication_payload_errors_and_request_id_are_enforced(players, team):
    client = Client()
    assert client.get('/api/hearthfront/alliances').status_code == 401
    client.force_login(players[0].user)
    assert client.get('/api/hearthfront/alliances').json()['player_id'] == players[0].pk
    url = f'/api/hearthfront/alliances/{team.pk}/bank'
    data = {'direction': 'deposit', 'kind': 'coins', 'amount': 20}
    assert client.post(url, json.dumps(data), content_type='application/json').status_code == 400
    data['request_id'] = str(uuid4())
    assert client.post(url, json.dumps(data), content_type='application/json').status_code == 200
    data.update(kind='material', material_id=[], request_id=str(uuid4()))
    assert client.post(url, json.dumps(data), content_type='application/json').status_code == 400


def test_api_csrf_nonmember_and_post_leave_bank_actions(players, team):
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(players[0].user)
    assert (
        csrf_client.post(
            '/api/hearthfront/alliances', json.dumps({'name': 'Forbidden'}), content_type='application/json'
        ).status_code
        == 403
    )
    client = Client()
    client.force_login(players[2].user)
    response = client.post(
        f'/api/hearthfront/alliances/{team.pk}/bank',
        json.dumps(
            {
                'direction': 'withdraw',
                'kind': 'coins',
                'amount': 1,
                'request_id': str(uuid4()),
            }
        ),
        content_type='application/json',
    )
    assert response.status_code == 403
    alliances.leave(players[0], team.pk)
    client.force_login(players[0].user)
    response = client.post(
        f'/api/hearthfront/alliances/{team.pk}/bank',
        json.dumps({'direction': 'withdraw', 'kind': 'coins', 'amount': 1, 'request_id': str(uuid4())}),
        content_type='application/json',
    )
    assert response.status_code == 403


def test_member_war_cooldown_cannot_make_ready_alliance_immune(players, team):
    from datetime import timedelta

    from thenewboston.hearthfront.alliance_models import AllianceWar, WarParticipant

    other = Alliance.objects.create(name='Historical enemy', name_key='historical enemy')
    old_war = AllianceWar.objects.create(
        attacker=team, defender=other, declared_by=players[0], status='finished', deadline=timezone.now()
    )
    WarParticipant.objects.create(
        war=old_war, alliance=team, player=players[0], cooldown_until=timezone.now() + timedelta(hours=24)
    )
    move(players[0], team)
    with pytest.raises(services.GameError, match='cooldown'):
        alliances.set_stance(players[1], team.pk, 'ready')
    team.refresh_from_db()
    assert team.state == 'peaceful'
    alliances.leave(players[0], team.pk)
    alliances.set_stance(players[1], team.pk, 'ready')
    request = alliances.request_join(players[0], team.pk)['request']
    with pytest.raises(services.GameError, match='cooldown'):
        alliances.resolve_request(players[1], team.pk, request['id'], 'accept')
    assert not team.memberships.filter(player=players[0]).exists()


def test_item_deposit_failure_restores_physical_card_and_saved_deck(players, team):
    item = Card.objects.create(owner=players[0], definition_id='healing-potion')
    players[0].deck = players[0].deck[:-1] + [str(item.pk)]
    players[0].save()
    original = list(players[0].deck)
    with patch(
        'thenewboston.hearthfront.alliances.event', side_effect=services.GameError('Transaction log unavailable')
    ):
        with pytest.raises(services.GameError):
            move(players[0], team, kind='item', amount=1, card_id=str(item.pk))
    item.refresh_from_db()
    players[0].refresh_from_db()
    team.refresh_from_db()
    assert item.destroyed_at is None
    assert players[0].deck == original
    assert team.items == {}


def test_last_member_recovers_existing_pending_request_and_bank_through_api(players):
    founder, _, outsider = players
    alliance = Alliance.objects.get(pk=alliances.create(founder, 'Lost company')['alliance']['id'])
    move(founder, alliance, amount=400)
    alliance.materials, alliance.items = {'herbs': 3}, {'ward': 1}
    alliance.save(update_fields=['materials', 'items'])
    project = CraftProject.objects.create(
        alliance=alliance,
        created_by=founder,
        recipe_id='rage-brew',
        output_definition_id='rage-brew',
        ingredients={'herbs': 2, 'essence': 1},
        required_balance=200,
        duration_seconds=300,
        progress_seconds=40,
    )
    alliances.leave(founder, alliance.pk)
    # This is the already-stranded state produced by the original release.
    pending = AllianceJoinRequest.objects.create(alliance=alliance, player=founder)
    other = alliances.create(outsider, 'Other company')['alliance']
    other_request = alliances.request_join(founder, other['id'])['request']
    client = Client()
    client.force_login(founder.user)
    overview = client.get('/api/hearthfront/alliances').json()
    row = next(a for a in overview['alliances'] if a['id'] == str(alliance.pk))
    assert row['can_rejoin'] is True
    request_row = next(r for r in overview['invitations'] if r['id'] == str(pending.pk))
    assert request_row['can_rejoin'] is True and request_row['alliance_empty'] is True
    response = client.post(f'/api/hearthfront/alliances/{alliance.pk}/request', '{}', content_type='application/json')
    assert response.status_code == 200 and response.json()['rejoined'] is True
    assert response.json()['alliance']['mine'] is True
    pending.refresh_from_db()
    alliance.refresh_from_db()
    project.refresh_from_db()
    assert pending.status == 'accepted'
    assert AllianceJoinRequest.objects.get(pk=other_request['id']).status == 'cancelled'
    assert alliance.bank_coins == 400 and alliance.materials == {'herbs': 3} and alliance.items == {'ward': 1}
    assert project.alliance_id == alliance.pk and project.status == 'active' and project.progress_seconds == 40
    assert services.me(founder)['account']['balance'] == 4600
    assert alliance.events.filter(kind='rejoined', actor=founder).count() == 1
    move(founder, alliance, direction='withdraw', amount=400)
    assert services.me(founder)['account']['balance'] == 5000


def test_only_last_departing_member_can_reopen_not_founder_or_outsider(players, team):
    founder, last_member, outsider = players
    move(founder, team, amount=400)
    alliances.leave(founder, team.pk)
    alliances.leave(last_member, team.pk)
    for player in (founder, outsider):
        assert alliances.detail(player, team.pk)['alliance']['can_rejoin'] is False
        with pytest.raises(services.GameError, match='last member'):
            alliances.request_join(player, team.pk)
    assert not team.memberships.exists() and not team.join_requests.filter(status='pending').exists()
    assert alliances.request_join(last_member, team.pk)['rejoined'] is True
    assert team.memberships.get().player_id == last_member.pk
    team.refresh_from_db()
    assert team.bank_coins == 400


def test_rejoining_populated_alliance_still_requires_member_approval(players, team):
    alliances.leave(players[0], team.pk)
    result = alliances.request_join(players[0], team.pk)
    assert result['request']['status'] == 'pending' and not result['request']['can_rejoin']
    assert not team.memberships.filter(player=players[0]).exists()


def test_recovery_preserves_ready_exit_and_refills_shared_deck(players):
    founder = players[0]
    team = Alliance.objects.get(pk=alliances.create(founder, 'Ready return')['alliance']['id'])
    move(founder, team)
    alliances.set_stance(founder, team.pk, 'ready')
    alliances.leave(founder, team.pk)
    team.refresh_from_db()
    peace_at = team.peace_at
    founder.deck = []
    founder.save(update_fields=['deck'])
    assert alliances.request_join(founder, team.pk)['rejoined'] is True
    team.refresh_from_db()
    assert team.state == 'ready' and team.peace_at == peace_at
    founder.refresh_from_db()
    assert len(founder.deck) == 24
    assert len(team.memberships.get().war_deck) == 24
    with pytest.raises(services.GameError, match='reserve'):
        move(founder, team, direction='withdraw', amount=1)


def test_recovery_rejects_current_membership_and_active_war(players):
    founder = players[0]
    team = Alliance.objects.get(pk=alliances.create(founder, 'Empty return')['alliance']['id'])
    alliances.leave(founder, team.pk)
    team.state = 'war'
    team.save(update_fields=['state'])
    assert not alliances.detail(founder, team.pk)['alliance']['can_rejoin']
    with pytest.raises(services.GameError):
        alliances.request_join(founder, team.pk)
    team.state = 'peaceful'
    team.save(update_fields=['state'])
    alliances.create(founder, 'Already elsewhere')
    assert not alliances.detail(founder, team.pk)['alliance']['can_rejoin']
    with pytest.raises(services.GameError, match='Leave your current'):
        alliances.request_join(founder, team.pk)
    assert not team.memberships.exists()


def test_previous_invitation_can_still_admit_to_empty_alliance(players):
    founder, invited, _ = players
    team = Alliance.objects.get(pk=alliances.create(founder, 'Invited company')['alliance']['id'])
    invitation = alliances.invite(founder, team.pk, invited.user.username)['request']
    alliances.leave(founder, team.pk)
    alliances.resolve_request(invited, team.pk, invitation['id'], 'accept')
    assert team.memberships.get().player_id == invited.pk
    assert not alliances.detail(founder, team.pk)['alliance']['can_rejoin']


def test_recovery_preserves_war_cooldowns(players):
    from datetime import timedelta

    from thenewboston.hearthfront.alliance_models import AllianceWar, WarParticipant

    founder = players[0]
    team = Alliance.objects.get(pk=alliances.create(founder, 'Cooling company')['alliance']['id'])
    move(founder, team)
    alliances.set_stance(founder, team.pk, 'ready')
    alliances.leave(founder, team.pk)
    opponent = Alliance.objects.create(name='Past opponent', name_key='past opponent')
    until = timezone.now() + timedelta(hours=24)
    war = AllianceWar.objects.create(
        attacker=team, defender=opponent, declared_by=founder, status='finished', deadline=timezone.now()
    )
    WarParticipant.objects.create(war=war, alliance=team, player=founder, cooldown_until=until)
    with pytest.raises(services.GameError, match='cooldown'):
        alliances.request_join(founder, team.pk)
    assert not team.memberships.exists()
    team.state, team.cooldown_until = 'peaceful', until
    team.peace_at = team.peace_requested_at = None
    team.save(update_fields=['state', 'cooldown_until', 'peace_at', 'peace_requested_at'])
    assert alliances.request_join(founder, team.pk)['rejoined'] is True
    team.refresh_from_db()
    assert team.cooldown_until == until
    with pytest.raises(services.GameError, match='cooldown'):
        alliances.set_stance(founder, team.pk, 'ready')


def test_bank_trade_endpoints_are_removed_without_changing_bank(players, team):
    move(players[0], team, amount=300)
    client = Client()
    client.force_login(players[0].user)
    for suffix in ('trades', f'trades/{uuid4()}'):
        response = client.post(
            f'/api/hearthfront/alliances/{team.pk}/{suffix}',
            json.dumps({'offered': {'coins': 50}, 'action': 'accept', 'request_id': str(uuid4())}),
            content_type='application/json',
        )
        assert response.status_code == 404
    team.refresh_from_db()
    assert team.bank_coins == 300
    assert 'trades' not in alliances.detail(players[0], team.pk)['alliance']


def test_roster_avatars_and_shared_deck_are_available_without_setup(players, team):
    picture = PlayerImage.objects.create(player=players[0], kind='avatar', content=b'public avatar', width=1, height=1)
    detail = alliances.detail(players[0], team.pk)['alliance']
    assert detail['current_deck_size'] == 24
    assert len(detail['saved_war_deck']) == 24
    assert detail['deck_refill'] is None
    by_id = {member['player_id']: member for member in detail['members']}
    assert by_id[players[0].pk]['avatar_url'] == f'/api/hearthfront/media/{players[0].pk}/avatar/{picture.version}'
    assert by_id[players[1].pk]['avatar_url'] is None
    detail = alliances.update_war_deck(players[0], team.pk)['alliance']
    assert len(detail['saved_war_deck']) == 24
    assert {card['id'] for card in detail['saved_war_deck']} == set(players[0].deck)
    other = alliances.detail(players[1], team.pk)['alliance']
    assert len(other['saved_war_deck']) == 24
    assert {member['deck_size'] for member in other['members']} == {24}
    outsider = alliances.detail(players[2], team.pk)['alliance']
    assert 'saved_war_deck' not in outsider and 'current_deck_size' not in outsider

"""The job board: rewards set aside when a job is posted, paid out as its goods arrive, and returned when it closes
unfinished."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import transaction
from freezegun import freeze_time
from model_bakery import baker

from thenewboston.notifications.models import Notification
from thenewboston.tribes import services
from thenewboston.tribes.accounting import held_balances, verify_accounting
from thenewboston.tribes.models import ActionReceipt, MoneyEntry, TournamentParticipant
from thenewboston.tribes.rules import CONTRACT_LIMIT

from .test_gameplay import activity, give_goods
from .test_integrity import action, client_for, snapshot

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def streamed(monkeypatch):
    monkeypatch.setattr(Notification, 'stream', lambda notification: None)


def post(game, owner='alice', *, expected=200, **fields):
    """Post a job and answer it as the board shows it, or the refusal."""
    fields.setdefault('lines', [{'item': 'lumber', 'quantity': 500, 'reward': 250}])
    state = action(game[owner], game['tournament'], 'post_contract', expected=expected, **fields)
    return state if expected != 200 else state['contracts'][-1]


def deliver(game, owner, contract, quantity, *, item='lumber', account='personal', expected=200, **fields):
    return action(
        game[owner],
        game['tournament'],
        'deliver_contract',
        contract_id=contract['id'],
        item=item,
        quantity=quantity,
        account=account,
        expected=expected,
        **fields,
    )


def said(refusal):
    """The reason an action was refused."""
    return str(refusal[0]['message'])


def job(state, contract):
    return next(row for row in state['contracts'] if row['id'] == contract['id'])


def country(game, state, owner='alice'):
    return next(tribe for tribe in state['tribes'] if tribe['id'] == game[f'{owner}_tribe'])


def stock(game, owner, **goods):
    """Put goods in a country's warehouse or food store."""
    tournament = game['tournament']
    tournament.refresh_from_db()
    tribe = next(row for row in tournament.state['tribes'] if row['id'] == game[f'{owner}_tribe'])
    tribe['inventory'].update(goods)
    tournament.save(update_fields=['state'])


def balance(game, owner):
    game[f'{owner}_wallet'].refresh_from_db()
    return game[f'{owner}_wallet'].balance


def escrow(game):
    game['tournament'].refresh_from_db()
    return held_balances(game['tournament'])['contract_escrow']


def join(game, owner, username):
    """A second citizen of a country, with a wallet of their own."""
    tournament = game['tournament']
    tournament.refresh_from_db()
    user = baker.make('users.User', username=username, is_active=True)
    baker.make('wallets.Wallet', balance=100, currency=game['alice_wallet'].currency, owner=user)
    services._player(tournament.state, user)
    tribe = next(row for row in tournament.state['tribes'] if row['id'] == game[f'{owner}_tribe'])
    tribe['members'].append({'id': user.pk, 'username': user.username})
    tribe['shelter'] += 1
    TournamentParticipant.objects.create(tournament=tournament, user=user)
    tournament.save(update_fields=['state'])
    return user


def test_posting_a_job_sets_its_whole_reward_aside_and_shows_it_to_everyone(active_game):
    game = active_game
    alice_id = game['alice_wallet'].owner_id
    contract = post(game)
    assert contract == {
        'id': contract['id'],
        'title': 'Supply 500 lumber',
        'user_id': alice_id,
        'username': game['alice_wallet'].owner.username,
        'avatar': None,
        'tribe_id': game['alice_tribe'],
        'account': 'personal',
        'lines': [{'item': 'lumber', 'quantity': 500, 'reward': 250, 'delivered': 0, 'paid': 0}],
        'suppliers': [],
        'status': 'open',
        'created_at': contract['created_at'],
        'closed_at': None,
        'refunded': 0,
        'reward': 250,
        'paid': 0,
    }
    assert balance(game, 'alice') == 750
    assert escrow(game) == 250
    assert MoneyEntry.objects.get(tournament=game['tournament'], reason='contract_escrow').amount == 250
    # Another country reads the same job, and so does someone who is not signed in
    assert job(snapshot(game['bob'], game['tournament']), contract) == contract
    assert job(snapshot(client_for(), game['tournament']), contract) == contract
    assert activity(game)[-1] == (
        'posted the job “Supply 500 lumber” on the job board: 250 TNB for 500 lumber, set aside from their wallet.'
    )
    assert snapshot(game['alice'], game['tournament'])['catalog']['contracts'] == {
        'max_lines': 5,
        'max_open': 20,
        'title_length': 60,
    }


def test_a_job_takes_the_name_its_poster_gives_it_or_one_made_from_its_goods(active_game):
    game = active_game
    named = post(
        game, title='  Materials for the   university  ', lines=[{'item': 'stone', 'quantity': 5, 'reward': 5}]
    )
    assert named['title'] == 'Materials for the university'
    assert post(game, lines=[{'item': 'axe', 'quantity': 1, 'reward': 9}])['title'] == 'Supply an axe'
    lines = [{'item': item, 'quantity': 10, 'reward': 10} for item in ('lumber', 'stone_block', 'iron_ingot')]
    assert post(game, lines=lines)['title'] == 'Supply lumber, stone blocks and iron ingots'
    lines += [{'item': 'coal', 'quantity': 10, 'reward': 10}, {'item': 'wheat', 'quantity': 10, 'reward': 10}]
    assert post(game, lines=lines)['title'] == 'Supply lumber, stone blocks and 3 more goods'
    post(game, title='x' * 61, expected=400)


def test_each_delivery_is_paid_its_share_at_once_and_the_goods_reach_the_poster(active_game):
    game = active_game
    bob_id = game['bob_wallet'].owner_id
    contract = post(game, lines=[{'item': 'lumber', 'quantity': 80, 'reward': 200}])
    give_goods(game, 'bob', lumber=60)
    state = deliver(game, 'bob', contract, 20)
    assert state['viewer']['inventory']['lumber'] == 40
    assert state['viewer']['wallet_balance'] == balance(game, 'bob') == 1050
    assert escrow(game) == 150
    assert job(state, contract)['lines'] == [
        {'item': 'lumber', 'quantity': 80, 'reward': 200, 'delivered': 20, 'paid': 50}
    ]
    assert job(state, contract)['paid'] == 50
    assert snapshot(game['alice'], game['tournament'])['viewer']['inventory']['lumber'] == 20
    # A second delivery by the same player is added to their first
    state = deliver(game, 'bob', contract, 30)
    assert job(state, contract)['suppliers'] == [
        {
            'user_id': bob_id,
            'username': game['bob_wallet'].owner.username,
            'avatar': None,
            'tribe_id': game['bob_tribe'],
            'account': 'personal',
            'item': 'lumber',
            'quantity': 50,
            'paid': 125,
        }
    ]
    assert job(state, contract)['status'] == 'open'
    assert MoneyEntry.objects.filter(tournament=game['tournament'], reason='contract_payment').count() == 2
    poster = game['alice_wallet'].owner.username
    assert activity(game, 'bob')[-1] == (
        f'delivered 30 lumber from their pack for {poster}’s job “Supply 80 lumber” and was paid 75 TNB.'
    )
    assert (
        activity(game)[-1]
        == f'delivered 30 lumber for {poster}’s job “Supply 80 lumber” and was paid 75 TNB of its reward.'
    )


def test_a_reward_smaller_than_the_goods_is_paid_in_whole_tnb_and_always_in_full(active_game):
    game = active_game
    contract = post(game, lines=[{'item': 'coal', 'quantity': 9, 'reward': 4}])
    give_goods(game, 'bob', coal=9)
    # One coal earns four ninths of a TNB: too little to be paid, so it is not taken for nothing
    refusal = deliver(game, 'bob', contract, 1, item='coal', expected=400)
    assert said(refusal) == '1 coal is too little to be paid for. Deliver at least 3 coal.'
    assert balance(game, 'bob') == 1000
    paid = []
    for quantity in (3, 2, 4):
        state = deliver(game, 'bob', contract, quantity, item='coal')
        paid.append(job(state, contract)['paid'])
    # 3 of 9 earn 1.33, 5 of 9 earn 2.22 and the last coal brings the rest of the reward
    assert paid == [1, 2, 4]
    assert balance(game, 'bob') == 1004
    assert job(state, contract)['status'] == 'completed'
    assert job(state, contract)['closed_at'] is not None
    assert escrow(game) == 0
    assert activity(game)[-1] == (
        'The job “Supply 9 coal” is complete. Everything it asked for was delivered and its 4 TNB is paid out.'
    )
    # A finished job takes nothing more
    give_goods(game, 'bob', coal=5)
    deliver(game, 'bob', contract, 1, item='coal', expected=400)
    action(game['alice'], game['tournament'], 'cancel_contract', contract_id=contract['id'], expected=400)


def test_a_country_posts_from_its_treasury_and_its_own_citizens_may_do_the_work(active_game):
    game = active_game
    action(game['alice'], game['tournament'], 'treasury_deposit', amount=400)
    contract = post(game, account='tribe', lines=[{'item': 'stone', 'quantity': 100, 'reward': 300}])
    state = snapshot(game['alice'], game['tournament'])
    assert country(game, state)['treasury'] == 100
    assert balance(game, 'alice') == 600
    assert activity(game)[-1].endswith('300 TNB for 100 stone, set aside from the treasury.')
    # The country's own stores cannot fill its own job
    stock(game, 'alice', stone=50)
    refusal = deliver(game, 'alice', contract, 10, item='stone', account='tribe', expected=400)
    assert 'Deliver from your pack' in str(refusal)
    # A citizen works for the country from their own pack and is paid from what the country set aside
    give_goods(game, 'alice', stone=40)
    state = deliver(game, 'alice', contract, 40, item='stone')
    assert state['viewer']['wallet_balance'] == 720
    assert country(game, state)['inventory']['stone'] == 90
    assert country(game, state)['treasury'] == 100
    # Another country supplies it from its warehouse, and its treasury is paid
    stock(game, 'bob', stone=60)
    state = deliver(game, 'bob', contract, 60, item='stone', account='tribe')
    assert country(game, state, 'bob')['treasury'] == 180
    assert country(game, state, 'bob')['inventory']['stone'] == 0
    assert balance(game, 'bob') == 1000
    assert job(state, contract)['status'] == 'completed'
    assert activity(game, 'bob')[-1] == (
        'delivered 60 stone from the warehouse for United States’s job “Supply 100 stone” '
        'and earned the treasury 180 TNB.'
    )
    records = activity(game)
    assert (
        records[-2] == 'delivered 60 stone for the country’s job “Supply 100 stone” and was paid 180 TNB of its reward.'
    )
    assert records[-1].startswith('The job “Supply 100 stone” is complete.')
    game['tournament'].refresh_from_db()
    verify_accounting(game['tournament'])


def test_taking_a_job_down_returns_only_what_it_has_not_paid(active_game):
    game = active_game
    contract = post(game, lines=[{'item': 'lumber', 'quantity': 100, 'reward': 100}])
    give_goods(game, 'bob', lumber=30)
    deliver(game, 'bob', contract, 30)
    # Nobody else takes down a player's own job
    action(game['bob'], game['tournament'], 'cancel_contract', contract_id=contract['id'], expected=403)
    state = action(game['alice'], game['tournament'], 'cancel_contract', contract_id=contract['id'])
    closed = job(state, contract)
    assert (closed['status'], closed['refunded'], closed['paid']) == ('cancelled', 70, 30)
    assert balance(game, 'alice') == 970
    assert balance(game, 'bob') == 1030
    assert escrow(game) == 0
    assert MoneyEntry.objects.get(tournament=game['tournament'], reason='contract_refund').amount == -70
    assert activity(game)[-1] == (
        'took the job “Supply 100 lumber” off the job board. The 70 TNB it had not paid out went back to their wallet.'
    )
    assert said(deliver(game, 'bob', contract, 1, expected=400)) == 'This job has closed.'
    action(game['alice'], game['tournament'], 'cancel_contract', contract_id=contract['id'], expected=400)


def test_any_citizen_takes_down_a_job_of_their_country_and_nobody_else_does(active_game):
    game = active_game
    action(game['alice'], game['tournament'], 'treasury_deposit', amount=200)
    contract = post(game, account='tribe', lines=[{'item': 'fish', 'quantity': 20, 'reward': 200}])
    action(game['bob'], game['tournament'], 'cancel_contract', contract_id=contract['id'], expected=403)
    citizen = client_for(join(game, 'alice', 'job_citizen'))
    state = action(citizen, game['tournament'], 'cancel_contract', contract_id=contract['id'])
    assert job(state, contract)['status'] == 'cancelled'
    assert country(game, state)['treasury'] == 200
    assert activity(game)[-1].endswith('The 200 TNB it had not paid out went back to the treasury.')


def test_a_player_keeps_their_own_job_after_leaving_their_country(active_game):
    game = active_game
    citizen = join(game, 'alice', 'job_wanderer')
    client = client_for(citizen)
    game['wanderer'] = client
    contract = post(game, 'wanderer', lines=[{'item': 'lumber', 'quantity': 10, 'reward': 50}])
    action(game['alice'], game['tournament'], 'remove_member', user_id=citizen.pk)
    assert snapshot(client, game['tournament'])['viewer']['tribe_id'] is None
    # It stays open, still pays whoever delivers, and its goods still reach its poster's pack
    give_goods(game, 'bob', lumber=4)
    state = deliver(game, 'bob', contract, 4)
    assert job(state, contract)['paid'] == 20
    assert snapshot(client, game['tournament'])['viewer']['inventory']['lumber'] == 4
    state = action(client, game['tournament'], 'cancel_contract', contract_id=contract['id'])
    assert job(state, contract)['refunded'] == 30
    assert snapshot(client, game['tournament'])['viewer']['wallet_balance'] == 80
    # Without a country they post no new one
    post(game, 'wanderer', expected=403)


@pytest.mark.parametrize('failure', ['own', 'goods', 'room', 'funds', 'too_many', 'unknown_item', 'line'])
def test_a_refused_delivery_or_job_moves_nothing(active_game, failure):
    game = active_game
    contract = post(game, lines=[{'item': 'lumber', 'quantity': 50, 'reward': 100}])
    give_goods(game, 'bob', lumber=20)
    before = snapshot(game['bob'], game['tournament'])
    if failure == 'own':
        give_goods(game, 'alice', lumber=20)
        assert said(deliver(game, 'alice', contract, 5, expected=400)) == 'You cannot deliver to your own job.'
    elif failure == 'goods':
        assert said(deliver(game, 'bob', contract, 21, expected=400)) == 'Not enough lumber in your pack.'
    elif failure == 'room':
        # The poster's pack holds 100 and is full
        give_goods(game, 'alice', timber=95)
        before = snapshot(game['bob'], game['tournament'])
        assert said(deliver(game, 'bob', contract, 10, expected=400)) == services.NO_ROOM
    elif failure == 'funds':
        post(game, lines=[{'item': 'coal', 'quantity': 1, 'reward': 901}], expected=400)
    elif failure == 'too_many':
        deliver(game, 'bob', contract, 51, expected=400)
    elif failure == 'unknown_item':
        deliver(game, 'bob', contract, 5, item='coal', expected=400)
    else:
        for lines in (
            [],
            'lumber',
            [{'item': 'lumber', 'quantity': 1, 'reward': 1}, {'item': 'lumber', 'quantity': 2, 'reward': 2}],
            [{'item': 'catapult', 'quantity': 1, 'reward': 1}],
            [{'item': 'lumber', 'quantity': 0, 'reward': 1}],
            [{'item': 'lumber', 'quantity': 1, 'reward': 0}],
            [{'item': item, 'quantity': 1, 'reward': 1} for item in services.TRADE_ITEMS[:6]],
        ):
            post(game, lines=lines, expected=400)
    after = snapshot(game['bob'], game['tournament'])
    assert after['contracts'] == before['contracts']
    assert after['viewer']['inventory'] == before['viewer']['inventory']
    assert (balance(game, 'alice'), balance(game, 'bob'), escrow(game)) == (900, 1000, 100)
    assert not MoneyEntry.objects.filter(tournament=game['tournament'], reason='contract_payment').exists()


def test_a_job_with_several_goods_pays_each_from_its_own_reward(active_game):
    game = active_game
    contract = post(
        game,
        title='Materials for the university',
        lines=[
            {'item': 'stone_block', 'quantity': 20, 'reward': 100},
            {'item': 'iron_ingot', 'quantity': 5, 'reward': 50},
        ],
    )
    assert contract['reward'] == 150
    give_goods(game, 'bob', stone_block=20, iron_ingot=5)
    state = deliver(game, 'bob', contract, 5, item='iron_ingot')
    assert balance(game, 'bob') == 1050
    # One of its goods has all arrived. The job stays open for the other, and takes no more of the first.
    assert job(state, contract)['status'] == 'open'
    give_goods(game, 'bob', stone_block=20, iron_ingot=1)
    assert 'all the iron ingots' in str(deliver(game, 'bob', contract, 1, item='iron_ingot', expected=400))
    state = deliver(game, 'bob', contract, 20, item='stone_block')
    assert job(state, contract)['status'] == 'completed'
    assert balance(game, 'bob') == 1150
    assert [row['item'] for row in job(state, contract)['suppliers']] == ['iron_ingot', 'stone_block']


def test_a_repeated_request_posts_and_pays_once(active_game):
    game = active_game
    request_id = uuid4()
    for _ in range(2):
        state = action(
            game['alice'],
            game['tournament'],
            'post_contract',
            lines=[{'item': 'lumber', 'quantity': 10, 'reward': 40}],
            request_id=request_id,
        )
    [contract] = state['contracts']
    assert balance(game, 'alice') == 960
    give_goods(game, 'bob', lumber=10)
    request_id = uuid4()
    for _ in range(2):
        deliver(game, 'bob', contract, 5, request_id=request_id)
    assert balance(game, 'bob') == 1020
    assert ActionReceipt.objects.filter(tournament=game['tournament'], action='deliver_contract').count() == 1
    deliver(game, 'bob', contract, 6, request_id=request_id, expected=409)


def test_a_player_has_a_limited_number_of_open_jobs(active_game):
    game = active_game
    for _ in range(CONTRACT_LIMIT):
        contract = post(game, lines=[{'item': 'coal', 'quantity': 1, 'reward': 1}])
    assert said(post(game, expected=400)) == f'You may have at most {CONTRACT_LIMIT} open jobs.'
    action(game['alice'], game['tournament'], 'cancel_contract', contract_id=contract['id'])
    post(game, lines=[{'item': 'coal', 'quantity': 1, 'reward': 1}])


def test_jobs_open_at_kickoff(tribes_game):
    assert said(post(tribes_game, expected=400)) == 'Production, trading and treasury access open at kickoff.'


def test_the_end_of_the_tournament_returns_what_open_jobs_still_hold(active_game):
    game = active_game
    tournament = game['tournament']
    action(game['bob'], tournament, 'treasury_deposit', amount=300)
    personal = post(game, lines=[{'item': 'lumber', 'quantity': 10, 'reward': 100}])
    post(game, 'bob', account='tribe', lines=[{'item': 'coal', 'quantity': 10, 'reward': 200}])
    done = post(game, lines=[{'item': 'coal', 'quantity': 2, 'reward': 20}])
    give_goods(game, 'bob', lumber=4, coal=2)
    deliver(game, 'bob', personal, 4)
    deliver(game, 'bob', done, 2, item='coal')
    tournament.refresh_from_db()
    with freeze_time(tournament.ends_at + timedelta(seconds=1)):
        state = snapshot(game['alice'], tournament)
    assert state['tournament']['status'] == 'finished'
    assert [(row['status'], row['refunded']) for row in state['contracts']] == [
        ('ended', 60),
        ('ended', 200),
        ('completed', 0),
    ]
    assert job(state, personal)['closed_at'] == tournament.ends_at.isoformat()
    # Alice paid 40 and 20 for what arrived. Bob earned those and is the only citizen of a treasury of 300.
    assert balance(game, 'alice') == 940
    assert balance(game, 'bob') == 1060
    tournament.refresh_from_db()
    assert held_balances(tournament) == {'treasury': 0, 'buy_escrow': 0, 'land_escrow': 0, 'contract_escrow': 0}
    verify_accounting(tournament)


def test_the_board_keeps_the_latest_closed_jobs_beside_the_open_ones(active_game, monkeypatch):
    from thenewboston.tribes import contracts

    monkeypatch.setattr(contracts, 'CLOSED_SHOWN', 2)
    game = active_game
    posted = [post(game, lines=[{'item': 'coal', 'quantity': 1, 'reward': 1}]) for _ in range(4)]
    for contract in (posted[2], posted[0], posted[1]):
        action(game['alice'], game['tournament'], 'cancel_contract', contract_id=contract['id'])
    shown = snapshot(game['bob'], game['tournament'])['contracts']
    assert [(row['id'], row['status']) for row in shown] == [
        (posted[0]['id'], 'cancelled'),
        (posted[1]['id'], 'cancelled'),
        (posted[3]['id'], 'open'),
    ]


def test_whoever_posted_a_job_is_told_when_it_is_complete(active_game):
    game = active_game
    alice, bob = game['alice_wallet'].owner, game['bob_wallet'].owner
    contract = post(game, lines=[{'item': 'lumber', 'quantity': 10, 'reward': 30}])
    give_goods(game, 'bob', lumber=10)
    deliver(game, 'bob', contract, 4)
    assert not Notification.objects.filter(payload__notification_type='TRIBES_CONTRACT_COMPLETED').exists()
    deliver(game, 'bob', contract, 6)
    [notification] = Notification.objects.filter(payload__notification_type='TRIBES_CONTRACT_COMPLETED')
    assert notification.owner == alice
    assert notification.payload == {
        'notification_type': 'TRIBES_CONTRACT_COMPLETED',
        'tournament_id': game['tournament'].pk,
        'tournament_title': game['tournament'].title,
        'tribe': {'id': game['alice_tribe'], 'name': 'United States', 'country_code': 'US'},
        'contract_id': contract['id'],
        'title': 'Supply 10 lumber',
        'account': 'personal',
        'reward': 30,
        'finished_by': {'id': bob.pk, 'username': bob.username, 'avatar': None},
    }
    # Reading the game again tells nobody a second time
    snapshot(game['alice'], game['tournament'])
    assert Notification.objects.filter(payload__notification_type='TRIBES_CONTRACT_COMPLETED').count() == 1


def test_a_citizen_who_completes_their_own_country_s_job_is_not_told_what_they_did(active_game):
    game = active_game
    action(game['alice'], game['tournament'], 'treasury_deposit', amount=50)
    contract = post(game, account='tribe', lines=[{'item': 'stone', 'quantity': 5, 'reward': 50}])
    give_goods(game, 'alice', stone=5)
    deliver(game, 'alice', contract, 5, item='stone')
    assert not Notification.objects.filter(payload__notification_type='TRIBES_CONTRACT_COMPLETED').exists()


def test_a_wallet_that_cannot_cover_the_reward_posts_nothing(active_game):
    game = active_game
    with transaction.atomic():
        game['alice_wallet'].balance = 249
        game['alice_wallet'].save()
    assert said(post(game, expected=400)) == 'Not enough TNB in your wallet.'
    assert said(post(game, account='tribe', expected=400)) == 'Not enough TNB in the treasury.'
    assert snapshot(game['alice'], game['tournament'])['contracts'] == []
    assert escrow(game) == 0

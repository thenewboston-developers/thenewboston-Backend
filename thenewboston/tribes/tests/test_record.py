"""The country record reads as plain sentences: a player's name, then what they did."""

from datetime import timedelta

import pytest
from freezegun import freeze_time
from model_bakery import baker

from thenewboston.tribes import services, wording
from thenewboston.tribes.models import Activity
from thenewboston.tribes.rules import ITEMS

from .test_country_economy import act, add_citizen, fresh, land, resource_plot, seed_goods
from .test_membership import execute, membership_game  # noqa: F401


def record(tournament, country=1):
    """Every entry of a country's record, oldest first, as who did it, what they did and what it is about."""
    rows = Activity.objects.filter(tournament=tournament, tribe_id=country).select_related('user').order_by('pk')
    return [(row.user.username if row.user else None, row.text, row.topic) for row in rows]


def since(game, before, country=1):
    return record(game['tournament'], country)[len(before) :]


@pytest.mark.parametrize(
    ('item', 'quantity', 'expected'),
    [
        ('stone_block', 37, '37 stone blocks'),
        ('stone_block', 1, 'a stone block'),
        ('axe', 1, 'an axe'),
        ('iron_ingot', 1, 'an iron ingot'),
        ('animal_hide', 3, '3 animal hides'),
        ('fortress', 2, '2 fortresses'),
        ('quarry', 2, '2 quarries'),
        ('war_galley', 2, '2 war galleys'),
        ('lumber', 1, '1 lumber'),
        ('lumber', 10, '10 lumber'),
        ('smoked_fish', 4, '4 smoked fish'),
        ('timber', 1500, '1,500 timber'),
    ],
)
def test_amounts_are_counted_the_way_people_say_them(item, quantity, expected):
    assert wording.amount(item, quantity) == expected


def test_every_item_of_the_game_can_be_named_and_counted():
    for item in ITEMS:
        assert '_' not in wording.amount(item, 2) and '_' not in wording.a(item)
        assert wording.a(item).split()[0] in ('a', 'an')


def test_places_carry_the_names_the_game_shows():
    assert wording.plot_name({'terrain': 'land', 'x': 16, 'y': 10}) == 'Land (17, 11)'
    assert wording.plot_name({'terrain': 'sea', 'x': 0, 'y': 0}) == 'Sea (1, 1)'
    assert wording.store('personal', 'timber') == 'their pack'
    assert wording.store('tribe', 'timber') == 'the warehouse'
    assert wording.store('tribe', 'bread') == 'the food store'
    assert wording.store('tribe', ['wheat', 'timber']) == 'the warehouse and the food store'
    assert (wording.purse('personal'), wording.purse('tribe')) == ('their wallet', 'the treasury')


def test_finished_and_stopped_work_says_what_it_brought_in():
    made = {'kind': 'craft', 'completed': 3}
    assert wording.finished({**made, 'item': 'lumber'}) == 'crafted 3 lumber.'
    assert wording.finished({**made, 'item': 'stone_block', 'completed': 1}) == 'crafted a stone block.'
    gathered = {'kind': 'gather', 'item': 'timber', 'completed': 2}
    assert wording.finished(gathered) == 'gathered 2 timber.'
    # Ground that has run dry, in the right number
    assert wording.finished({**gathered, 'completed': 0}) == (
        'finished gathering timber. There was none left to gather.'
    )
    assert wording.finished({**gathered, 'item': 'animal_hide', 'completed': 0}) == (
        'finished gathering animal hides. There were none left to gather.'
    )
    # A gather that ran out of room in the pack
    assert wording.stopped({**gathered, 'completed': 10}) == 'gathered 10 timber and stopped: their pack was full.'
    assert wording.stopped({**gathered, 'completed': 0}) == 'could not gather timber: their pack was full.'
    assert wording.goods({'timber': 50}) == '50 timber'
    assert wording.goods({'timber': 50, 'stone': 30, 'coal': 0}) == '50 timber and 30 stone'
    assert wording.goods({'timber': 50, 'stone': 30, 'iron_ore': 1}) == '50 timber, 30 stone and 1 iron ore'


def test_entries_nobody_caused_stand_alone_and_name_no_organizer(country_game):
    game = country_game
    entries = record(game['tournament'])
    assert entries[0] == (None, f'The organizer placed {game["alice"].username} in United States.', 'tribe')
    assert entries[-1] == (
        None,
        'The tournament began. Every founding citizen has a house and three days of food.',
        'tribe',
    )
    assert all(who is None and text[0].isupper() for who, text, _ in entries)
    assert game['admin'].username not in ' '.join(text for _, text, _ in entries)


def test_work_is_recorded_as_what_was_queued_and_what_it_made(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 60, 'stone': 40, 'lumber': 5})
    plot = land(game)
    where = wording.plot_name(plot)
    before = record(game['tournament'])
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='build', item='farm', plot_id=plot['id'], tile_x=0, tile_y=0)
        act(game, 'queue_job', kind='craft', item='lumber', quantity=10, plot_id=plot['id'])
        act(game, 'queue_job', kind='build', item='barricade', plot_id=plot['id'], tile_x=15, tile_y=15)
    with freeze_time(game['start'] + timedelta(hours=3)):
        farm = services.get_plot(game['alice'], game['tournament'].pk, plot['id'])['buildings'][0]
        state = act(game, 'queue_job', kind='upgrade', plot_id=plot['id'], building_id=farm['id'])
        act(game, 'cancel_job', job_id=state['jobs'][-1]['id'])
    alice = game['alice'].username
    assert since(game, before) == [
        (alice, f'queued a farm on {where}.', 'work'),
        (alice, 'queued 10 lumber.', 'work'),
        (alice, f'queued a barricade on {where}.', 'work'),
        (alice, f'built a farm on {where}.', 'work'),
        (alice, 'crafted 10 lumber.', 'work'),
        (alice, f'built a barricade on {where}.', 'work'),
        (alice, f'queued an upgrade of the farm on {where} to level 2.', 'work'),
        (
            alice,
            f'cancelled an upgrade of the farm on {where}. The unused materials went back to the warehouse.',
            'work',
        ),
    ]


def test_a_gather_that_fills_the_pack_is_recorded_once_with_what_it_brought_in(country_game):
    game = country_game
    seed_goods(game, personal={'stone': 96})
    plot, _ = resource_plot(game, 'timber')
    before = record(game['tournament'])
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'])
    # The record stays quiet while the timber comes in, and says once what the gather kept when the pack fills
    for minutes in (6, 12, 18):
        with freeze_time(game['start'] + timedelta(minutes=minutes)):
            services.get_state(game['alice'], game['tournament'].pk)
        assert len(since(game, before)) == 1
    with freeze_time(game['start'] + timedelta(hours=1)):
        services.get_state(game['alice'], game['tournament'].pk)
    assert [text for _, text, _ in since(game, before)] == [
        'queued gathering 10 timber.',
        'gathered 4 timber and stopped: their pack was full.',
    ]
    # With no room at all the gather ends as it starts
    with freeze_time(game['start'] + timedelta(hours=1)):
        before = record(fresh(game))
        act(game, 'queue_job', kind='gather', item='timber', hours=1, plot_id=plot['id'])
    assert [text for _, text, _ in since(game, before)] == [
        'queued gathering 10 timber.',
        'could not gather timber: their pack was full.',
    ]


def test_crafted_goods_are_recorded_once_whichever_store_they_went_back_to(country_game):
    game = country_game
    seed_goods(game, inventory={'timber': 10}, personal={'timber': 10, 'stone': 90})
    before = record(game['tournament'])
    with freeze_time(game['start']):
        act(game, 'queue_job', kind='craft', item='lumber', quantity=5, source='personal')
        act(game, 'queue_job', kind='craft', item='lumber', quantity=5, source='tribe')
    for minutes in (2, 4, 6, 8):
        with freeze_time(game['start'] + timedelta(minutes=minutes)):
            services.get_state(game['alice'], game['tournament'].pk)
        assert len(since(game, before)) == 2
    with freeze_time(game['start'] + timedelta(minutes=20)):
        services.get_state(game['alice'], game['tournament'].pk)
    assert [text for _, text, _ in since(game, before)] == ['queued 5 lumber.', 'queued 5 lumber.'] + [
        'crafted 5 lumber.'
    ] * 2


def test_goods_and_tnb_are_recorded_by_where_they_went(country_game):
    game = country_game
    citizen = add_citizen(game, 'mason')
    seed_goods(game, inventory={'bread': 20, 'stone_block': 40}, personal={'timber': 20})
    before, abroad = record(game['tournament']), record(game['tournament'], 2)
    with freeze_time(game['start']):
        act(game, 'treasury_deposit', amount=100)
        act(game, 'treasury_withdraw', amount=40)
        act(game, 'transfer_items', item='timber', quantity=20, source='personal', destination='tribe')
        act(game, 'transfer_items', item='stone_block', quantity=37, source='tribe', destination='personal')
        act(
            game,
            'transfer_items',
            item='bread',
            quantity=5,
            source='tribe',
            destination='personal',
            recipient_user_id=citizen.pk,
        )
        act(game, 'transfer_items', item='bread', quantity=1, source='tribe', destination='tribe', recipient_tribe_id=2)
    alice = game['alice'].username
    assert since(game, before) == [
        (alice, 'put 100 TNB into the treasury.', 'stores'),
        (alice, 'took 40 TNB out of the treasury.', 'stores'),
        (alice, 'moved 20 timber from their pack to the warehouse.', 'stores'),
        (alice, 'moved 37 stone blocks from the warehouse to their pack.', 'stores'),
        (alice, 'gave 5 bread from the food store to mason.', 'stores'),
        (alice, 'sent 1 bread from the food store to India.', 'stores'),
    ]
    assert since(game, abroad, 2) == [(alice, 'sent 1 bread from United States to the food store.', 'stores')]


def test_trades_are_recorded_on_both_sides_without_order_numbers(country_game):
    game = country_game
    seed_goods(game, inventory={'stone': 50}, personal={'timber': 40})
    before, abroad = record(game['tournament']), record(game['tournament'], 2)
    alice, bob = game['alice'].username, game['bob'].username
    with freeze_time(game['start']):
        state = act(game, 'create_listing', kind='sell', item='timber', quantity=40, price=1, account='personal')
        sale = next(entry for entry in state['listings'] if entry['item'] == 'timber' and entry['user_id'])
        state = act(game, 'create_listing', kind='sell', item='stone', quantity=50, price=2, account='tribe')
        shared = next(entry for entry in state['listings'] if entry['item'] == 'stone' and entry['user_id'])
        state = act(game, 'create_listing', kind='buy', item='axe', quantity=1, price=30, account='personal')
        order = next(entry for entry in state['listings'] if entry['kind'] == 'buy')
        act(game, 'fill_listing', user=game['bob'], listing_id=sale['id'], quantity=10, account='personal')
        act(game, 'treasury_deposit', user=game['bob'], amount=10)
        act(game, 'fill_listing', user=game['bob'], listing_id=shared['id'], quantity=5, account='tribe')
        act(game, 'cancel_listing', listing_id=sale['id'])
        act(game, 'cancel_listing', listing_id=order['id'])
    assert since(game, before) == [
        (alice, 'listed 40 timber from their pack for sale at 1 TNB each.', 'market'),
        (alice, 'listed 50 stone from the warehouse for sale at 2 TNB each.', 'market'),
        (alice, 'posted an order to buy an axe at 30 TNB, paid from their wallet.', 'market'),
        (bob, f'bought 10 timber from {alice} for 10 TNB.', 'market'),
        (bob, 'bought 5 stone from the country for 10 TNB.', 'market'),
        (alice, 'took down the listing for 30 timber. The goods went back to their pack.', 'market'),
        (alice, 'cancelled the order to buy an axe. The 30 TNB set aside for it went back to their wallet.', 'market'),
    ]
    assert since(game, abroad, 2) == [
        (bob, f'bought 10 timber from {alice} for 10 TNB.', 'market'),
        (bob, 'put 10 TNB into the treasury.', 'stores'),
        (bob, 'bought 5 stone for the country from United States for 10 TNB.', 'market'),
    ]


def test_land_and_weapons_are_recorded_by_plot_name_and_country(country_game):
    game = country_game
    seed_goods(game, inventory={'lumber': 24, 'stone': 20, 'leather': 2, 'bread': 30})
    tournament = fresh(game)
    plot = land(game)
    homes = [p for p in tournament.state['plots'] if p['tribe_id'] == 1]
    near = next(
        p
        for p in tournament.state['plots']
        if p['tribe_id'] is None and any(services.distance(p, home) == 1 for home in homes)
    )
    neighbour = next(
        p
        for p in tournament.state['plots']
        if p['tribe_id'] is None and p['id'] != near['id'] and services.distance(plot, p) == 1
    )
    neighbour['tribe_id'] = 2
    tournament.save(update_fields=['state'])
    before = record(game['tournament'])
    with freeze_time(game['start']):
        act(game, 'treasury_deposit', amount=100)
        act(game, 'purchase_land', plot_id=near['id'])
        act(game, 'queue_job', kind='build', item='scorpion', plot_id=plot['id'], tile_x=0, tile_y=0)
    with freeze_time(game['start'] + timedelta(hours=12)):
        unit = services.get_state(game['alice'], game['tournament'].pk)['units'][0]
        place = {'unit_id': unit['id'], 'plot_id': plot['id'], 'tile_x': 0, 'tile_y': 0}
        act(game, 'deploy', **place)
        act(game, 'deploy', **place, target_id=2)
        act(game, 'deploy', **place, target_id=2)
        act(game, 'deploy', **{**place, 'tile_x': 4})
        act(game, 'deploy', **{**place, 'tile_x': 4}, target_id=None)
        act(game, 'deploy', **place, target_id=2)
        # India's nearest land is out of a scorpion's reach from the capital, so the aim does not survive the move
        fields = [home for home in homes if home['terrain'] == 'land']
        far = max(fields, key=lambda home: (services.distance(home, neighbour), -home['id']))
        act(game, 'deploy', unit_id=unit['id'], plot_id=far['id'], tile_x=12, tile_y=12)
    alice, where = game['alice'].username, wording.plot_name(plot)
    assert since(game, before)[1:] == [
        (alice, f'started a claim on {wording.plot_name(near)}. Its cost is set aside until it is settled.', 'land'),
        (alice, f'queued a scorpion on {where}.', 'work'),
        (alice, f'settled {wording.plot_name(near)}. It now belongs to the country.', 'land'),
        (alice, f'built a scorpion on {where}.', 'work'),
        (alice, f'aimed the scorpion on {where} at India.', 'land'),
        (alice, f'moved a scorpion to {where}, aimed at India.', 'land'),
        (alice, f'took the scorpion on {where} off its target.', 'land'),
        (alice, f'moved a scorpion to {where}, aimed at India.', 'land'),
        (
            alice,
            f'moved a scorpion to {wording.plot_name(far)}. India is out of range from there, so it has no target.',
            'land',
        ),
    ]


def test_membership_entries_name_each_player_once(membership_game):  # noqa: F811
    tournament, _, alice, bob, carol, _ = membership_game
    newcomer = baker.make('users.User', username='newcomer', is_active=True)
    drifter = baker.make('users.User', username='drifter', is_active=True)
    execute(membership_game, alice, 'apply_join', tribe_id=2, payer='personal')
    execute(membership_game, bob, 'approve_join', application_id=tournament.state['applications'][-1]['id'])
    execute(membership_game, bob, 'invite', user_id=newcomer.pk, payer='inviter')
    execute(membership_game, newcomer, 'accept_invite', application_id=tournament.state['applications'][-1]['id'])
    execute(membership_game, bob, 'remove_member', user_id=newcomer.pk)
    execute(membership_game, carol, 'invite', user_id=drifter.pk, payer='personal')
    execute(membership_game, drifter, 'decline_invite', application_id=tournament.state['applications'][-1]['id'])
    execute(membership_game, newcomer, 'apply_join', tribe_id=1, payer='tribe')
    execute(membership_game, carol, 'reject_join', application_id=tournament.state['applications'][-1]['id'])
    execute(membership_game, newcomer, 'apply_join', tribe_id=1, payer='tribe')
    execute(membership_game, newcomer, 'cancel_application', application_id=tournament.state['applications'][-1]['id'])

    assert [(who, text) for who, text, _ in record(tournament, 2)] == [
        (alice.username, 'applied to join.'),
        (alice.username, 'joined IN and paid the 20 TNB immigration fee.'),
        (bob.username, 'invited newcomer to join.'),
        ('newcomer', f'joined IN. {bob.username} paid the 40 TNB immigration fee.'),
        (bob.username, 'removed newcomer from the country.'),
    ]
    assert [(who, text) for who, text, _ in record(tournament, 1)] == [
        (alice.username, 'moved to IN.'),
        ('carol', 'invited drifter to join.'),
        ('drifter', 'declined the invitation to join.'),
        ('newcomer', 'applied to join.'),
        ('carol', 'turned down newcomer’s application to join.'),
        ('newcomer', 'applied to join.'),
        ('newcomer', 'withdrew their application to join.'),
    ]
    # A player's name is shown in front of their entry, so the entry itself never starts with it
    for country in (1, 2):
        assert all(text[0].islower() and not text.startswith(who) for who, text, _ in record(tournament, country))


def test_work_a_citizen_leaves_behind_is_recorded_as_cancelled(country_game):
    second = add_citizen(country_game, 'second')
    seed_goods(country_game, inventory={'timber': 40, 'bread': 30})
    plot = land(country_game)
    act(country_game, 'queue_job', user=second, kind='craft', item='lumber', quantity=3, plot_id=plot['id'])
    before = record(fresh(country_game))

    act(country_game, 'remove_member', user_id=second.pk)

    assert since(country_game, before) == [
        (
            'second',
            'left the country with 3 lumber unfinished. It was cancelled. '
            'The unused materials went back to the warehouse.',
            'work',
        ),
        (country_game['alice'].username, 'removed second from the country.', 'tribe'),
    ]


def test_the_record_says_what_each_entry_is_about(country_game):
    game = country_game
    with freeze_time(game['start']):
        act(game, 'treasury_deposit', amount=5)
        page = services.activity_page(game['alice'], game['tournament'].pk)
    newest, oldest = page['results'][0], page['results'][-1]
    assert (newest['text'], newest['topic'], newest['username']) == (
        'put 5 TNB into the treasury.',
        'stores',
        game['alice'].username,
    )
    assert (oldest['user_id'], oldest['topic']) == (None, 'tribe')


def reword_old_entries():
    from importlib import import_module

    from django.apps import apps
    from django.db import connection

    import_module('thenewboston.tribes.migrations.0013_reword_activity').reword(apps, connection.schema_editor())


def test_entries_written_before_the_change_are_reworded(country_game):
    tournament, leader = fresh(country_game), country_game['alice']
    tournament.state['plots'].append({'id': 737, 'terrain': 'land', 'x': 16, 'y': 10, 'tribe_id': 1})
    tournament.state['listings'].append({'id': 7, 'kind': 'sell', 'item': 'timber', 'quantity': 0})
    tournament.save(update_fields=['state'])
    country = tournament.state['tribes'][0]['name']
    assert tournament.state['tribes'][1]['name'] == 'India'
    Activity.objects.filter(tournament=tournament).delete()
    old = [
        (leader, f'{leader.username} applied to join.'),
        (leader, f'{leader.username} joined {country}; immigration fee 20 TNB, paid by personal.'),
        (leader, 'Queued craft: barricade.'),
        (leader, 'Queued craft: lumber. Expected storage overflow.'),
        (leader, 'Queued gather: timber.'),
        (leader, 'Completed stone wall (craft).'),
        (leader, 'Completed stone block (craft).'),
        (leader, 'Completed timber (gather).'),
        (leader, 'Completed land (settle).'),
        (leader, 'Deployed scorpion at plot 737; target none.'),
        (leader, 'Deployed scorpion at plot 737; target 2.'),
        (leader, 'Deployed stone wall at plot 737; target none.'),
        (leader, f'Transferred 37 stone block from the country storage to {country} their pack.'),
        (leader, 'Transferred 2 bread from the country storage to India the country storage.'),
        (leader, 'Admin assigned local_mei to their real country, free of charge.'),
        (leader, 'Listed 30 iron ingot to sell for 4 TNB each (tribe).'),
        (leader, 'Listed 1 axe to buy for 9 TNB each (personal).'),
        (leader, 'Filled order #7: 5 timber for 10 TNB.'),
        (leader, 'Filled order #99: 5 timber for 10 TNB.'),
        (leader, 'Claimed plot (16, 10); payment and materials reserved until completion.'),
        (leader, 'Paid 1500 TNB to complete house.'),
        (leader, 'treasury deposit: 25 TNB.'),
        (leader, f'Sent a message to {country}.'),
        (leader, 'Sent a message to India.'),
        (leader, 'ux_nova was removed without an immigration fee.'),
        (leader, 'Raised the flag over the keep.'),
        (leader, "newcomer's invitation was withdrawn."),
        (leader, f"{leader.username} agreed to a fee of up to 40 TNB for newcomer's invitation."),
        (leader, 'Put 10 crafted lumber in their pack: the warehouse was full.'),
        (leader, 'Put 4 gathered timber in their pack and lost 3: the warehouse and then their pack were full.'),
        (leader, 'Lost 10 gathered wheat: the silo and their pack were full.'),
        (leader, 'Lost 10 gathered timber: their pack was full.'),
        (None, 'The tournament began with shelter and three days of food for every starting member.'),
        (None, 'Election 1 closed with no citizens to elect.'),
    ]
    for user, text in old:
        Activity.objects.create(tournament=tournament, tribe_id=1, user=user, text=text)

    reword_old_entries()

    name = leader.username
    assert record(tournament) == [
        (name, 'applied to join.', 'tribe'),
        (name, f'joined {country} and paid the 20 TNB immigration fee.', 'tribe'),
        (name, 'queued a barricade.', 'work'),
        (name, 'queued lumber. It may not all fit.', 'work'),
        (name, 'queued gathering timber.', 'work'),
        (name, 'built a stone wall.', 'work'),
        (name, 'finished crafting stone blocks.', 'work'),
        (name, 'finished gathering timber.', 'work'),
        (name, 'settled new land.', 'land'),
        (name, 'placed a scorpion on Land (17, 11). No target yet.', 'land'),
        (name, 'placed a scorpion on Land (17, 11), aimed at India.', 'land'),
        (name, 'placed a stone wall on Land (17, 11).', 'land'),
        (name, 'moved 37 stone blocks from the warehouse to their pack.', 'stores'),
        (name, 'sent 2 bread from the food store to India.', 'stores'),
        (None, f'The organizer placed local_mei in {country}.', 'tribe'),
        (name, 'listed 30 iron ingots from the warehouse for sale at 4 TNB each.', 'market'),
        (name, 'posted an order to buy an axe at 9 TNB, paid from their wallet.', 'market'),
        (name, 'bought 5 timber for 10 TNB.', 'market'),
        (name, 'traded 5 timber for 10 TNB on the market.', 'market'),
        (name, 'started a claim on Land (17, 11). Its cost is set aside until it is settled.', 'land'),
        (name, 'paid 1,500 TNB to finish a house at once.', 'work'),
        (name, 'put 25 TNB into the treasury.', 'stores'),
        (name, 'wrote in the country chat.', 'tribe'),
        (name, 'sent a letter to India.', 'tribe'),
        (name, 'removed ux_nova from the country.', 'tribe'),
        (name, 'raised the flag over the keep.', 'tribe'),
        (name, 'withdrew the invitation sent to newcomer.', 'tribe'),
        (name, 'agreed to a fee of up to 40 TNB for newcomer’s invitation.', 'tribe'),
        (name, 'put 10 lumber in their pack: the warehouse was full.', 'work'),
        (name, 'put 4 timber in their pack and lost 3: the warehouse and then their pack were full.', 'work'),
        # The tail of an old overflow entry is kept word for word. The next migration renames the silo in it.
        (name, 'lost 10 wheat: the silo and their pack were full.', 'work'),
        (name, 'lost 10 timber: their pack was full.', 'work'),
        (None, 'The tournament began. Every founding citizen has a house and three days of food.', 'tribe'),
        (None, 'Election 1 closed with no citizens to elect.', 'tribe'),
    ]
    # Entries already in the new wording are left as they are
    reword_old_entries()
    assert record(tournament)[2] == (name, 'queued a barricade.', 'work')


def test_the_same_old_loss_written_many_times_becomes_one_entry(country_game):
    other = add_citizen(country_game, 'second')
    tournament, leader = fresh(country_game), country_game['alice']
    Activity.objects.filter(tournament=tournament).delete()
    old = [
        (leader, 'Lost 1 lumber: the country storage was full.'),
        (other, 'Lost 2 timber: their pack was full.'),
        (leader, 'Lost 1 lumber: the country storage was full.'),
        (leader, 'Lost 3 bread: the country storage was full.'),
        (leader, 'Lost 1 lumber: the country storage was full.'),
        (leader, 'Completed lumber (craft).'),
        (leader, 'Lost 1 lumber: the country storage was full.'),
        (other, 'Lost 2 timber: their pack was full.'),
    ]
    for user, text in old:
        Activity.objects.create(tournament=tournament, tribe_id=1, user=user, text=text)

    reword_old_entries()

    assert record(tournament) == [
        (leader.username, 'lost 3 lumber: the warehouse was full.', 'work'),
        ('second', 'lost 4 timber: their pack was full.', 'work'),
        (leader.username, 'lost 3 bread: the food store was full.', 'work'),
        (leader.username, 'finished crafting lumber.', 'work'),
        (leader.username, 'lost 1 lumber: the warehouse was full.', 'work'),
    ]

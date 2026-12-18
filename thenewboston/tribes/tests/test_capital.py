"""Every country has a capital to defend from kickoff.

A country that builds nothing used to have nothing a rival could attack, so nobody could score against it. Its town
hall now has health for the whole tournament: a rival can take it down behind the defenses on its plot, it is never
repaired, and once it reaches zero the capital has fallen and cannot be hit again.
"""

from datetime import timedelta

import pytest
from freezegun import freeze_time
from rest_framework.exceptions import ValidationError

from thenewboston.tribes import services
from thenewboston.tribes.models import Activity, PlotState
from thenewboston.tribes.rules import CAPITAL, CAPITAL_HEALTH, catalog, distance

from .test_attack_lifecycle import attack_game, entity, launch, place, view  # noqa: F401
from .test_country_economy import act, fresh

pytestmark = pytest.mark.django_db(transaction=True)


def town_hall(game, tribe_id=2):
    """A country's town hall and the plot it stands on."""
    tournament = fresh(game)
    plots = {plot['id']: plot for plot in tournament.state['plots']}
    for row in PlotState.objects.filter(tournament=tournament):
        for building in row.buildings:
            if building['item'] == CAPITAL and plots[row.plot_id]['tribe_id'] == tribe_id:
                return plots[row.plot_id], building
    raise AssertionError('No town hall')


@pytest.fixture
def siege(attack_game):  # noqa: F811
    """The United States holds a plot next to India's town hall, so its weapons reach India's capital."""
    game = attack_game
    plot, hall = town_hall(game)
    tournament = fresh(game)
    # The plots around a town hall are its own country's. The test hands one of them to the attacker.
    camp = next(p for p in tournament.state['plots'] if distance(p, plot) == 1 and p['terrain'] == 'land')
    camp['tribe_id'] = 1
    tournament.save(update_fields=['state'])
    game.update(source_plot=camp['id'], target_plot=plot['id'], capital=hall['id'])
    return game


def capital_of(state, tribe_id=2):
    return next(tribe for tribe in state['tribes'] if tribe['id'] == tribe_id)['capital']


def test_every_country_has_a_capital_with_full_health_from_kickoff(siege):
    game = siege
    assert catalog()['capital'] == {'item': 'town_hall', 'health': 1000}
    with freeze_time(game['start']):
        state = view(game)
        for tribe_id in (1, 2):
            plot, hall = town_hall(game, tribe_id)
            # Every player sees every capital: where it is and how much of its health is left
            assert capital_of(state, tribe_id) == {
                'plot_id': plot['id'],
                'building_id': hall['id'],
                'health': CAPITAL_HEALTH,
                'max_health': CAPITAL_HEALTH,
                'targeted': False,
            }
        detail = services.get_plot(game['alice'], game['tournament'].pk, game['target_plot'])
        shown = next(row for row in detail['buildings'] if row['id'] == game['capital'])
        assert (shown['health'], shown['max_health'], shown['targetable']) == (1000, 1000, True)
        # Nothing brings a capital's health back, so no repair is offered for it
        assert shown['repair'] is None and shown['rearm'] is None
        # The rest of the town cannot be attacked
        for row in detail['buildings']:
            if row['item'] in ('warehouse', 'food_store', 'treasury', 'shipping_depot', 'marketplace', 'house'):
                assert (row['health'], row['max_health'], row['targetable']) == (None, None, False)


def test_an_attack_on_a_capital_scores_behind_the_defenses_on_its_plot(siege):
    game = siege
    weapon = place(game, 'trebuchet')
    # A trebuchet is artillery, which a fortress stops. This one has 100 of its health left.
    wall = place(game, 'fortress', enemy=True, health=100)
    with freeze_time(game['start']):
        preview = services.check_attack(
            game['alice'], {'tournament_id': game['tournament'].pk, 'target_id': game['capital'], 'unit_ids': [weapon]}
        )
        assert (preview['target_item'], preview['sent'], preview['stopped'], preview['landed']) == (
            'town_hall',
            200,
            100,
            100,
        )
        state = launch(game, game['capital'], weapon)
        # Both countries see that the capital is under attack
        assert capital_of(state)['targeted'] is True
        assert capital_of(view(game, user=game['bob']))['targeted'] is True
        text = Activity.objects.filter(tournament=game['tournament'], tribe_id=2).latest('id').text
        assert text.startswith('United States launched 200 damage at India’s capital.')
    with freeze_time(game['start'] + timedelta(hours=2)):
        state = view(game)
        assert state['attacks'][0]['result']['landed'] == 100
        assert entity(game, wall)['health'] == 0
        assert entity(game, game['capital'])['health'] == 900
        assert capital_of(state) == {
            'plot_id': game['target_plot'],
            'building_id': game['capital'],
            'health': 900,
            'max_health': 1000,
            'targeted': False,
        }
        # What a capital loses counts like any other damage: for the attacker, and against the country that lost it
        assert {row['tribe_id']: (row['score'], row['rank']) for row in state['standings']} == {
            1: (100, 1),
            2: (-100, 2),
        }
        text = Activity.objects.filter(tournament=game['tournament'], tribe_id=2).latest('id').text
        assert text.startswith('United States attacked India’s capital: 200 sent')
        assert 'has fallen' not in text
        # What it lost stays lost
        with pytest.raises(ValidationError, match='A capital cannot be repaired'):
            act(
                game,
                'queue_job',
                user=game['bob'],
                kind='repair',
                plot_id=game['target_plot'],
                building_id=game['capital'],
            )
        assert entity(game, game['capital'])['health'] == 900


def test_a_fallen_capital_cannot_be_hit_again_and_its_country_plays_on(siege):
    game = siege
    first = place(game, 'trebuchet')
    second = place(game, 'trebuchet')
    tournament = fresh(game)
    row = PlotState.objects.get(tournament=tournament, plot_id=game['target_plot'])
    next(b for b in row.buildings if b['id'] == game['capital'])['health'] = 150
    row.save(update_fields=['buildings'])
    with freeze_time(game['start']):
        launch(game, game['capital'], first)
    with freeze_time(game['start'] + timedelta(hours=2)):
        state = view(game)
        result = state['attacks'][0]['result']
        # A capital can lose what it has left and no more. The rest of the attack is wasted.
        assert (result['landed'], result['wasted'], result['target_remaining']) == (150, 50, 0)
        assert capital_of(state)['health'] == 0
        assert {row['tribe_id']: row['score'] for row in state['standings']} == {1: 150, 2: -150}
        text = Activity.objects.filter(tournament=game['tournament'], tribe_id=2).latest('id').text
        assert text.endswith('India’s capital has fallen.')
        detail = services.get_plot(game['alice'], game['tournament'].pk, game['target_plot'])
        assert next(b for b in detail['buildings'] if b['id'] == game['capital'])['targetable'] is False
        with pytest.raises(ValidationError, match='Choose a rival capital'):
            launch(game, game['capital'], second)
        # A fallen capital takes nothing else from its country: its citizens work on as before
        act(game, 'queue_job', user=game['bob'], kind='craft', item='lumber', quantity=1, source='tribe')
    with freeze_time(game['tournament'].ends_at):
        state = view(game)
        assert state['tournament']['status'] == 'finished'
        assert {row['tribe_id']: (row['score'], row['rank']) for row in state['battle']['standings']} == {
            1: (150, 1),
            2: (-150, 2),
        }


def test_a_tournament_under_way_gets_its_capitals_health_the_next_time_it_advances(siege):
    game = siege
    tournament = fresh(game)
    for row in PlotState.objects.filter(tournament=tournament):
        for building in row.buildings:
            if building['item'] == CAPITAL:
                del building['health']
        row.save(update_fields=['buildings'])
    with freeze_time(game['start'] + timedelta(minutes=1)):
        state = view(game)
        assert entity(game, game['capital'])['health'] == CAPITAL_HEALTH
        assert capital_of(state, 1)['health'] == capital_of(state, 2)['health'] == CAPITAL_HEALTH
    # Health that was given is never given again: damage a capital has taken since stays
    tournament = fresh(game)
    row = PlotState.objects.get(tournament=tournament, plot_id=game['target_plot'])
    next(b for b in row.buildings if b['id'] == game['capital'])['health'] = 40
    row.save(update_fields=['buildings'])
    with freeze_time(game['start'] + timedelta(minutes=2)):
        assert capital_of(view(game))['health'] == 40


def test_a_nuclear_strike_on_a_capitals_plot_hits_the_capital_too(siege):
    game = siege
    missile = place(game, 'nuclear_missile')
    target = place(game, 'catapult', enemy=True)
    with freeze_time(game['start']):
        preview = launch(game, target, missile)['attacks'][0]['forecast']
        hits = {hit['item']: (hit['damage'], hit['remaining']) for hit in preview['targets']}
        assert hits == {'catapult': (80, 0), 'town_hall': (1000, 0)}
        assert preview['landed'] == 1080
    with freeze_time(game['start'] + timedelta(hours=2)):
        state = view(game)
        assert entity(game, game['capital'])['health'] == 0
        assert {row['tribe_id']: row['score'] for row in state['standings']} == {1: 1080, 2: -1080}
        text = Activity.objects.filter(tournament=game['tournament'], tribe_id=1).latest('id').text
        assert text.endswith('India’s capital has fallen.')

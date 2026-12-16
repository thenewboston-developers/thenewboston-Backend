"""Discovery odds through real persistence, queues and lazy production catch-up."""

from datetime import timedelta

import pytest
from freezegun import freeze_time

from thenewboston.tribes import services, uranium, world
from thenewboston.tribes.models import Activity, PlotState

from .test_country_economy import act, fresh

pytestmark = pytest.mark.django_db(transaction=True)


def uranium_plot(game):
    tournament = fresh(game)
    plot = next(p for p in tournament.state['plots'] if world.supply(tournament, p, 'uranium_ore'))
    plot['tribe_id'] = 1
    tournament.save(update_fields=['state'])
    return plot


def test_hand_search_rolls_hourly_and_keeps_pity_between_jobs(country_game, monkeypatch):
    game = country_game
    plot = uranium_plot(game)
    monkeypatch.setattr(uranium, 'roll', lambda seed, identity, number, chance: number % 2 == 1)
    with freeze_time(game['start']):
        state = act(game, 'queue_job', kind='gather', item='uranium_ore', hours=1, plot_id=plot['id'])
        assert (
            next(p for p in state['plots'] if p['id'] == plot['id'])['gathering']['uranium_ore']['chance_per_hour']
            == 0.05
        )
    with freeze_time(game['start'] + timedelta(minutes=59)):
        assert (
            services.get_state(game['alice'], game['tournament'].pk)['viewer']['inventory'].get('uranium_ore', 0) == 0
        )
    with freeze_time(game['start'] + timedelta(hours=1)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        odds = next(p for p in state['plots'] if p['id'] == plot['id'])['gathering']['uranium_ore']
        assert odds['chance_per_hour'] == 0.06
        act(game, 'queue_job', kind='gather', item='uranium_ore', hours=1, plot_id=plot['id'])
    with freeze_time(game['start'] + timedelta(hours=2)):
        state = services.get_state(game['alice'], game['tournament'].pk)
        assert state['viewer']['inventory']['uranium_ore'] == 1
        assert state['tribes'][0]['uranium_finds'] == 1
        assert (
            next(p for p in state['plots'] if p['id'] == plot['id'])['gathering']['uranium_ore']['chance_per_hour']
            == 0.05
        )
        assert Activity.objects.filter(tournament=game['tournament'], text__contains='found 1 uranium ore').count() == 1
        assert services.get_state(game['alice'], game['tournament'].pk)['viewer']['inventory']['uranium_ore'] == 1


def test_mine_uses_level_odds_and_does_not_produce_continuously(country_game, monkeypatch):
    game = country_game
    plot = uranium_plot(game)
    tournament = fresh(game)
    tile = next(t for t in world.layout(tournament, plot)[0] if t['resource'] == 'uranium_ore')
    mine = services._entity(tournament.state, 'uranium_mine', tile['x'], tile['y'], status='ready')
    mine.update(level=5, health=250)
    PlotState.objects.create(tournament=tournament, plot_id=plot['id'], buildings=[mine])
    tournament.save(update_fields=['state'])
    chances = []

    def succeed(seed, identity, number, chance):
        chances.append(chance)
        return True

    monkeypatch.setattr(uranium, 'roll', succeed)
    with freeze_time(game['start'] + timedelta(minutes=59)):
        state = services.get_plot(game['alice'], tournament.pk, plot['id'])
        assert state['buildings'][0]['stored'] == 0
        assert state['buildings'][0]['chance_per_hour'] == 0.30
        supply = next(s for s in state['supplies'] if s['resource'] == 'uranium_ore')
        assert supply['buildings'] == 1
        assert supply['draw'] == 0.30
    with freeze_time(game['start'] + timedelta(hours=4)):
        state = services.get_plot(game['alice'], tournament.pk, plot['id'])
        assert state['buildings'][0]['stored'] == 4
        assert chances == [0.30] * 4
        assert services.get_plot(game['alice'], tournament.pk, plot['id'])['buildings'][0]['stored'] == 4

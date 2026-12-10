"""Area forecasts and actual landing persist the same health and score."""

from datetime import timedelta

import pytest
from freezegun import freeze_time

from .test_attack_lifecycle import attack_game, entity, launch, place, view  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)


def test_nuclear_landing_updates_every_target_once_and_counts_actual_health(attack_game):  # noqa: F811
    game = attack_game
    missile = place(game, 'nuclear_missile')
    target = place(game, 'nuclear_missile', enemy=True)
    camp = place(game, 'lumber_camp', enemy=True, level=5)
    shield = place(game, 'missile_shield', enemy=True)
    shelter = place(game, 'fallout_shelter', enemy=True)
    wall = place(game, 'stone_wall', enemy=True)
    with freeze_time(game['start']):
        preview = launch(game, target, missile)['attacks'][0]['forecast']
        assert preview['landed'] == 1250
        assert preview['stopped'] == 9000
    with freeze_time(game['start'] + timedelta(hours=2)):
        state = view(game)
        assert state['attacks'][0]['result'] == preview
        assert entity(game, target)['health'] == 9000
        assert entity(game, camp)['health'] == 0
        assert entity(game, shield)['health'] == entity(game, shelter)['health'] == 0
        assert entity(game, wall)['health'] == 100
        assert {row['tribe_id']: row['score'] for row in state['standings']} == {1: 1250, 2: -1250}
        assert view(game)['standings'] == state['standings']

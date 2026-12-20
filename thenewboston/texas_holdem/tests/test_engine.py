import json
from copy import deepcopy
from random import Random

import pytest

from thenewboston.texas_holdem import engine
from thenewboston.texas_holdem.engine import act, bot_action, deal, next_hand, public_state, rank_hand


def set_runout(state, hands, board):
    for seat, cards in zip(state['seats'], hands, strict=True):
        seat['cards'] = cards.split()
    flop1, flop2, flop3, turn, river = board.split()
    state['deck'] = [river, '4h', turn, '5h', flop3, flop2, flop1, '6h']


def check_down(state):
    while state['turn'] is not None:
        act(state, state['turn'], 'check')


@pytest.mark.parametrize(
    ('cards', 'expected'),
    [
        ('As 2d 3c 4h 6s 7s 9d', (0, 14, 9, 7, 6, 4)),
        ('2s 2d 3c 4h 6s 7s 9d', (1, 2, 9, 7, 6)),
        ('As Ad 3s 3h 6s 6d 2c', (2, 14, 6, 3)),  # Three pairs
        ('As Ad 3s 3h 6s 6d 9c', (2, 14, 6, 9)),
        ('2c 2s 2d 3c 6s 7s 9d', (3, 2, 9, 7)),
        ('As 2d 3c 4h 5s 5h Kd', (4, 5)),
        ('As 2d 3c 4h 5s 6s 7d', (4, 7)),
        ('As 2s 3s 4s 5c 7s 9s', (5, 14, 9, 7, 4, 3)),  # Flush and straight, not a straight flush
        ('2s 2c 2d 3d 3h 3s 9d', (6, 3, 2)),
        ('2s 2c 2d 3d 3h 2h 9d', (7, 2, 9)),
        ('As 2s 3s 4s 5s 7s 9d', (8, 5)),
        ('As Ks Qs Js Ts 9s 8s', (9, 14)),
    ],
)
def test_rank_includes_all_kickers_and_plays_the_best_five(cards, expected):
    assert rank_hand(cards.split()) == expected


@pytest.mark.parametrize('stacks', [[100], [100] * 7, [100, 0], [100, -10], [100, 0.5], [True, 100]])
def test_invalid_start(stacks):
    with pytest.raises(ValueError):
        deal(stacks)


def test_heads_up_blinds_big_blind_option_and_postflop_order():
    state = deal([100, 100])
    assert [state[k] for k in ('dealer', 'small_blind', 'big_blind', 'turn')] == [0, 0, 1, 0]
    view = public_state(state, 0)
    assert view['pot'] == 15
    assert view['legal'] == {'check': False, 'call': 5, 'fold': True, 'min_raise_to': 20, 'max_raise_to': 100}
    with pytest.raises(ValueError):
        next_hand(state)
    act(state, 0, 'call')
    assert public_state(state, 1)['legal']['check']
    assert state['street'] == 'preflop'
    act(state, 1, 'raise', 30)
    assert public_state(state, 0)['legal']['min_raise_to'] == 50
    act(state, 0, 'call')

    for street, count in [('flop', 3), ('turn', 4), ('river', 5)]:
        assert state['street'] == street and len(state['board']) == count
        assert state['turn'] == 1
        assert public_state(state, 1)['legal']['min_raise_to'] == 10
        assert all(seat['bet'] == 0 for seat in state['seats'])
        act(state, 1, 'check')
        act(state, 0, 'check')
    assert state['street'] == 'complete' and state['turn'] is None
    assert sum(seat['stack'] for seat in state['seats']) == 200
    assert next_hand(state)['dealer'] == 1


def test_six_seats_skip_busted_players_and_hide_hole_cards():
    state = deal([100, 0, 100, 100, 0, 100], dealer=4)
    assert [state[k] for k in ('dealer', 'small_blind', 'big_blind', 'turn')] == [5, 0, 2, 3]
    assert state['seats'][1]['folded'] and not state['seats'][1]['cards']
    cards = [card for seat in state['seats'] for card in seat['cards']]
    assert len(cards) == 8 and len(set(cards + state['deck'])) == 52
    for viewer in (None, 0, 3):
        view = public_state(state, viewer)
        assert 'deck' not in view
        assert bool(view['legal']) == (viewer == 3)
        for i, seat in enumerate(view['seats']):
            assert seat['cards'] == (state['seats'][i]['cards'] if viewer == i else [])
            assert 'acted_at' not in seat


@pytest.mark.parametrize(
    ('seat', 'action', 'amount'),
    [(1, 'call', None), (0, 'check', None), (0, 'call', 1), (0, 'cheat', None)]
    + [(0, 'raise', amount) for amount in (None, 0, -20, 19, 101, True, '50', 22.5)],
)
def test_illegal_moves_do_not_mutate_hand(seat, action, amount):
    state = deal([100, 100])
    before = deepcopy(state)
    with pytest.raises(ValueError):
        act(state, seat, action, amount)
    assert state == before


def test_fold_awards_only_matched_chips_without_showing_winner_cards():
    state = deal([100, 100])
    act(state, 0, 'raise', 80)
    act(state, 1, 'fold')
    assert [seat['stack'] for seat in state['seats']] == [110, 90]
    assert public_state(state, 1)['seats'][0]['cards'] == []
    assert state['winners'] == [{'seat': 0, 'amount': 20, 'hand': None}]
    assert not state['board']
    assert public_state(state, None)['legal'] is None
    with pytest.raises(ValueError):
        act(state, 0, 'check')


def test_short_all_in_does_not_reopen_betting():
    state = deal([100, 35, 100, 100])
    act(state, 3, 'raise', 25)
    act(state, 0, 'call')
    assert public_state(state, 1)['legal']['min_raise_to'] == 35
    act(state, 1, 'raise', 35)
    assert public_state(state, 2)['legal']['min_raise_to'] == 50
    act(state, 2, 'call')
    assert public_state(state, 3)['legal']['min_raise_to'] is None
    with pytest.raises(ValueError):
        act(state, 3, 'raise', 50)
    act(state, 3, 'call')
    act(state, 0, 'call')
    assert state['street'] == 'flop' and state['turn'] == 2
    act(state, 2, 'raise', 10)
    assert state['seats'][2]['last_action'] == 'Bet 10'


def test_cumulative_short_all_ins_reopen_a_full_raise():
    state = deal([100, 35, 40, 100])
    act(state, 3, 'raise', 25)
    act(state, 0, 'call')
    act(state, 1, 'raise', 35)
    act(state, 2, 'raise', 40)
    assert public_state(state, 3)['legal']['min_raise_to'] == 55
    act(state, 3, 'raise', 55)
    assert public_state(state, 0)['legal']['call'] == 30


def test_short_big_blind_only_requires_actual_call_heads_up():
    state = deal([100, 7])
    legal = public_state(state, 0)['legal']
    assert legal['max_raise_to'] is None and legal['call'] == 2
    act(state, 0, 'call')
    assert public_state(state, 1)['pot'] == 14
    assert state['street'] == 'complete' and len(state['board']) == 5
    assert deal([2, 100])['street'] == 'complete'


def test_multiway_all_in_side_pots_runout_and_uncalled_refund():
    state = deal([20, 50, 100, 200])
    set_runout(state, ['As Ad', 'Kh Ks', 'Qs Qd', 'Js Jd'], '2s 4d 6c 8s Tc')
    act(state, 3, 'raise', 200)
    for i in range(3):
        act(state, i, 'call')
    assert state['street'] == 'complete'
    assert public_state(state, None)['pot'] == 270
    assert [seat['stack'] for seat in state['seats']] == [80, 90, 100, 100]
    assert state['winners'] == [
        {'seat': 0, 'amount': 80, 'hand': 'One pair'},
        {'seat': 1, 'amount': 90, 'hand': 'One pair'},
        {'seat': 2, 'amount': 100, 'hand': 'One pair'},
    ]


def test_split_board_odd_chip_left_of_button_and_folded_hand_private():
    state = deal([100, 100, 100])
    set_runout(state, ['As Ad', 'Kh Kd', 'Qs Qd'], 'Tc Jc Qc Kc Ac')
    act(state, 0, 'call')
    act(state, 1, 'fold')
    check_down(state)
    view = public_state(state, None)
    assert [seat['stack'] for seat in view['seats']] == [102, 95, 103]
    assert view['seats'][0]['cards'] and view['seats'][2]['cards']
    assert not view['seats'][1]['cards']
    assert view['winners'] == [
        {'seat': 2, 'amount': 13, 'hand': 'Royal flush'},
        {'seat': 0, 'amount': 12, 'hand': 'Royal flush'},
    ]


def test_heads_up_transition_does_not_force_big_blind_twice():
    state = deal([10, 100, 100])
    set_runout(state, ['3s 3d', 'Kh Ks', 'Qs Qd'], '2s 4d 6c 8s Tc')
    act(state, 0, 'call')
    act(state, 1, 'call')
    check_down(state)
    assert state['seats'][0]['stack'] == 0
    assert next_hand(state)['dealer'] == 2


def test_bot_ignores_deck_and_opponent_cards(monkeypatch):
    state = deal([100, 100])
    monkeypatch.setattr(engine, 'RANDOM', Random(5))
    first = bot_action(state)
    state['deck'] = []
    state['seats'][1]['cards'] = []
    monkeypatch.setattr(engine, 'RANDOM', Random(5))
    assert first == bot_action(state)


def test_bot_games_survive_json_roundtrips_and_conserve_chips(monkeypatch):
    monkeypatch.setattr(engine, 'RANDOM', Random(99))
    actions = set()
    for players in range(2, 7):
        state = deal([100] * players)
        for _ in range(300):
            state = json.loads(json.dumps(state))
            view = public_state(state, state['turn'])
            stacks = [seat['stack'] for seat in view['seats']]
            assert min(stacks) >= 0
            if view['street'] == 'complete':
                assert sum(stacks) == 100 * players
                assert sum(win['amount'] for win in view['winners']) == view['pot']
                if sum(bool(stack) for stack in stacks) == 1:
                    break
                state = next_hand(state)
            else:
                assert sum(stacks) + view['pot'] == 100 * players
                action, amount = bot_action(state)
                actions.add(action)
                act(state, state['turn'], action, amount)
        else:
            pytest.fail('No winner within 300 moves')
    assert actions == {'check', 'call', 'raise', 'fold'}

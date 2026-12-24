"""AI orders must keep threatened lanes defended instead of abandoning the fort."""

from copy import deepcopy

from thenewboston.hearthfront import engine
from thenewboston.hearthfront.tests.test_engine import battle, card


def test_ai_rests_when_dales_healing_saves_him_without_spending_energy():
    state = battle()
    dale = card('old-man-dale-the-druid', health=1)
    gary = card('gary-the-gnome')
    state['sides']['opponent']['lanes'][0] = dale
    state['sides']['player']['lanes'][0] = gary
    original = deepcopy(state)

    plan = engine.heuristic_plan(engine.public_state(state, 'opponent'))
    result = engine.resolve_round(state, {'orders': {gary['id']: 'attack'}}, plan)

    # Guard would still lose this 1-HP Dale; Rest heals before the hit and keeps
    # him defending. Retreat permanently gives up the lane and loses fort HP.
    assert plan['orders'][dale['id']] == 'rest'
    assert result['sides']['opponent']['lanes'][0]['health'] == 1
    assert result['sides']['opponent']['bench'] == []
    assert result['sides']['opponent']['fort'] == 25
    assert state == original


def test_ai_does_not_retreat_a_doomed_blocker_and_lose_its_fort():
    state = battle()
    brenda = card('brenda-and-her-cow', health=1)
    megan = card('megan-the-archer')
    state['sides']['opponent']['fort'] = 4
    state['sides']['opponent']['lanes'][0] = brenda
    state['sides']['player']['lanes'][0] = megan
    human_plan = {'orders': {megan['id']: 'attack'}}

    abandoned = engine.resolve_round(state, human_plan, {'orders': {brenda['id']: 'retreat'}})
    assert abandoned['status'] == 'finished' and abandoned['winner'] == 'player'

    plan = engine.heuristic_plan(engine.public_state(state, 'opponent'))
    defended = engine.resolve_round(state, human_plan, plan)
    assert plan['orders'][brenda['id']] == 'rest'
    assert defended['status'] == 'active'
    assert defended['sides']['opponent']['fort'] == 4
    assert [fallen['id'] for fallen in defended['sides']['opponent']['fallen']] == [brenda['id']]
    assert defended['sides']['opponent']['bench'] == []


def test_ai_still_guards_when_it_can_survive_and_cannot_trade():
    state = battle()
    brenda = card('brenda-and-her-cow', health=4)
    bruce = card('bruce-the-bear')
    state['sides']['opponent']['lanes'][0] = brenda
    state['sides']['player']['lanes'][0] = bruce

    plan = engine.heuristic_plan(engine.public_state(state, 'opponent'))
    result = engine.resolve_round(state, {'orders': {bruce['id']: 'attack'}}, plan)
    assert plan['orders'][brenda['id']] == 'guard'
    assert result['sides']['opponent']['lanes'][0]['health'] == 1
    assert result['sides']['opponent']['fort'] == 25


def test_ai_still_takes_an_affordable_trade_instead_of_resting():
    state = battle()
    gary = card('gary-the-gnome', health=1)
    megan = card('megan-the-archer', health=1)
    state['sides']['opponent']['lanes'][0] = gary
    state['sides']['player']['lanes'][0] = megan

    plan = engine.heuristic_plan(engine.public_state(state, 'opponent'))
    result = engine.resolve_round(state, {'orders': {megan['id']: 'attack'}}, plan)
    assert plan['orders'][gary['id']] == 'attack'
    assert result['sides']['opponent']['lanes'][0] is None
    assert result['sides']['player']['lanes'][0] is None
    assert result['sides']['opponent']['fort'] == 25

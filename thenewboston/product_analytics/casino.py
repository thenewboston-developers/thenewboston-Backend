"""Server-confirmed casino activity without wagers, cards, selections or fairness material."""

from .context import request_context
from .events import enqueue_event
from .game_context import remember_identity, saved_identity

GAMES = {'blackjack', 'let_it_ride', 'plinko', 'roulette', 'slots', 'video_poker'}
ACTIONS = {
    'blackjack': {'hit', 'stand', 'double'},
    'let_it_ride': {'ride', 'pull'},
    'video_poker': {'draw'},
}


def _key(bet):
    return f'casino_bet:{bet.pk}'


def _properties(bet, *, background=False):
    return {
        'game': bet.game,
        'game_category': 'casino',
        'bet_id': bet.pk,
        'activity_type': 'background' if background else 'player',
    }


def record_round_started(bet):
    if bet.game not in GAMES:
        return
    identity = remember_identity(_key(bet), bet.user_id)
    enqueue_event(
        f'casino_round_started:{bet.pk}',
        'casino_round_started',
        identity,
        _properties(bet),
        bet.created_date,
    )


def record_action_completed(bet, action, revision):
    if action not in ACTIONS.get(bet.game, set()):
        return
    identity = remember_identity(_key(bet), bet.user_id)
    enqueue_event(
        f'casino_action_completed:{bet.pk}:{revision}',
        'casino_action_completed',
        identity,
        {**_properties(bet), 'action': action},
    )


def record_round_completed(bet):
    if bet.game not in GAMES or bet.status != 'settled':
        return
    context = request_context()
    background = bet.settlement_reason == 'timeout' or not context or context['user_id'] != bet.user_id
    identity = saved_identity(_key(bet), background=background)
    if not background and identity.get('user_id') == bet.user_id:
        # A later player request belongs to its current session. Only refresh an
        # existing snapshot; settlement alone cannot opt an old, untracked bet in.
        identity = remember_identity(_key(bet), bet.user_id)
    outcome = 'push' if bet.payout == bet.total_stake else ('win' if bet.payout > bet.total_stake else 'loss')
    enqueue_event(
        f'casino_round_completed:{bet.pk}',
        'casino_round_completed',
        identity,
        {
            **_properties(bet, background=background),
            'outcome': outcome,
            'settlement_reason': bet.settlement_reason
            if bet.settlement_reason in {'completed', 'timeout'}
            else 'other',
        },
        bet.settled_at,
    )

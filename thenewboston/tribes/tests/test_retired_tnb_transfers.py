import copy
import hashlib
import json
from uuid import uuid4

import pytest

from thenewboston.tribes.models import ActionReceipt, Activity, MoneyEntry
from thenewboston.wallets.models import Wallet

from .test_integrity import action, client_for

pytestmark = pytest.mark.django_db(transaction=True)


def financial_state(game):
    tournament = game['tournament']
    tournament.refresh_from_db()
    state = copy.deepcopy(tournament.state)
    state.pop('last_produced_at', None)  # catch-up watermark may advance on a rejected action
    return {
        'state': state,
        'totals': (tournament.total_deposited, tournament.total_withdrawn, tournament.system_revenue),
        'wallets': list(
            Wallet.objects.filter(pk__in=[game['alice_wallet'].pk, game['bob_wallet'].pk])
            .order_by('pk')
            .values('pk', 'balance')
        ),
        'receipts': list(ActionReceipt.objects.filter(tournament=tournament).order_by('pk').values()),
        'ledger': list(MoneyEntry.objects.filter(tournament=tournament).order_by('pk').values()),
        'activity': list(Activity.objects.filter(tournament=tournament).order_by('pk').values()),
    }


@pytest.mark.parametrize('privileged', [False, True])
@pytest.mark.parametrize(
    ('amount', 'recipient'),
    [(5, 'bob'), (1000, 'bob'), (0, 'bob'), ('5', 'bob'), (5, 'alice'), (5, 'missing')],
)
def test_new_tribal_tnb_transfers_are_rejected_without_financial_or_history_changes(
    active_game, privileged, amount, recipient
):
    game = active_game
    actor = game['alice_wallet'].owner
    actor.is_staff = actor.is_superuser = privileged
    actor.save(update_fields=['is_staff', 'is_superuser'])
    client = client_for(actor)
    action(client, game['tournament'], 'treasury_deposit', amount=100)
    before = financial_state(game)
    # There is no scheduled work that could legitimately change this snapshot.
    assert not before['state']['jobs']
    target = game[f'{recipient}_tribe'] if recipient != 'missing' else 1_000_000_000

    error = action(
        client,
        game['tournament'],
        'transfer_tnb',
        amount=amount,
        recipient_tribe_id=target,
        expected=400,
    )

    assert error[0]['message'] == 'Unknown country game action.'
    assert financial_state(game) == before
    assert not ActionReceipt.objects.filter(tournament=game['tournament'], action='transfer_tnb').exists()


def test_legacy_transfer_receipt_replay_preserves_history_and_never_transfers_again(active_game):
    game = active_game
    tournament, actor = game['tournament'], game['alice_wallet'].owner
    action(game['alice'], tournament, 'treasury_deposit', amount=100)
    tournament.refresh_from_db()
    tribes = {tribe['id']: tribe for tribe in tournament.state['tribes']}
    # Recreate a transfer committed before removal, retaining its actual funds,
    # receipt and both tribes' permanent activity records.
    tribes[game['alice_tribe']]['treasury'] -= 5
    tribes[game['bob_tribe']]['treasury'] += 5
    tournament.save(update_fields=['state'])
    messages = {
        'alice': 'Sent 5 TNB from the treasury to Golden Legion.',
        'bob': 'Sent 5 TNB from Iron Wolves into the treasury.',
    }
    for owner, text in messages.items():
        Activity.objects.create(tournament=tournament, tribe_id=game[f'{owner}_tribe'], user=actor, text=text)
    payload = {
        'tournament_id': tournament.pk,
        'request_id': str(uuid4()),
        'action': 'transfer_tnb',
        'amount': 5,
        'recipient_tribe_id': game['bob_tribe'],
    }
    ActionReceipt.objects.create(
        tournament=tournament,
        actor=actor,
        request_id=payload['request_id'],
        fingerprint=hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
        action='transfer_tnb',
    )
    before = financial_state(game)

    for changes, status in (({}, 200), ({'amount': 6}, 409), ({'request_id': str(uuid4())}, 400)):
        response = game['alice'].post('/api/tribes/actions', {**payload, **changes}, format='json')
        assert response.status_code == status, response.data
        assert financial_state(game) == before

    for owner, text in messages.items():
        response = game[owner].get('/api/tribes/activity', {'tournament_id': tournament.pk})
        assert response.status_code == 200
        assert text in {entry['text'] for entry in response.data['results']}
    assert financial_state(game) == before

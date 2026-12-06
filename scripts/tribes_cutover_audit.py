"""Read-only audit for the OLD deployed Tribes engine; execute through Django shell.

Retained activity must use the old engine's exact financial wording. Unknown or
missing financial evidence fails rather than inventing a payout reconstruction.
Prints accounting IDs/amounts only, never wallet secrets or personal messages.
"""

import json
import re
from collections import defaultdict

from django.db import connection, transaction
from django.utils import timezone

from thenewboston.tribes.models import Tournament, TournamentRestart


def require(value, message):
    if not value:
        raise RuntimeError(message)


def audit(tournament, restart_receipts):
    state = tournament.state
    require(tournament.status == 'finished' and tournament.ends_at <= timezone.now(), 'Unfinished tournament')
    tribes = {tribe['id']: tribe for tribe in state['tribes']}
    listings = {listing['id']: listing for listing in state['listings']}
    activities = list(tournament.activity.order_by('id').values('id', 'tribe_id', 'user_id', 'text', 'created_at'))
    start_id = state.get('activity_start_id')
    if start_id is not None:
        require(activities and activities[0]['id'] == start_id, 'Missing restart activity boundary')
    require(activities, 'No retained activity to reconstruct payouts')
    ledger = list(tournament.money_entries.order_by('id').values(
        'id', 'wallet_id', 'wallet__owner_id', 'wallet__currency_id', 'amount', 'reason', 'created_at'
    ))
    require(all(row['wallet__currency_id'] == tournament.currency_id for row in ledger), 'Currency mismatch')
    require(sum(row['amount'] for row in ledger if row['amount'] > 0) == tournament.total_deposited,
            'Gross deposits differ from ledger')
    require(-sum(row['amount'] for row in ledger if row['amount'] < 0) == tournament.total_withdrawn,
            'Gross withdrawals differ from ledger')
    require(tournament.total_deposited - tournament.total_withdrawn == tournament.system_revenue,
            'Net reserve differs from revenue')
    current_ledger = [row for row in ledger if start_id is None or row['created_at'] >= activities[0]['created_at']]
    treasuries, original, filled, cancelled = defaultdict(int), {}, defaultdict(int), defaultdict(int)
    deposits, withdrawals, personal_cancellations = defaultdict(int), defaultdict(int), defaultdict(int)
    expected, actual = defaultdict(int), defaultdict(int)
    endings, opening_revenue = set(), 0
    for row in activities:
        text, tribe_id, user_id = row['text'], row['tribe_id'], row['user_id']
        match = re.fullmatch(r'Deposited (\d+) TNB from their wallet into the treasury\.', text)
        if match:
            amount = int(match[1])
            treasuries[tribe_id] += amount
            deposits[user_id] += amount
        match = re.fullmatch(r'Withdrew (\d+) TNB from the treasury into their wallet\.', text)
        if match:
            amount = int(match[1])
            treasuries[tribe_id] -= amount
            withdrawals[user_id] += amount
        match = re.fullmatch(r'Listed buy order #(\d+): (\d+) .+ at (\d+) TNB each, paid from (?:their wallet|the treasury)\.', text)
        if match:
            listing_id, quantity, price = map(int, match.groups())
            require(listing_id in listings and listing_id not in original, 'Missing or duplicate buy listing')
            require(listings[listing_id]['price'] == price, 'Buy listing price changed')
            original[listing_id] = quantity
        match = re.fullmatch(r'Filled order #(\d+) with .+: (\d+) .+ at (\d+) TNB each \((\d+) TNB (paid from|paid into) (their wallet|the treasury)\)\.', text)
        if match:
            listing_id, quantity, price, amount = map(int, match.groups()[:4])
            require(listing_id in listings and quantity * price == amount, 'Invalid fill evidence')
            require(listings[listing_id]['price'] == price, 'Fill price differs from listing')
            filled[listing_id] += quantity
            if match[6] == 'the treasury':
                treasuries[tribe_id] += amount if match[5] == 'paid into' else -amount
            if listings[listing_id]['user_id'] is None:
                opening_revenue += amount
        match = re.fullmatch(r'Order #(\d+) filled by .+: (\d+) .+ for (\d+) TNB \((paid into|paid from) (the treasury|the owner’s wallet)\)\.', text)
        if match:
            listing_id, quantity, amount = map(int, match.groups()[:3])
            require(listing_id in listings and listings[listing_id]['price'] * quantity == amount,
                    'Invalid owner fill evidence')
            if match[5] == 'the treasury':
                treasuries[tribe_id] += amount if match[4] == 'paid into' else -amount
        match = re.fullmatch(r'Cancelled order #(\d+): (\d+) .+ at (\d+) TNB each; .+\.', text)
        if match:
            listing_id, quantity, price = map(int, match.groups())
            require(listing_id in listings and listings[listing_id]['price'] == price, 'Invalid cancellation evidence')
            cancelled[listing_id] += quantity
            listing = listings[listing_id]
            if listing['kind'] == 'buy' and listing['account'] == 'personal':
                personal_cancellations[listing['user_id']] += quantity * price
        if text == 'The Great War is complete. Remaining treasury TNB was divided equally among the roster.':
            require(tribe_id not in endings, 'Repeated final settlement activity')
            endings.add(tribe_id)
    require(endings == set(tribes), 'Missing final settlement activity')
    personal_escrow = defaultdict(int)
    personal_final = defaultdict(int)
    for listing_id, listing in listings.items():
        if listing['kind'] != 'buy':
            continue
        require(listing_id in original, f'Missing original quantity for buy order {listing_id}')
        require(listing['quantity'] == 0, 'Unrefunded buy order')
        remaining = original[listing_id] - filled[listing_id] - cancelled[listing_id]
        require(remaining >= 0, 'Negative reconstructed buy remainder')
        if listing['account'] == 'personal':
            personal_escrow[listing['user_id']] += original[listing_id] * listing['price']
            personal_final[listing['user_id']] += remaining * listing['price']
            expected[listing['user_id']] += remaining * listing['price']
    land_revenue = 0
    for job in state['jobs']:
        require(job['status'] not in ('queued', 'working'), 'Unfinished terminal work')
        if job['kind'] == 'settle' and job['status'] == 'completed':
            treasuries[job['tribe_id']] -= job['reserved_tnb']
            land_revenue += job['reserved_tnb']
    historical_revenue = 0
    for receipt in restart_receipts:
        previous = receipt.snapshot.get(str(tournament.pk))
        if previous:
            historical_revenue = previous['system_revenue']
    require(historical_revenue + opening_revenue + land_revenue == tournament.system_revenue,
            'Retained activity does not reconstruct cumulative system revenue')
    for reason, reconstructed, sign in (
        ('treasury_deposit', deposits, 1), ('treasury_withdraw', withdrawals, -1),
        ('buy_order_escrow', personal_escrow, 1), ('buy_order_refund', personal_cancellations, -1),
    ):
        recorded = defaultdict(int)
        for row in current_ledger:
            if row['reason'] == reason:
                recorded[row['wallet__owner_id']] += sign * row['amount']
        require(dict(recorded) == {key: value for key, value in reconstructed.items() if value},
                f'{reason}: activity and wallet ledger differ')
    splits = []
    for tribe_id, tribe in tribes.items():
        require(tribe['treasury'] == 0 and treasuries[tribe_id] >= 0, 'Invalid terminal treasury')
        members = sorted(member['id'] for member in tribe['members'])
        require(members, 'Empty terminal tribe')
        share, remainder = divmod(treasuries[tribe_id], len(members))
        splits.append({'tribe_id': tribe_id, 'split_total': treasuries[tribe_id], 'share': share, 'remainder': remainder})
        for index, user_id in enumerate(members):
            expected[user_id] += share + int(index < remainder)
    refunds = [row for row in current_ledger if row['reason'] == 'tournament_refund']
    require(len({row['wallet__owner_id'] for row in refunds}) == len(refunds), 'Duplicate terminal refund')
    for row in refunds:
        require(row['amount'] < 0 and row['created_at'] >= tournament.ends_at, 'Invalid final refund')
        actual[row['wallet__owner_id']] -= row['amount']
    expected = {key: value for key, value in expected.items() if value}
    require(dict(actual) == expected, f'Tournament {tournament.pk}: per-player final refunds differ')
    return {'tournament_id': tournament.pk, 'result': 'passed', 'splits': splits,
            'personal_final_buy_refunds': dict(personal_final), 'expected_final_refunds': expected,
            'actual_final_refunds': dict(actual), 'refund_money_entry_ids': [row['id'] for row in refunds],
            'total_revenue': tournament.system_revenue, 'historical_revenue': historical_revenue,
            'current_land_revenue': land_revenue, 'current_opening_market_revenue': opening_revenue}


with transaction.atomic():
    with connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
    restart_receipts = list(TournamentRestart.objects.order_by('created_at', 'pk'))
    results = [audit(tournament, restart_receipts) for tournament in Tournament.objects.order_by('pk')]
    print(json.dumps(results, sort_keys=True))

#!/usr/bin/env python3
"""Compare local decrypted cutover exports; performs no database/network operations.

Usage: python3 tribes-preservation-audit.py before.json after.json
   or: feed {"before": ..., "after": ...} (or [before, after]) through stdin.
Wallet balance differences are reported for reconciliation, never called safe.
"""

import hashlib
import json
import sys


def require(condition, message):
    if not condition:
        raise ValueError(message)


def indexed(rows, label):
    result = {row['id']: row for row in rows}
    require(len(result) == len(rows), f'{label}: duplicate IDs')
    return result


def audit(before, after):
    before, after = [value.get('data', value) for value in (before, after)]
    bt, at = before['tables'], after['tables']
    counts = {}
    for name in ('tribes.MoneyEntry', 'tribes.ActionReceipt', 'tribes.TournamentRestart'):
        old, new = indexed(bt[name], name), indexed(at[name], name)
        require(old == new, f'{name}: rows changed, disappeared, or were added')
        counts[name] = len(old)
    old = indexed(bt['tribes.Tournament'], 'old tournaments')
    new = indexed(at['tribes.Tournament'], 'new tournaments')
    require(set(old) == {1, 2}, 'Unexpected source tournament IDs')
    require(set(old) <= set(new), 'Source tournament accounting row missing')
    require({key for key, row in new.items() if row.get('gameplay_retired_at')} == {1, 2},
            'Retired tournaments are not exactly IDs 1 and 2')
    for key, row in old.items():
        require(not row.get('gameplay_retired_at'), f'{key}: source already retired')
        require(new[key]['state'] == {}, f'{key}: gameplay state was not cleared')
        stable = lambda value: {k: v for k, v in value.items() if k not in ('state', 'gameplay_retired_at')}
        require(stable(row) == stable(new[key]), f'{key}: retained tournament fields changed')
    for name in ('tribes.TournamentParticipant', 'tribes.Activity', 'tribes.DiplomacyReadReceipt', 'tribes.PlotState'):
        if name in at:
            require(not any(row['tournament_id'] in old for row in at[name]), f'{name}: retired gameplay remains')
    require(not bt.get('tribes.TournamentRevenueTransfer', []), 'Source already contains revenue transfers')
    transfers = at['tribes.TournamentRevenueTransfer']
    require(len(transfers) == 2 and {row['tournament_id'] for row in transfers} == {1, 2},
            'Expected exactly one revenue transfer for each tournament')
    require(sum(row['amount'] for row in transfers) == 35986, 'Transfer sum is not 35,986 TNB')
    for row in transfers:
        source = old[row['tournament_id']]
        for field in ('total_deposited', 'total_withdrawn', 'system_revenue'):
            require(row['source_' + field] == source[field], f'Transfer source {field} changed')
        require(row['amount'] == source['system_revenue'], 'Transfer differs from source revenue')
        evidence = row['source_money_entries']
        digest = hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        require(digest == row['source_sha256'], 'Archived financial evidence checksum failed')
        source_ids = sorted(entry['id'] for entry in bt['tribes.MoneyEntry']
                            if entry['tournament_id'] == row['tournament_id'])
        require(sorted(entry['id'] for entry in evidence) == source_ids, 'Archived wallet receipt IDs differ')
    transitions = at['tribes.TribesTransition']
    require(len(transitions) == 1, 'Expected one transition receipt')
    require(transitions[0]['specification']['tournament_ids'] == [1, 2], 'Transition selected wrong tournaments')
    require(transitions[0]['result']['retired_tournament_ids'] == [1, 2], 'Transition retired wrong tournaments')
    bw, aw = indexed(before['wallets'], 'old wallets'), indexed(after['wallets'], 'new wallets')
    require(set(bw) <= set(aw), 'A pre-cutover wallet disappeared')
    changes = []
    for key, row in bw.items():
        require((row['owner_id'], row['currency_id']) == (aw[key]['owner_id'], aw[key]['currency_id']),
                f'Wallet {key}: owner/currency changed')
        if row['balance'] != aw[key]['balance']:
            changes.append({'wallet_id': key, 'owner_id': row['owner_id'], 'currency_id': row['currency_id'],
                            'before': row['balance'], 'after': aw[key]['balance'],
                            'delta': aw[key]['balance'] - row['balance']})
    return {'financial_preservation': 'passed', 'preserved_rows': counts, 'retired_ids': [1, 2],
            'revenue_transfer_count': 2, 'revenue_transferred_tnb': 35986,
            'operation_key': transitions[0]['operation_key'], 'wallets_preserved': len(bw),
            'wallet_balance_changes': changes, 'wallet_review_required': bool(changes),
            'added_wallet_ids': sorted(set(aw) - set(bw))}


if __name__ == '__main__':
    try:
        if len(sys.argv) == 3:
            with open(sys.argv[1]) as handle:
                before = json.load(handle)
            with open(sys.argv[2]) as handle:
                after = json.load(handle)
        else:
            require(len(sys.argv) == 1, 'Provide before.json after.json, or JSON via stdin')
            payload = json.load(sys.stdin)
            before, after = payload if isinstance(payload, list) else (payload['before'], payload['after'])
        print(json.dumps(audit(before, after), sort_keys=True))
    except (ValueError, KeyError, TypeError) as error:
        print(json.dumps({'financial_preservation': 'FAILED', 'error': str(error)}))
        sys.exit(1)

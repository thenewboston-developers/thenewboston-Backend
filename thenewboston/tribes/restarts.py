"""Audited, atomic playtest restarts; wallet history is never reset."""

import copy
from collections import defaultdict
from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from thenewboston.general.utils.transfers import transfer_coins
from thenewboston.social.models import Post

from .management.commands.verify_tribes import verify_tournament
from .models import Tournament, TournamentRestart
from .services import _conserve, _log, _money, _publish, _require_admin, _wallets, new_state

RESTART_ACTIVITY_TEXT = (
    'Restarted the tournament. Production, inventory, and territory were reset; your tribe and chat are unchanged.'
)


def _refunds(tournament):
    refunds = defaultdict(int)
    treasuries = {tribe['id']: tribe['treasury'] for tribe in tournament.state['tribes']}
    for listing in tournament.state['listings']:
        if listing['kind'] != 'buy':
            continue
        amount = listing['quantity'] * listing['price']
        if listing['account'] == 'personal':
            refunds[listing['user_id']] += amount
        else:
            treasuries[listing['tribe_id']] += amount
    for job in tournament.state['jobs']:
        if job['kind'] == 'settle' and job['status'] in ('queued', 'working'):
            treasuries[job['tribe_id']] += job['reserved_tnb']
    for tribe in tournament.state['tribes']:
        members = sorted(member['id'] for member in tribe['members'])
        share, remainder = divmod(treasuries[tribe['id']], len(members))
        for index, user_id in enumerate(members):
            refunds[user_id] += share + int(index < remainder)
    return dict(refunds)


def _fresh_state(tournament):
    previous = tournament.state
    state = new_state()
    # Never recycle IDs: retries and old clients must not target new jobs/plots.
    state['next_id'] = previous['next_id']
    state['messages'] = copy.deepcopy(previous['messages'])
    state['tribes'] = copy.deepcopy(previous['tribes'])
    for tribe in state['tribes']:
        tribe['treasury'], tribe['inventory'] = 0, {}
        tribe.pop('market_allowances', None)
        for member in tribe['members']:
            state['players'][str(member['id'])] = {
                'id': member['id'],
                'username': member['username'],
                'inventory': {},
                'production': {},
                'experience': {},
            }
    return state


@transaction.atomic
def restart_tournaments(
    *, tournament_ids, start_date, timezone_name, actor, target_balance, operation_key, apply=False
):
    """Dry-run by default; one receipt makes a completed operation safe to retry."""
    _require_admin(actor)
    if type(target_balance) is not int or not 0 <= target_balance <= 1_000_000_000:
        raise ValidationError('Choose a valid target wallet balance.')
    operation_key = UUID(str(operation_key))
    tournament_ids = sorted(set(tournament_ids))
    if not tournament_ids:
        raise ValidationError('Select at least one tournament.')
    specification = {
        'tournament_ids': tournament_ids,
        'start_date': start_date.isoformat(),
        'timezone': timezone_name,
        'funding_user_id': actor.pk,
        'target_balance': target_balance,
    }
    tournaments = list(Tournament.objects.select_for_update().filter(pk__in=tournament_ids).order_by('pk'))
    if len(tournaments) != len(tournament_ids):
        raise ValidationError('A selected tournament does not exist.')
    receipt = TournamentRestart.objects.filter(operation_key=operation_key).first()
    if receipt:
        if receipt.specification != specification:
            raise ValidationError('That restart key was already used with different settings.')
        return {**receipt.result, 'already_applied': True}
    zone = ZoneInfo(timezone_name)
    now = timezone.now()
    snapshots, plans, refund_totals = {}, [], defaultdict(int)
    participants = set()
    for tournament in tournaments:
        verify_tournament(tournament)
        if tournament.status == 'finished':
            raise ValidationError('A finished tournament cannot be restarted.')
        local_time = tournament.starts_at.astimezone(zone).time().replace(tzinfo=None)
        starts_at = datetime.combine(start_date, local_time, tzinfo=zone)
        if not now < starts_at < tournament.ends_at:
            raise ValidationError(f'{tournament.title}: restart must be in the future and before its existing end.')
        participants.update(tournament.participants.values_list('user_id', flat=True))
        refunds = _refunds(tournament)
        for user_id, amount in refunds.items():
            refund_totals[user_id] += amount
        snapshots[str(tournament.pk)] = {
            'state': copy.deepcopy(tournament.state),
            'status': tournament.status,
            'starts_at': tournament.starts_at.isoformat(),
            'ends_at': tournament.ends_at.isoformat(),
            'total_deposited': tournament.total_deposited,
            'total_withdrawn': tournament.total_withdrawn,
            'system_revenue': tournament.system_revenue,
            'balance_settings': copy.deepcopy(tournament.balance_settings),
        }
        plans.append(
            {
                'id': tournament.pk,
                'title': tournament.title,
                'starts_at': starts_at.isoformat(),
                'ends_at': tournament.ends_at.isoformat(),
                'refunds': refunds,
                'roster': [
                    {'tribe': tribe['name'], 'captain_id': tribe['founder_id'], 'members': tribe['members']}
                    for tribe in tournament.state['tribes']
                ],
            }
        )
    wallets = _wallets(tournaments[0], participants | set(refund_totals) | {actor.pk})
    currency = tournaments[0].currency
    if currency.ticker != 'TNB' or currency.domain:
        raise ValidationError('Playtest top-ups require the internal TNB currency.')
    if any(t.currency_id not in (None, currency.pk) for t in tournaments):
        raise ValidationError('All restarted tournaments must use the same TNB currency.')
    topups = []
    for user_id in sorted(participants):
        before = wallets[user_id].balance
        refunded = refund_totals[user_id]
        amount = max(0, target_balance - before - refunded)
        if user_id == actor.pk and amount:
            raise ValidationError('The funding player must already have the target balance after refunds.')
        topups.append(
            {
                'user_id': user_id,
                'username': wallets[user_id].owner.username,
                'balance_before': before,
                'refund': refunded,
                'topup': amount,
                'balance_after': before + refunded + amount,
            }
        )
    total = sum(row['topup'] for row in topups)
    if wallets[actor.pk].balance + refund_totals[actor.pk] < total:
        raise ValidationError('The funding wallet cannot cover the planned top-ups.')
    if actor.pk in participants and wallets[actor.pk].balance + refund_totals[actor.pk] - total < target_balance:
        raise ValidationError('Top-ups would leave the funding player below the target balance.')
    for row in topups:
        if row['user_id'] == actor.pk:
            row['balance_after'] -= total
    result = {'operation_key': str(operation_key), 'tournaments': plans, 'players': topups, 'total_topup': total}
    if not apply:
        transaction.set_rollback(True)
        return {**result, 'applied': False}
    for tournament, plan in zip(tournaments, plans, strict=True):
        for user_id, amount in sorted(plan['refunds'].items()):
            if amount:
                _money(tournament, wallets[user_id], -amount, 'tournament_restart_refund')
        tournament.state = _fresh_state(tournament)
        tournament.starts_at = datetime.fromisoformat(plan['starts_at'])
        tournament.status = 'upcoming'
        tournament.currency = currency
        _conserve(tournament)
        tournament.activity.all().delete()
        for tribe in tournament.state['tribes']:
            marker = _log(tournament, tribe['id'], actor.pk, RESTART_ACTIVITY_TEXT)
            tournament.state.setdefault('activity_start_id', marker.pk)
        tournament.save()
    for row in topups:
        if row['topup']:
            transfer_coins(
                sender_wallet=wallets[actor.pk], recipient_wallet=wallets[row['user_id']], amount=row['topup']
            )
            post = Post.objects.create(
                owner=actor,
                recipient_id=row['user_id'],
                content=f'Tribes playtest restart: topping up your wallet to {target_balance:,} TNB. Thanks for helping test!',
                price_currency=currency,
                price_amount=row['topup'],
            )
            row['transfer_post_id'] = post.pk
            _publish(wallets[row['user_id']])
    if total:
        _publish(wallets[actor.pk])
    for row in topups:
        if row['user_id'] == actor.pk:
            row['balance_after'] = wallets[actor.pk].balance
    result['funding_balance_after'] = wallets[actor.pk].balance
    result['applied'] = True
    for tournament in tournaments:
        verify_tournament(tournament)
    TournamentRestart.objects.create(
        operation_key=operation_key, actor=actor, specification=specification, snapshot=snapshots, result=result
    )
    return result

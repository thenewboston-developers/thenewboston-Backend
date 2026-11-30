"""Validated, tournament-specific playtest rules and exact replenishing market allowances."""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError as ActionValidationError

from .rules import LAND, QUEUE_SECONDS, TRADE_ITEMS

DEFAULT_BALANCE = {
    'land_costs': {'tnb': 100, 'lumber': 20, 'stone': 20, 'bread': 10},
    'settlement_seconds': 7200,
    'starting_territory': ['plains', 'forest', 'quarry', 'iron_deposit', 'coal_deposit', 'wilderness'],
    'market_allowances': {item: {'capacity': 100, 'refill_per_hour': 50} for item in TRADE_ITEMS},
}


def _positive(value, label, maximum=1_000_000):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValidationError(f'{label} must be a whole number from 1 to {maximum}.')


def resolve_balance(overrides=None):
    """Allow partial overrides, but reject typos and configurations that strand a tribe without a resource."""
    if overrides is None:
        overrides = {}
    if not isinstance(overrides, dict) or set(overrides) - set(DEFAULT_BALANCE):
        raise ValidationError('Balance settings must be an object containing only documented rule names.')
    result = deepcopy(DEFAULT_BALANCE)
    for key, value in overrides.items():
        if key == 'land_costs':
            if not isinstance(value, dict) or set(value) - set(result[key]):
                raise ValidationError('land_costs may contain only tnb, lumber, stone, and bread.')
            result[key].update(value)
        elif key == 'market_allowances':
            if not isinstance(value, dict) or set(value) - set(TRADE_ITEMS):
                raise ValidationError('market_allowances must name tradable resources or tools.')
            for item, rule in value.items():
                if not isinstance(rule, dict) or set(rule) - {'capacity', 'refill_per_hour'}:
                    raise ValidationError(f'{item} allowance may contain only capacity and refill_per_hour.')
                result[key][item].update(rule)
        else:
            result[key] = value
    for item, amount in result['land_costs'].items():
        _positive(amount, f'land_costs.{item}')
    _positive(result['settlement_seconds'], 'settlement_seconds', QUEUE_SECONDS)
    terrain = result['starting_territory']
    if (
        not isinstance(terrain, list)
        or not 6 <= len(terrain) <= 9
        or any(not isinstance(item, str) or item not in LAND for item in terrain)
        or not set(LAND).issubset(terrain)
    ):
        raise ValidationError('starting_territory must contain 6–9 plots, including each of the six terrain types.')
    for item, rule in result['market_allowances'].items():
        for key, value in rule.items():
            _positive(value, f'market_allowances.{item}.{key}')
    return result


def validate_balance_settings(value):
    resolve_balance(value)


def balance_for(tournament):
    return resolve_balance(tournament.balance_settings)


def _bucket(tournament, tribe, item, now):
    rule = balance_for(tournament)['market_allowances'][item]
    bucket = tribe.get('market_allowances', {}).get(item)
    tokens = Decimal(rule['capacity'])
    if bucket:
        elapsed = max(Decimal(0), Decimal(str((now - parse_datetime(bucket['updated_at'])).total_seconds())))
        tokens = min(tokens, Decimal(bucket['tokens']) + elapsed * rule['refill_per_hour'] / 3600)
    return rule, tokens


def allowance_snapshot(tournament, tribe, now):
    if tribe is None:
        return None
    result = {}
    for item in TRADE_ITEMS:
        rule, tokens = _bucket(tournament, tribe, item, now)
        seconds = (Decimal(rule['capacity']) - tokens) * 3600 / rule['refill_per_hour']
        result[item] = {
            **rule,
            'available': int(tokens),
            'full_at': (now + timedelta(seconds=float(seconds))).isoformat(),
        }
    return result


def consume_allowance(tournament, tribe, item, quantity, now):
    if item not in TRADE_ITEMS:
        return
    rule, tokens = _bucket(tournament, tribe, item, now)
    if quantity > tokens:
        raise ActionValidationError(
            f'Your tribe can buy only {int(tokens)} more {item.replace("_", " ")} right now. '
            f'The shared allowance replenishes by {rule["refill_per_hour"]} per hour, up to {rule["capacity"]}.'
        )
    tribe.setdefault('market_allowances', {})[item] = {
        'tokens': str(tokens - quantity),
        'updated_at': now.isoformat(),
    }

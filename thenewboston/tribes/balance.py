"""Validated per-tournament country rules; no market purchase throttles."""

from copy import deepcopy

from django.core.exceptions import ValidationError

DEFAULT_BALANCE = {
    'land_costs': {'tnb': 100, 'lumber': 20, 'stone': 20, 'bread': 10},
    'settlement_seconds': 7200,
    'election_count': 1,
    'election_seconds': 86400,
    # How long a vote to replace a leader between elections stays open
    'overthrow_seconds': 86400,
}


def resolve_balance(overrides=None):
    overrides = {} if overrides is None else overrides
    if not isinstance(overrides, dict) or set(overrides) - set(DEFAULT_BALANCE):
        raise ValidationError('Unknown country tournament balance setting.')
    result = deepcopy(DEFAULT_BALANCE)
    for key, value in overrides.items():
        if key == 'land_costs':
            if not isinstance(value, dict) or set(value) - set(result[key]):
                raise ValidationError('land_costs may contain only tnb, lumber, stone and bread.')
            result[key].update(value)
        else:
            result[key] = value
    values = [
        *result['land_costs'].values(),
        result['settlement_seconds'],
        result['election_seconds'],
        result['overthrow_seconds'],
    ]
    if any(type(v) is not int or not 1 <= v <= 86400 for v in values):
        raise ValidationError('Costs and durations must be whole numbers from 1 through 86400.')
    if type(result['election_count']) is not int or not 1 <= result['election_count'] <= 30:
        raise ValidationError('election_count must include the first election and be from 1 through 30.')
    return result


def validate_balance_settings(value):
    resolve_balance(value)


def balance_for(tournament):
    return resolve_balance(tournament.balance_settings)

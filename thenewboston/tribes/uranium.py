"""Hourly uranium discovery rolls with persistent bad-luck protection.

The private tournament seed and a persistent roll number make lazy catch-up identical to frequent sweeps.
A read-only probability preview never draws a roll or advances time.
"""

import hashlib


def odds(tracker, *, level=None):
    base = 5 if level is None else 10 + 5 * (level - 1)
    empty = tracker.get('uranium_empty_hours', 0)
    return {
        'chance_based': True,
        'chance_per_hour': min(100, base + empty) / 100,
        'base_chance_per_hour': base / 100,
        'empty_hours': empty,
        'expected_hours': round(100 / base, 2),
    }


def seconds_to_roll(tracker):
    return max(0.000001, 3600 - tracker.get('uranium_seconds', 0))


def roll(seed, identity, number, chance):
    value = int.from_bytes(hashlib.sha256(f'{seed}:{identity}:{number}'.encode()).digest()[:8], 'big')
    return chance >= 1 or value / (1 << 64) < chance


def advance(tracker, seconds, *, seed, identity, level=None):
    """Consume up to one hour (the production clock stops at each roll), returning whether one ore was found."""
    elapsed = tracker.get('uranium_seconds', 0) + seconds
    if elapsed < 3600 - 1e-6:
        tracker['uranium_seconds'] = elapsed
        return False
    tracker['uranium_seconds'] = max(0, elapsed - 3600)
    number = tracker.get('uranium_rolls', 0)
    found = roll(seed, identity, number, odds(tracker, level=level)['chance_per_hour'])
    tracker['uranium_rolls'] = number + 1
    tracker['uranium_empty_hours'] = 0 if found else tracker.get('uranium_empty_hours', 0) + 1
    return found

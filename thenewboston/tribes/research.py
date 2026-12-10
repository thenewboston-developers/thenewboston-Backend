"""Country-wide recipe knowledge and the six stages of education.

Knowledge belongs to a country for the tournament, not to the citizen who funded
the prototype. Raw ingredients can be traded without researching them.
"""

from .rules import RECIPES


def known_recipes(tribe):
    return {item for item, recipe in RECIPES.items() if not recipe.get('research_level', 0)} | set(
        tribe.get('known_recipes', [])
    )


def level_name(level):
    return f'School {level}' if level <= 3 else f'University {level - 3}'


def missing_prerequisites(tribe, item):
    known = known_recipes(tribe)
    return sorted(
        ingredient for ingredient in RECIPES[item]['inputs'] if ingredient in RECIPES and ingredient not in known
    )


def school_upgrade(balance, level):
    if level >= 6:
        return None
    return {'level': level + 1, 'inputs': balance['school_costs'][str(level + 1)], 'seconds': 3600 * level}

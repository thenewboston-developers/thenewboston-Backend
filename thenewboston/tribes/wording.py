"""Plain English for the country record.

An entry a player caused is shown after their name, so its text starts with a verb in lower case ("queued a
barricade."). An entry nobody caused is a sentence of its own ("The tournament began.").
"""

from .rules import BUILDINGS, CAPITAL, DEFENSES, FOOD, UNITS

# Goods counted like water rather than like apples: "10 lumber", never "10 lumbers"
MASS = {
    'bread',
    'coal',
    'fish',
    'iron_ore',
    'leather',
    'lumber',
    'oil',
    'smoked_fish',
    'stone',
    'timber',
    'wheat',
    'flint',
    'clay',
    'copper',
    'tin',
    'saltpeter',
    'sulfur',
    'latex',
    'bauxite',
    'rare_earths',
    'tantalum',
    'beryllium',
    'uranium_ore',
    'pitch',
    'bronze',
    'charcoal',
    'gunpowder',
    'iron_shot',
    'steel',
    'aluminum',
    'cement',
    'concrete',
    'fuel',
    'rubber',
    'copper_wire',
    'barbed_wire',
    'plastic',
    'rocket_fuel',
    'yellowcake',
    'enriched_uranium',
}
# Things whose names do not take an ending: they are plural already, or only part of the name is counted
PLURALS = {
    'rocket_artillery': 'rocket artillery',
    'sea_mines': 'sea mines',
    'tank_traps': 'tank traps',
    'trench_and_barbed_wire': 'trenches and barbed wire',
}
# What an entry is about. The record can be narrowed to one of these.
TOPICS = ('work', 'stores', 'market', 'land', 'tribe')
HUNGRY = (
    'The country has run out of meals. Until it has bread or smoked fish again, everything but wheat and fish comes '
    'in at half speed.'
)
FED = 'The country has meals again. Harvests are back to full speed.'


def name(item):
    return item.replace('_', ' ')


def plural(item):
    word = name(item)
    if item in MASS:
        return word
    if item in PLURALS:
        return PLURALS[item]
    if word.endswith('y') and word[-2] not in 'aeiou':
        return f'{word[:-1]}ies'
    return f'{word}es' if word.endswith(('s', 'x', 'ch', 'sh')) else f'{word}s'


def target(item):
    """What an attack is aimed at. A country's town hall is its capital: "Canada’s capital", "India’s trebuchet"."""
    return 'capital' if item == CAPITAL else name(item)


def a(item):
    """One of something: "a barricade", "an axe"."""
    word = name(item)
    return f'{"an" if word[0] in "aeiou" else "a"} {word}'


def amount(item, quantity):
    """How much of something: "a stone block", "37 stone blocks", "10 lumber"."""
    if quantity == 1 and item not in MASS:
        return a(item)
    return f'{quantity:,} {plural(item)}'


def tnb(value):
    return f'{value:,} TNB'


def plot_name(plot):
    """The name the map gives a plot, counted from 1 like the map does."""
    return f'{name(plot["terrain"]).capitalize()} ({plot["x"] + 1}, {plot["y"] + 1})'


def store(account, items, owner='their'):
    """Where goods are kept: a player's own pack, or the country's warehouse or food store."""
    if account == 'personal':
        return f'{owner} pack'
    food = {item in FOOD for item in ([items] if isinstance(items, str) else items)}
    if food == {True}:
        return 'the food store'
    return 'the warehouse and the food store' if True in food else 'the warehouse'


def purse(account, owner='their'):
    """Where TNB is kept: a player's own wallet, or the country's treasury."""
    return 'the treasury' if account == 'tribe' else f'{owner} wallet'


def placed(item):
    """Whether the thing stands on a plot rather than sitting in a pack or store."""
    return item in BUILDINGS or item in DEFENSES or item in UNITS


def goods(amounts):
    """Several goods in one breath: "50 timber", "50 timber and 30 stone", "50 timber, 30 stone and a pickaxe"."""
    return together([amount(item, quantity) for item, quantity in amounts.items() if quantity])


def together(parts):
    """Several things in one breath: "a", "a and b", "a, b and c"."""
    return parts[0] if len(parts) == 1 else f'{", ".join(parts[:-1])} and {parts[-1]}'


def standing(rows):
    """Several things that stand on tiles, each with its plot: "12 barricades and a tank on Land (3, 4)"."""
    plots = {}
    for item, plot in rows:
        amounts = plots.setdefault(plot_name(plot), {})
        amounts[item] = amounts.get(item, 0) + 1
    return together([f'{goods(amounts)} on {place}' for place, amounts in plots.items()])


def job(work, plot=None, level=None):
    """What a job is, as the thing that was queued, cancelled or paid for."""
    item, kind = work['item'], work['kind']
    if kind == 'gather' and item == 'uranium_ore':
        hours = work.get('planned_duration_seconds', work['quantity'] * 360) / 3600
        return f'searching for uranium ore for {hours:g} {"hour" if hours == 1 else "hours"}'
    if kind == 'gather':
        return f'gathering {amount(item, work.get("expected_amount", work["quantity"]))}'
    if kind == 'settle':
        return f'the claim on {plot_name(plot)}' if plot else 'a land claim'
    if kind == 'research':
        return f'research into {name(item)}'
    # Only what stands on a tile is somewhere: goods made by hand have no place, and the country has one furnace
    # and one workshop
    where = f' on {plot_name(plot)}' if plot else ''
    if kind in ('repair', 'rearm'):
        return f'{"repairs to" if kind == "repair" else "ammunition for"} the {name(item)}{where}'
    if kind == 'upgrade':
        return f'an upgrade of the {name(item)}{where}{f" to level {level}" if level else ""}'
    if placed(item):
        return f'{a(item)}{where}'
    return amount(item, work['quantity'])


def finished(work, plot=None, level=None):
    """What a finished job did, after the name of the player who did it."""
    item, kind = work['item'], work['kind']
    where = f' on {plot_name(plot)}' if plot else ''
    if kind == 'settle':
        return f'settled {plot_name(plot)}. It now belongs to the country.' if plot else 'settled new land.'
    if kind == 'research':
        return f'finished researching {name(item)}. The whole country now knows the recipe.'
    if kind in ('repair', 'rearm'):
        return f'{"repaired" if kind == "repair" else "re-armed"} the {name(item)}{where}.'
    if kind == 'upgrade':
        return f'upgraded the {name(item)}{where}{f" to level {level}" if level else ""}.'
    if placed(item):
        return f'built {a(item)}{where}.'
    if work['completed']:
        return f'{"gathered" if kind == "gather" else "crafted"} {amount(item, work["completed"])}.'
    if item == 'uranium_ore':
        return 'finished searching for uranium ore without a find.'
    # Only an ordinary gather can end with nothing because the ground it worked had run dry
    return f'finished gathering {plural(item)}. There {"was" if item in MASS else "were"} none left to gather.'


def stopped(work):
    """What a gather that ran out of room in its gatherer's pack did, after the name of the gatherer."""
    item = work['item']
    if work['completed']:
        return f'gathered {amount(item, work["completed"])} and stopped: their pack was full.'
    return f'could not gather {plural(item)}: their pack was full.'

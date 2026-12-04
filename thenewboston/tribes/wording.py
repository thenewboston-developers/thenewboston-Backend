"""Plain English for the country record.

An entry a player caused is shown after their name, so its text starts with a verb in lower case ("queued a
barricade."). An entry nobody caused is a sentence of its own ("The tournament began.").
"""

from .rules import BUILDINGS, DEFENSES, FOOD, UNITS

# Goods counted like water rather than like apples: "10 lumber", never "10 lumbers"
MASS = {'bread', 'coal', 'fish', 'iron_ore', 'leather', 'lumber', 'oil', 'smoked_fish', 'stone', 'timber', 'wheat'}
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
    if word.endswith('y') and word[-2] not in 'aeiou':
        return f'{word[:-1]}ies'
    return f'{word}es' if word.endswith(('s', 'x', 'ch', 'sh')) else f'{word}s'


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
    """Where goods are kept: a player's own pack, or the country's warehouse or silo."""
    if account == 'personal':
        return f'{owner} pack'
    food = {item in FOOD for item in ([items] if isinstance(items, str) else items)}
    if food == {True}:
        return 'the silo'
    return 'the warehouse and the silo' if True in food else 'the warehouse'


def purse(account, owner='their'):
    """Where TNB is kept: a player's own wallet, or the country's treasury."""
    return 'the treasury' if account == 'tribe' else f'{owner} wallet'


def placed(item):
    """Whether the thing stands on a plot rather than sitting in a pack or store."""
    return item in BUILDINGS or item in DEFENSES or item in UNITS


def job(work, plot=None, level=None):
    """What a job is, as the thing that was queued, cancelled or paid for."""
    item, kind = work['item'], work['kind']
    where = f' on {plot_name(plot)}' if plot else ''
    if kind == 'gather':
        return f'gathering {amount(item, work.get("expected_amount", work["quantity"]))}'
    if kind == 'settle':
        return f'the claim on {plot_name(plot)}' if plot else 'a land claim'
    if kind == 'upgrade':
        return f'an upgrade of the {name(item)}{where}{f" to level {level}" if level else ""}'
    if item in UNITS:
        return a(item)
    if placed(item):
        return f'{a(item)}{where}'
    return amount(item, work['quantity'])


def finished(work, plot=None, level=None):
    """What a finished job did, after the name of the player who did it."""
    item, kind = work['item'], work['kind']
    where = f' on {plot_name(plot)}' if plot else ''
    if kind == 'settle':
        return f'settled {plot_name(plot)}. It now belongs to the country.' if plot else 'settled new land.'
    if kind == 'upgrade':
        return f'upgraded the {name(item)}{where}{f" to level {level}" if level else ""}.'
    if item in UNITS:
        return f'built {a(item)}. It waits in the armory for the leader to place it.'
    if placed(item):
        return f'built {a(item)}{where}.'
    # What a job made counts everything it produced; what found no room was lost on the way
    kept = work['completed'] - work.get('output_lost', 0)
    doing = 'gathering' if kind == 'gather' else 'crafting'
    if kept > 0:
        return f'{"gathered" if kind == "gather" else "crafted"} {amount(item, kept)}.'
    return f'finished {doing} {plural(item)}. None of {"it" if item in MASS else "them"} found room.'

"""Put the record written before 0012 into the plain wording the game writes now, and give each entry its topic.

Old sentences are told apart by their shape. One that is not recognised keeps its words, apart from a doubled name and
a capital after the name. The same loss written over and over becomes one entry that counts all of it. Nothing here
touches game state.
"""

import re

from django.conf import settings
from django.db import migrations

MASS = {'bread', 'coal', 'fish', 'iron ore', 'leather', 'lumber', 'oil', 'smoked fish', 'stone', 'timber', 'wheat'}
FOOD = {'wheat', 'fish', 'bread', 'smoked fish'}
RAW = {'timber', 'stone', 'iron ore', 'coal', 'wheat', 'animal hide', 'fish', 'oil'}
UNITS = {'battering ram', 'scorpion', 'catapult', 'fire thrower', 'trebuchet', 'bombard', 'war galley'}
DEFENSES = {'barricade', 'stone wall', 'fortress'}
BUILDINGS = {
    'lumber camp',
    'iron mine',
    'coal mine',
    'farm',
    'hunting lodge',
    'quarry',
    'dock',
    'oil well',
    'furnace',
    'workshop',
    'warehouse',
    'silo',
    'house',
}
PLACED = UNITS | DEFENSES | BUILDINGS
BEGAN = 'The tournament began. Every founding citizen has a house and three days of food.'
SYSTEM = {
    'The tournament began with shelter and three days of food for every starting member.': BEGAN,
    'Country is hungry; non-food harvesting is halved.': (
        'The country has run out of meals. Until it has bread or smoked fish again, everything but wheat and fish '
        'comes in at half speed.'
    ),
    'Country has food again.': 'The country has meals again. Harvests are back to full speed.',
    'Tournament settled; remaining treasury was split equally among current members.': (
        'The tournament ended. The TNB left in the treasury was split equally among its citizens.'
    ),
}
PACK, STORAGE = 'their pack', 'the country storage'
PLACE = f'({PACK}|{STORAGE})'
NUMBER = r'([\d,]+)'


def number(text):
    return int(text.replace(',', ''))


def plural(word):
    if word in MASS:
        return word
    if word.endswith('y') and word[-2] not in 'aeiou':
        return f'{word[:-1]}ies'
    return f'{word}es' if word.endswith(('s', 'x', 'ch', 'sh')) else f'{word}s'


def a(word):
    return f'{"an" if word[0] in "aeiou" else "a"} {word}'


def amount(word, quantity):
    return a(word) if quantity == 1 and word not in MASS else f'{quantity:,} {plural(word)}'


def tnb(text):
    return f'{number(text):,} TNB'


def store(place, word):
    if place == PACK:
        return PACK
    return 'the food store' if word in FOOD else 'the warehouse'


def work(word):
    """What a job was, where the old entry named only the thing it was about."""
    if word == 'land':
        return 'a land claim'
    if word in PLACED:
        return a(word)
    return f'gathering {word}' if word in RAW else f'crafting {plural(word)}'


def plot_name(plot):
    return f'{str(plot.get("terrain", "plot")).replace("_", " ").capitalize()} ({plot["x"] + 1}, {plot["y"] + 1})'


class World:
    """What an old entry points at by number: the tournament's countries, plots and listings."""

    def __init__(self, state):
        state = state if isinstance(state, dict) else {}
        self.countries = {row.get('id'): row.get('name') for row in state.get('tribes') or []}
        plots = [plot for plot in state.get('plots') or [] if 'x' in plot and 'y' in plot]
        self.plots = {plot.get('id'): plot for plot in plots}
        self.places = {(plot['x'], plot['y']): plot for plot in plots}
        self.listings = {row.get('id'): row.get('kind') for row in state.get('listings') or []}


def completed(m, world, country):
    item, kind = m[1], m[2]
    if kind == 'settle':
        return 'settled new land.', 'land'
    if kind == 'upgrade':
        return f'upgraded the {item}.', 'work'
    if kind == 'gather':
        return f'finished gathering {item}.', 'work'
    return (f'built {a(item)}.' if item in PLACED else f'finished crafting {plural(item)}.'), 'work'


def queued(m, world, country):
    kind, item = m[1], m[2]
    if kind == 'settle':
        text = 'queued a land claim.'
    elif kind == 'upgrade':
        text = f'queued an upgrade of the {item}.'
    elif kind == 'gather':
        text = f'queued gathering {item}.'
    else:
        text = f'queued {a(item) if item in PLACED else plural(item)}.'
    return text + (' It may not all fit.' if m[3] else ''), 'land' if kind == 'settle' else 'work'


def cancelled(m, world, country):
    topic = 'land' if m[1] == 'land' else 'work'
    if m[2].startswith('country'):
        left = f'left the country, so their work on {a(m[1]) if m[1] in PLACED else plural(m[1])} was cancelled.'
        return f'{left} The unused materials went back to the country.', topic
    return f'cancelled {work(m[1])}. The unused materials went back to where they came from.', topic


def claimed(m, world, country):
    x, y = int(m[1]), int(m[2])
    plot = world.places.get((x, y))
    name = plot_name(plot) if plot else f'plot ({x + 1}, {y + 1})'
    return f'started a claim on {name}. Its cost is set aside until it is settled.', 'land'


def deployed(m, world, country):
    item, plot = m[1], world.plots.get(int(m[2]))
    text = f'placed {a(item)}{f" on {plot_name(plot)}" if plot else ""}'
    if item in DEFENSES:
        return f'{text}.', 'land'
    if m[3] == 'none':
        return f'{text}. No target yet.', 'land'
    return f'{text}, aimed at {world.countries.get(int(m[3])) or "a country that has left"}.', 'land'


def listed(m, world, country):
    quantity, item, personal = number(m[1]), m[2], m[5] == 'personal'
    price = f'{tnb(m[4])}{" each" if quantity > 1 else ""}'
    goods = amount(item, quantity)
    if m[3] == 'buy':
        return f'posted an order to buy {goods} at {price}, paid from {"their wallet" if personal else "the treasury"}.'
    if item in UNITS or item in DEFENSES:
        return f'listed {goods} for sale at {price}.'
    return f'listed {goods} from {store(PACK if personal else STORAGE, item)} for sale at {price}.'


def filled(m, world, country):
    goods, price = amount(m[3], number(m[2])), tnb(m[4])
    kind = world.listings.get(int(m[1]))
    if kind not in ('sell', 'buy'):
        return f'traded {goods} for {price} on the market.'
    return f'{"bought" if kind == "sell" else "sold"} {goods} for {price}.'


def transferred(m, world, country):
    goods, origin, name, destination = amount(m[2], number(m[1])), store(m[3], m[2]), m[4], store(m[5], m[2])
    if country and name != country:
        return f'sent {goods} from {origin} to {name}.'
    if origin == destination:
        return f'gave {goods} from {origin} to a fellow citizen.'
    return f'moved {goods} from {origin} to {destination}.'


def wrote(m, world, country):
    return 'wrote in the country chat.' if m[1] == country else f'sent a letter to {m[1]}.'


def changed_message(m, world, country):
    verb = m[1].lower()
    return f'{verb} a message in the country chat.' if m[2] == country else f'{verb} a letter to {m[2]}.'


def joined(m, world, country):
    fee, payer = number(m[3]), m[4]
    if not fee:
        return f'joined {m[2]}.'
    if payer == 'personal':
        return f'joined {m[2]} and paid the {fee:,} TNB immigration fee.'
    return f'joined {m[2]}. {"The treasury" if payer == "tribe" else "Their inviter"} paid the {fee:,} TNB fee.'


def resolved(m, world, country):
    if m[3] == 'rejected':
        return f'turned down {m[1]}’s {m[2]} to join.'
    return 'declined the invitation to join.' if m[3] == 'declined' else f'withdrew their {m[2]} to join.'


def overflow(m, world, country):
    verb, goods = m[1].lower(), amount(m[3], number(m[2]))
    return f'{verb} {goods}{m[4] or ""}{m[5] or ""}: {m[7]}'


# Old shape, then what it says now. A plain string answer belongs to the topic named beside it.
SHAPES = [
    (r'(Edited|Deleted) a message to (.+)\.', changed_message, 'tribe'),
    (
        r'(Pinned|Unpinned) a message in (.+)\.',
        lambda m, w, c: f'{m[1].lower()} a message in {m[2].replace("a tribe that", "a country that")}.',
        'tribe',
    ),
    (r'Completed (.+) \((\w+)\)\.', completed, None),
    (r'Queued (\w+): (.+?)\.( Expected storage overflow\.)?', queued, None),
    (
        r'Cancelled order #\d+; committed goods or TNB unlocked\.',
        lambda m, w, c: 'took a listing off the market. What was set aside for it was returned.',
        'market',
    ),
    (r'Cancelled (.+); unused (materials returned to their source|country goods returned)\.', cancelled, None),
    (r'Claimed plot \((\d+), (\d+)\); payment and materials reserved until completion\.', claimed, None),
    (
        rf'Paid {NUMBER} TNB to complete (.+)\.',
        lambda m, w, c: f'paid {tnb(m[1])} to finish {work(m[2])} at once.',
        'work',
    ),
    (r'Demolished (.+) without refund\.', lambda m, w, c: f'demolished {a(m[1])}. Nothing was refunded.', 'land'),
    (
        rf'Collected {NUMBER} (.+); the rest remains in the building\.',
        lambda m, w, c: f'collected {amount(m[2], number(m[1]))}. The rest did not fit and stayed in the building.',
        'work',
    ),
    (r'Deployed (.+) at plot (\d+); target (\d+|none)\.', deployed, None),
    (rf'Listed {NUMBER} (.+) to (sell|buy) for {NUMBER} TNB each \((tribe|personal)\)\.', listed, 'market'),
    (rf'(?:\S+ f|F)illed order #(\d+): {NUMBER} (.+) for {NUMBER} TNB\.', filled, 'market'),
    (rf'Transferred {NUMBER} (.+?) from {PLACE} to (.+) {PLACE}\.', transferred, 'stores'),
    (
        rf'Received {NUMBER} (.+) from (.+)\.',
        lambda m, w, c: f'sent {amount(m[2], number(m[1]))} from {m[3]} to {store(STORAGE, m[2])}.',
        'stores',
    ),
    (rf'treasury deposit: {NUMBER} TNB\.', lambda m, w, c: f'put {tnb(m[1])} into the treasury.', 'stores'),
    (rf'treasury withdraw: {NUMBER} TNB\.', lambda m, w, c: f'took {tnb(m[1])} out of the treasury.', 'stores'),
    (r'Sent a message to (.+)\.', wrote, 'tribe'),
    (r'Changed the country emblem\.', lambda m, w, c: 'changed the country’s emblem.', 'tribe'),
    (r'(\S+) was invited to join\.', lambda m, w, c: f'invited {m[1]} to join.', 'tribe'),
    (r'\S+ applied to join\.', lambda m, w, c: 'applied to join.', 'tribe'),
    (r'\S+ moved to (.+)\.', lambda m, w, c: f'moved to {m[1]}.', 'tribe'),
    (rf'(\S+) joined (.+); immigration fee {NUMBER} TNB, paid by (\w+)\.', joined, 'tribe'),
    (
        r'(\S+) was removed without an immigration fee\.',
        lambda m, w, c: f'removed {m[1]} from the country.',
        'tribe',
    ),
    (r"(\S+)'s (application|invitation) was (rejected|declined|cancelled)\.", resolved, 'tribe'),
    (r"(\S+)'s invitation was withdrawn\.", lambda m, w, c: f'withdrew the invitation sent to {m[1]}.', 'tribe'),
    (
        rf"\S+ agreed to a fee of up to {NUMBER} TNB for (\S+)'s (application|invitation)\.",
        lambda m, w, c: f'agreed to a fee of up to {tnb(m[1])} for {m[2]}’s {m[3]}.',
        'tribe',
    ),
    # What a full store could not take, as one line for each job
    (
        rf'(Put|Lost) {NUMBER} (?:gathered|crafted) (.+?)( in their pack)?( and lost {NUMBER})?: (.+ full\.)',
        overflow,
        'work',
    ),
]
SHAPES = [(re.compile(shape), answer, topic) for shape, answer, topic in SHAPES]
PLACED_BY_ADMIN = re.compile(r'Admin assigned (\S+) to their real country, free of charge\.')
LOST = re.compile(rf'Lost {NUMBER} (?:gathered |crafted )?(.+): {PLACE} was full\.')


def lost(item, quantity, place):
    return f'lost {amount(item, quantity)}: {store(place, item)} was full.'


def reword(apps, schema_editor):
    database = schema_editor.connection.alias
    Activity = apps.get_model('tribes', 'Activity')
    Tournament = apps.get_model('tribes', 'Tournament')
    User = apps.get_model(settings.AUTH_USER_MODEL)
    changed, removed, unknown = [], [], []
    tournament_id, world = None, None
    # Losses still being counted: a player's run of the same loss ends with the next other thing they do
    counting = {}
    rows = Activity.objects.using(database).order_by('tournament_id', 'tribe_id', 'pk')
    for row in rows.iterator(chunk_size=2000):
        if row.tournament_id != tournament_id:
            tournament_id, counting = row.tournament_id, {}
            world = World(Tournament.objects.using(database).values_list('state', flat=True).get(pk=tournament_id))
        country = world.countries.get(row.tribe_id)
        author = (row.tribe_id, row.user_id)
        loss = LOST.fullmatch(row.text) if row.user_id else None
        if loss:
            run = counting.setdefault(author, {}).get(loss.group(2, 3))
            if run:
                run['quantity'] += number(loss[1])
                run['row'].text = lost(loss[2], run['quantity'], loss[3])
                removed.append(row.pk)
                continue
            counting[author][loss.group(2, 3)] = {'quantity': number(loss[1]), 'row': row}
            row.text, row.topic = lost(loss[2], number(loss[1]), loss[3]), 'work'
            changed.append(row)
            continue
        if row.user_id is None:
            if row.text in SYSTEM:
                row.text = SYSTEM[row.text]
                changed.append(row)
            continue
        counting.pop(author, None)
        placed = PLACED_BY_ADMIN.fullmatch(row.text)
        if placed:
            # The organizer acts for the tournament, so the entry names no player as its author
            row.text, row.user_id = f'The organizer placed {placed[1]} in {country or "this country"}.', None
            changed.append(row)
            continue
        for shape, answer, topic in SHAPES:
            match = shape.fullmatch(row.text)
            if match:
                result = answer(match, world, country)
                row.text, row.topic = (result, topic) if isinstance(result, str) else result
                changed.append(row)
                break
        else:
            unknown.append(row)
    # An entry of no known shape is still shown after its author's name: drop a second copy of that name, and the
    # capital that would follow it, unless the sentence opens with somebody else's name
    words = {row.text.split(' ', 1)[0].removesuffix("'s") for row in unknown}
    users = User.objects.using(database)
    names = dict(users.filter(pk__in={row.user_id for row in unknown}).values_list('pk', 'username'))
    usernames = set(users.filter(username__in=words).values_list('username', flat=True))
    for row in unknown:
        author = names.get(row.user_id)
        text = row.text.removeprefix(f'{author} ') if author else row.text
        if text[:1].isupper() and text[1:2].islower() and text.split(' ', 1)[0].removesuffix("'s") not in usernames:
            text = text[0].lower() + text[1:]
        if text != row.text:
            row.text = text
            changed.append(row)
    Activity.objects.using(database).bulk_update(changed, ['text', 'topic', 'user'], batch_size=500)
    for start in range(0, len(removed), 500):
        Activity.objects.using(database).filter(pk__in=removed[start : start + 500]).delete()


class Migration(migrations.Migration):
    dependencies = [
        ('tribes', '0012_activity_topic'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [migrations.RunPython(reword, migrations.RunPython.noop)]

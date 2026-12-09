"""The public log of the market, and the trades made before it existed.

Until now a trade was written only into the record of each country it touched, as a sentence (`services._fill`). The
log of earlier trades is read back from those sentences. The entry of the player who filled a listing gives the goods,
what they cost and who was on the other side. When that side belonged to another country, that country's entry comes
right after it and says which country it was. Which listing an old trade filled is not known, nor which citizen listed
a country's goods. A sentence of any other shape is left out. Nothing here touches game state.
"""

import re

import django.db.models.deletion
import django.db.models.expressions
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models

# The goods the market traded when this was written, and those counted like water rather than like apples
ITEMS = (
    'timber',
    'stone',
    'iron_ore',
    'coal',
    'wheat',
    'animal_hide',
    'fish',
    'oil',
    'lumber',
    'iron_ingot',
    'leather',
    'stone_block',
    'pickaxe',
    'axe',
    'bread',
    'smoked_fish',
    'battering_ram',
    'scorpion',
    'catapult',
    'fire_thrower',
    'trebuchet',
    'bombard',
    'war_galley',
)
MASS = {'bread', 'coal', 'fish', 'iron_ore', 'leather', 'lumber', 'oil', 'smoked_fish', 'stone', 'timber', 'wheat'}
PRICE = r' for (?P<total>[\d,]+) TNB\.'
# What the player who filled a listing reads: they bought goods on offer, or sold goods into a request
BOUGHT = re.compile(rf'bought (?P<goods>.+?)(?P<shared> for the country)? from (?P<party>.+){PRICE}')
SOLD = re.compile(
    rf'sold (?P<goods>.+?) from (?P<store>their pack|the warehouse and the food store|the warehouse|the food store) '
    rf'to (?P<party>.+){PRICE}'
)
# What the other country reads about the same sale. Its purchases read like the buyer's own, unless the goods were
# the country's: then they come "from the country".
SOLD_TO = re.compile(rf'sold (?P<goods>.+?) to (?P<party>.+){PRICE}')
# Entries of one trade are written together; anything further apart is another trade
SAME_TRADE_SECONDS = 5


def _plural(item):
    word = item.replace('_', ' ')
    if item in MASS:
        return word
    if word.endswith('y') and word[-2] not in 'aeiou':
        return f'{word[:-1]}ies'
    return f'{word}es' if word.endswith(('s', 'x', 'ch', 'sh')) else f'{word}s'


def _one(item):
    word = item.replace('_', ' ')
    return f'{"an" if word[0] in "aeiou" else "a"} {word}'


def goods(text):
    """The item and quantity of "a stone block", "37 stone blocks" or "10 lumber", or None."""
    for item in ITEMS:
        if item not in MASS and text == _one(item):
            return item, 1
    match = re.fullmatch(r'([\d,]+) (.+)', text)
    if match:
        for item in ITEMS:
            if match[2] == _plural(item):
                return item, int(match[1].replace(',', ''))
    return None


def backfill(apps, schema_editor):
    Activity = apps.get_model('tribes', 'Activity')
    MarketTrade = apps.get_model('tribes', 'MarketTrade')
    Tournament = apps.get_model('tribes', 'Tournament')
    User = apps.get_model('users', 'User')
    for tournament in Tournament.objects.filter(gameplay_retired_at__isnull=True).only('pk', 'state').iterator():
        state = tournament.state or {}
        countries = {tribe['name']: tribe['id'] for tribe in state.get('tribes', [])}
        players = {player.get('username'): int(user_id) for user_id, player in state.get('players', {}).items()}
        rows = (
            Activity.objects.filter(
                tournament_id=tournament.pk, topic='market', pk__gte=state.get('activity_start_id') or 0
            )
            .order_by('pk')
            .values('pk', 'tribe_id', 'user_id', 'text', 'created_at')
        )
        trades = []
        # The last trade read, with its entry and the side of it whose country the next entry may name
        last = None
        for row in rows.iterator():
            text = row['text']
            follows = (
                last is not None
                and last['row']['user_id'] == row['user_id']
                and last['row']['tribe_id'] != row['tribe_id']
                and (row['created_at'] - last['row']['created_at']).total_seconds() < SAME_TRADE_SECONDS
            )
            sold = SOLD.fullmatch(text)
            bought = None if sold else BOUGHT.fullmatch(text)
            # The other country's entry about the trade just read says which country its side belonged to. A buyer
            # for the country reads `for the country` in their own record only.
            mirror = (
                (not sold and not bought and SOLD_TO.fullmatch(text))
                or (bought and bought['party'] == 'the country')
                or (follows and text == last['row']['text'].replace(' for the country from ', ' from ', 1))
            )
            if mirror:
                if follows and last['other'] is not None:
                    setattr(last['trade'], f'{last["other"]}_tribe_id', row['tribe_id'])
                last = None
                continue
            last = None
            match = sold or bought
            if not match:
                continue
            parsed = goods(match['goods'])
            total = int(match['total'].replace(',', ''))
            if parsed is None or parsed[1] < 1 or total % parsed[1]:
                continue
            item, quantity = parsed
            party = match['party']
            if party == 'the market':
                other = {'user_id': None, 'tribe_id': None, 'account': 'market'}
            elif party in countries:
                other = {'user_id': None, 'tribe_id': countries[party], 'account': 'tribe'}
            else:
                # A player whose listing was filled. They belonged to the filler's country unless the next entry,
                # written for their own country, says otherwise.
                other = {'user_id': players.get(party), 'tribe_id': row['tribe_id'], 'account': 'personal'}
                if other['user_id'] is None and party != 'another player':
                    other['user_id'] = User.objects.filter(username=party).values_list('pk', flat=True).first()
            if sold:
                account = 'personal' if match['store'] == 'their pack' else 'tribe'
            else:
                account = 'tribe' if match['shared'] else 'personal'
            filler = {'user_id': row['user_id'], 'tribe_id': row['tribe_id'], 'account': account}
            buyer, seller = (other, filler) if sold else (filler, other)
            trade = MarketTrade(
                tournament_id=tournament.pk,
                item=item,
                quantity=quantity,
                price=total // quantity,
                total=total,
                buyer_id=buyer['user_id'],
                buyer_tribe_id=buyer['tribe_id'],
                buyer_account=buyer['account'],
                seller_id=seller['user_id'],
                seller_tribe_id=seller['tribe_id'],
                seller_account=seller['account'],
                created_at=row['created_at'],
            )
            trades.append(trade)
            personal = other['account'] == 'personal'
            last = {'row': row, 'trade': trade, 'other': ('buyer' if sold else 'seller') if personal else None}
        MarketTrade.objects.bulk_create(trades, batch_size=500)


class Migration(migrations.Migration):
    dependencies = [
        ('tribes', '0016_country_chat_read_positions'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='MarketTrade',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('listing_id', models.PositiveBigIntegerField(blank=True, null=True)),
                ('item', models.CharField(max_length=40)),
                ('quantity', models.PositiveBigIntegerField()),
                ('price', models.PositiveBigIntegerField()),
                ('total', models.PositiveBigIntegerField()),
                ('buyer_tribe_id', models.PositiveIntegerField(blank=True, null=True)),
                (
                    'buyer_account',
                    models.CharField(
                        choices=[('personal', 'personal'), ('tribe', 'tribe'), ('market', 'market')], max_length=8
                    ),
                ),
                ('seller_tribe_id', models.PositiveIntegerField(blank=True, null=True)),
                (
                    'seller_account',
                    models.CharField(
                        choices=[('personal', 'personal'), ('tribe', 'tribe'), ('market', 'market')], max_length=8
                    ),
                ),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                (
                    'buyer',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='+',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    'seller',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='+',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    'tournament',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name='trades', to='tribes.tournament'
                    ),
                ),
            ],
            options={
                'constraints': [
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                'total',
                                django.db.models.expressions.CombinedExpression(
                                    models.F('price'), '*', models.F('quantity')
                                ),
                            )
                        ),
                        name='tribes_trade_total',
                    )
                ],
            },
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]

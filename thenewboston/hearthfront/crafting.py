"""Timed crafting with exact progress settlement across bank and stance changes."""

import math
import secrets

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from thenewboston.hearthfront.models import Account

from . import alliances, campaign, catalog, services
from .alliance_models import Alliance, AllianceMembership, CraftInventory, CraftProject
from .models import Card, Match, Player


def supplies():
    definitions = (
        ('herbs', 'Healing Herbs', 3),
        ('ore', 'Iron Shards', 6),
        ('essence', 'Wild Essence', 12),
        ('linen', 'Linen Scraps', 4),
        ('resin', 'Amber Resin', 8),
        ('moonstone', 'Moonstone Dust', 15),
    )
    prices = getattr(settings, 'BATTLE_CRAFT_SUPPLY_PRICES', {})
    return {
        key: {'id': key, 'name': name, 'price': int(prices.get(key, default_price))}
        for key, name, default_price in definitions
    }


def drop_rules():
    return {
        'chance': float(getattr(settings, 'BATTLE_CRAFT_DROP_CHANCE', 0.5)),
        'quantity': 1,
        'weights': dict(getattr(settings, 'BATTLE_CRAFT_DROP_WEIGHTS', {'herbs': 60, 'ore': 30, 'essence': 10})),
    }


def award_victory_supplies(match):
    """Settle an ordinary match once, under the caller's existing player lock.

    Personal inventory writers all hold this player lock. Acquiring the alliance
    domain lock here would invert their domain -> player lock order. Finished
    historical matches and the separate WarBattle model never receive drops.
    The caller saves the outcome marker and inventory in the same transaction.
    """
    if (
        not isinstance(match, Match)
        or match.status != 'active'
        or match.state.get('status') != 'finished'
        or '_supply_rewards' in match.state
    ):
        return
    match.state['_supply_rewards'] = []
    if match.state.get('winner') != 'player' or match.state.get('finish_reason') == 'conceded':
        return
    rules = drop_rules()
    if secrets.randbelow(10_000) >= round(rules['chance'] * 10_000):
        return
    roll = secrets.randbelow(sum(rules['weights'].values()))
    for material_id, weight in rules['weights'].items():
        if roll < weight:
            inventory, _ = CraftInventory.objects.get_or_create(player=match.player)
            if inventory.materials.get(material_id, 0) >= services.MAX_COINS:
                return
            inventory.materials = alliances.adjust_counts(inventory.materials, {material_id: rules['quantity']})
            inventory.save(update_fields=['materials'])
            match.state['_supply_rewards'] = [
                {'material_id': material_id, 'name': supplies()[material_id]['name'], 'amount': rules['quantity']}
            ]
            return
        roll -= weight


def recipes():
    tiers = alliances.rules()['forge_tiers']
    result = {
        'healing-potion': {
            'id': 'healing-potion',
            'name': 'Healing Potion',
            'scope': 'personal',
            'output_definition_id': 'healing-potion',
            'ingredients': {'herbs': 2},
            'required_balance': 0,
            'duration_seconds': int(getattr(settings, 'BATTLE_CRAFT_PERSONAL_SECONDS', 60)),
            'unlock_description': 'Available from the start. Craft at your personal workshop with Healing Herbs.',
        },
        'rage-brew': {
            'id': 'rage-brew',
            'name': 'Rage Brew',
            'scope': 'alliance',
            'output_definition_id': 'rage-brew',
            'ingredients': {'herbs': 2, 'essence': 1},
            'required_balance': tiers[0],
            'duration_seconds': int(getattr(settings, 'BATTLE_CRAFT_RAGE_SECONDS', 300)),
            'unlock_description': f'Your alliance must be Ready for war and keep {tiers[0]:,} coins in its bank.',
        },
        'ward': {
            'id': 'ward',
            'name': 'Ward',
            'scope': 'alliance',
            'output_definition_id': 'ward',
            'ingredients': {'ore': 3, 'essence': 2},
            'required_balance': tiers[1],
            'duration_seconds': int(getattr(settings, 'BATTLE_CRAFT_WARD_SECONDS', 900)),
            'unlock_description': f'Your alliance must be Ready for war and keep {tiers[1]:,} coins in its bank.',
        },
    }
    for recipe_id, ingredients, duration in (
        ('field-bandage', {'herbs': 1}, 45),
        ('trail-rations', {'herbs': 3}, 120),
        ('whetstone', {'ore': 1}, 60),
        ('bark-buckler', {'ore': 1, 'herbs': 1}, 90),
        ('mending-wrap', {'herbs': 2, 'linen': 2}, 150),
    ):
        result[recipe_id] = {
            'id': recipe_id,
            'name': catalog.CARD_DEFINITIONS[recipe_id]['name'],
            'scope': 'personal',
            'output_definition_id': recipe_id,
            'ingredients': ingredients,
            'required_balance': 0,
            'duration_seconds': duration,
            'unlock_description': 'Available from the start. Craft with supplies in your personal workshop.',
        }
    for recipe_id, ingredients, duration, required_balance in (
        ('amber-edge', {'resin': 2, 'ore': 1, 'essence': 1}, 360, tiers[0]),
        ('moonwell-flask', {'herbs': 2, 'linen': 1, 'moonstone': 1}, 900, tiers[1]),
        ('moonweave-mantle', {'linen': 3, 'resin': 2, 'moonstone': 2}, 1500, tiers[2]),
    ):
        result[recipe_id] = {
            'id': recipe_id,
            'name': catalog.CARD_DEFINITIONS[recipe_id]['name'],
            'scope': 'alliance',
            'output_definition_id': recipe_id,
            'ingredients': ingredients,
            'required_balance': required_balance,
            'duration_seconds': duration,
            'unlock_description': (
                f'Your alliance must be Ready for war and keep {required_balance:,} coins in its bank.'
            ),
        }
    return result


def recipes_json(scope):
    return [
        {**recipe, 'output': dict(catalog.CARD_DEFINITIONS[recipe['output_definition_id']])}
        for recipe in recipes().values()
        if recipe['scope'] == scope
    ]


def forge_slots(alliance):
    return sum(alliance.bank_coins >= threshold for threshold in alliances.rules()['forge_tiers'])


def paused_reason(project, alliance=None, slot_index=None):
    if project.status != 'active' or not project.alliance_id:
        return None
    alliance = alliance or project.alliance
    if alliance.state == 'war':
        return 'Crafting pauses during war.'
    if alliance.state != 'ready':
        return 'Become ready for war to advance this project.'
    if alliance.bank_coins < project.required_balance:
        return f'The bank needs {project.required_balance} coins for this recipe.'
    if slot_index is None:
        active_ids = list(
            alliance.projects.filter(status='active').order_by('created_at', 'id').values_list('id', flat=True)
        )
        slot_index = active_ids.index(project.id) if project.id in active_ids else -1
    if slot_index >= forge_slots(alliance):
        return 'Raise the bank balance to restore this forge slot.'
    return None


def project_json(project, alliance=None, slot_index=None):
    return {
        'id': str(project.id),
        'recipe_id': project.recipe_id,
        'output_definition_id': project.output_definition_id,
        'ingredients': project.ingredients,
        'required_balance': project.required_balance,
        'duration_seconds': project.duration_seconds,
        'progress_seconds': project.progress_seconds,
        'remaining_seconds': math.ceil(max(0, project.duration_seconds - project.progress_seconds)),
        'status': project.status,
        'paused_reason': paused_reason(project, alliance, slot_index),
        'created_at': project.created_at.isoformat(),
        'completed_at': project.completed_at.isoformat() if project.completed_at else None,
    }


def projects_json(alliance):
    """Keep every queued project, with one shared slot ordering and bounded history."""
    active = list(alliance.projects.filter(status='active').order_by('created_at', 'id'))
    completed = alliance.projects.filter(status='completed').order_by('-completed_at', '-id')[:100]
    return [project_json(project, alliance, index) for index, project in enumerate(active)] + [
        project_json(project, alliance) for project in completed
    ]


def forge_json(alliance):
    return {
        'id': str(alliance.id),
        'name': alliance.name,
        'state': alliance.state,
        'bank_coins': alliance.bank_coins,
        'materials': alliance.materials,
        'forge_slots': forge_slots(alliance),
        'projects': projects_json(alliance),
    }


def _complete(project, now, alliance=None):
    if project.status != 'active':
        return
    project.status, project.completed_at = 'completed', now
    project.progress_seconds = project.duration_seconds
    if alliance:
        alliance.items = alliances.adjust_counts(alliance.items, {project.output_definition_id: 1})
        alliance.save(update_fields=['items'])
        alliances.event(
            alliance,
            None,
            'craft_completed',
            f'The forge completed {catalog.CARD_DEFINITIONS[project.output_definition_id]["name"]}.',
            {'project_id': str(project.pk)},
        )
    else:
        Card.objects.create(owner_id=project.player_id, definition_id=project.output_definition_id, health=1)
    project.save(update_fields=['status', 'completed_at', 'progress_seconds'])


def advance_alliance_projects(alliance, now=None):
    """Advance all eligible slots on one shared clock, including freed slots."""
    now = now or timezone.now()
    projects = list(alliance.projects.filter(status='active').order_by('created_at', 'id'))
    if not projects:
        return
    # Every bank/state/start/capture mutation settles first, keeping these checkpoints
    # aligned. Honour later checkpoints as well for newly created/imported projects.
    cursor = min(p.updated_at for p in projects)
    while cursor < now:
        active = [p for p in projects if p.status == 'active']
        eligible = [
            p
            for p in active[: forge_slots(alliance)]
            if alliance.state == 'ready' and alliance.bank_coins >= p.required_balance and p.updated_at <= cursor
        ]
        future = [p.updated_at for p in active if p.updated_at > cursor]
        end = min([now, *future])
        if eligible:
            from datetime import timedelta

            duration = min(max(0, p.duration_seconds - p.progress_seconds) for p in eligible)
            # datetime rounds fractional seconds to microseconds. A float residue
            # below half a microsecond must still move this clock forward, or an
            # almost-complete project can loop forever while holding the bank lock.
            microseconds = max(1, math.ceil(duration * 1_000_000))
            end = min(end, cursor + timedelta(microseconds=microseconds))
            elapsed = (end - cursor).total_seconds()
            for project in eligible:
                project.progress_seconds = min(project.duration_seconds, project.progress_seconds + elapsed)
                if project.progress_seconds >= project.duration_seconds:
                    _complete(project, end, alliance)
        if end == cursor and not eligible:
            break
        cursor = end
    for project in projects:
        project.updated_at = max(project.updated_at, now)
    CraftProject.objects.bulk_update(projects, ['progress_seconds', 'updated_at'])


def advance_personal_projects(player, now=None):
    now = now or timezone.now()
    for project in CraftProject.objects.filter(player=player, status='active'):
        elapsed = max(0, (now - project.updated_at).total_seconds())
        project.progress_seconds = min(project.duration_seconds, project.progress_seconds + elapsed)
        project.updated_at = max(project.updated_at, now)
        if project.progress_seconds >= project.duration_seconds:
            _complete(project, now)
        project.save(update_fields=['progress_seconds', 'updated_at'])


def _overview(player):
    inventory, _ = CraftInventory.objects.get_or_create(player=player)
    membership = AllianceMembership.objects.select_related('alliance').filter(player=player).first()
    alliance = alliances.advance_alliance(membership.alliance) if membership else None
    return {
        'materials': inventory.materials,
        'supplies': list(supplies().values()),
        'recipes': recipes_json('personal'),
        'alliance_recipes': recipes_json('alliance'),
        'alliance': forge_json(alliance) if alliance else None,
        'drop_rules': drop_rules(),
        'readiness_guide': (
            'Six personal recipes are available immediately. Join an alliance, fund its bank, and become Ready for war '
            'to unlock five more recipes across three crafting tiers. The required coins stay in the bank; ingredients '
            'are spent when you start crafting. Alliance projects pause during peace, war, or while the bank is below '
            'their requirement. '
            'The recipe book shows every available recipe; battles drop supplies, not recipes. '
            'Linen Scraps, Amber Resin, and Moonstone Dust are available in the supply shop.'
        ),
        'projects': [project_json(p) for p in player.craft_projects.order_by('-created_at')[:100]],
        'account': Account.objects.values('account_number', 'balance').get(pk=player.account_id),
    }


@transaction.atomic
def overview(player):
    alliances.lock_domain()
    player = alliances.lock_players(player)[player.pk]
    advance_personal_projects(player)
    return _overview(player)


@transaction.atomic
def buy_supplies(player, material_id, amount, request_id=None):
    alliances.lock_domain()
    player = alliances.lock_players(player)[player.pk]
    payload = dict(operation='supplies', material_id=material_id, amount=amount)

    def perform():
        if not isinstance(material_id, str) or material_id not in supplies():
            raise services.GameError('Unknown crafting material.')
        count = alliances.quantity(amount)
        cost = supplies()[material_id]['price'] * count
        services.spend(player, cost, 'craft_supplies', f'Bought {count} {supplies()[material_id]["name"]}')
        inventory, _ = CraftInventory.objects.get_or_create(player=player)
        inventory.materials = alliances.adjust_counts(inventory.materials, {material_id: count})
        inventory.save(update_fields=['materials'])
        advance_personal_projects(player)
        return _overview(player)

    return alliances.mutation(player, request_id, payload, perform)


@transaction.atomic
def start_project(player, recipe_id, request_id=None, alliance_id=None):
    alliances.lock_domain()
    player = alliances.lock_players(player)[player.pk]
    payload = dict(operation='craft', recipe_id=recipe_id, alliance_id=str(alliance_id) if alliance_id else None)

    def perform():
        recipe = recipes().get(recipe_id) if isinstance(recipe_id, str) else None
        scope = 'alliance' if alliance_id else 'personal'
        if not recipe or recipe['scope'] != scope:
            raise services.GameError('Choose a recipe for this workshop.')
        now = timezone.now()
        campaign.require_crest(player, catalog.edition_id(recipe['output_definition_id']))
        alliance = None
        if alliance_id:
            alliance = alliances.advance_alliance(alliances.require_member(player, alliance_id), now)
            alliances.require_outgoing(alliance)
            if alliance.state != 'ready':
                raise services.GameError('Become ready for war before starting a special forge project.', 409)
            if alliance.bank_coins < recipe['required_balance']:
                raise services.GameError('The alliance bank has not unlocked this recipe.', 409)
            if alliance.projects.filter(status='active').count() >= forge_slots(alliance):
                raise services.GameError('Every unlocked forge slot already has a project.', 409)
            alliance.materials = alliances.adjust_counts(alliance.materials, recipe['ingredients'], -1)
            alliance.save(update_fields=['materials'])
        else:
            advance_personal_projects(player, now)
            if player.craft_projects.filter(status='active').exists():
                raise services.GameError('Finish your current personal project first.', 409)
            inventory, _ = CraftInventory.objects.get_or_create(player=player)
            inventory.materials = alliances.adjust_counts(inventory.materials, recipe['ingredients'], -1)
            inventory.save(update_fields=['materials'])
        project = CraftProject.objects.create(
            player=None if alliance else player,
            alliance=alliance,
            created_by=player,
            recipe_id=recipe_id,
            output_definition_id=recipe['output_definition_id'],
            ingredients=recipe['ingredients'],
            required_balance=recipe['required_balance'],
            duration_seconds=recipe['duration_seconds'],
            created_at=now,
            updated_at=now,
        )
        if alliance:
            alliances.event(
                alliance,
                player,
                'craft_started',
                f'{player.user.username} started crafting {recipe["name"]}.',
                {'project_id': str(project.id)},
            )
            return {
                'project': project_json(project, alliance),
                'alliance': alliances.alliance_json(alliance, player, True),
            }
        return {**_overview(player), 'project': project_json(project)}

    return alliances.mutation(player, request_id, payload, perform)


@transaction.atomic
def tick_alliances(now=None):
    """Worker entry point; requests also settle progress when the worker is delayed."""
    alliances.lock_domain()
    now = now or timezone.now()
    for alliance in Alliance.objects.filter(
        Q(projects__status='active') | Q(state='ready', peace_at__isnull=False)
    ).distinct():
        alliances.advance_alliance(alliance, now)
    player_ids = CraftProject.objects.filter(player__isnull=False, status='active').values_list('player_id', flat=True)
    players = Player.objects.select_for_update().filter(pk__in=player_ids).order_by('pk')
    for player in players:
        advance_personal_projects(player, now)

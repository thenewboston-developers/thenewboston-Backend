"""Human-controlled alliance wars using each player's current shared deck.

Individual battle snapshots never pass through normal match persistence: personal cards, XP,
wallet rewards and public rankings remain outside this mode.
"""

from copy import deepcopy
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import catalog, engine, replays, services
from .alliance_models import Alliance, AllianceMembership, AllianceWar, CraftProject, WarBattle, WarParticipant


def _swap_sides(value):
    """Normalize a defender's entire state, including nested events and plans."""
    swaps = {'player': 'opponent', 'opponent': 'player'}
    if isinstance(value, dict):
        return {swaps.get(key, key): _swap_sides(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_swap_sides(child) for child in value]
    if isinstance(value, str):
        if value == 'Player wins.':
            return 'Opponent wins.'
        if value == 'Opponent wins.':
            return 'Player wins.'
        return swaps.get(value, value)
    return value


def _cards(state):
    for board in state['sides'].values():
        for zone in ('hand', 'deck', 'lanes', 'bench', 'fallen', 'spent'):
            yield from (card for card in board[zone] if card is not None)


def _remove_personal_progression(previous, resolved):
    """The shared engine reports XP; wars award none, even inside their replay."""
    if resolved['status'] != 'finished':
        return
    originals = {card['id']: card for card in _cards(previous)}
    for card in _cards(resolved):
        original = originals[card['id']]
        if card['type'] != 'character':
            continue
        health_gain = card['max_health'] - original['max_health']
        card['health'] = max(0, card['health'] - health_gain)
        for field in ('xp', 'level', 'attack', 'max_health', 'battles', 'wins'):
            card[field] = original[field]
    resolved['xp_awards'] = {side: [] for side in engine.SIDES}


def _domain():
    # The alliance service calls our forfeiture hook; keep that dependency lazy.
    from . import alliances

    return alliances


def _hard_deadline(war):
    return war.created_at + timedelta(seconds=getattr(settings, 'BATTLE_ALLIANCE_WAR_MAX_SECONDS', 259_200))


def _idle_duration():
    return timedelta(seconds=getattr(settings, 'BATTLE_ALLIANCE_WAR_IDLE_SECONDS', 86_400))


def _get_war(war_id):
    war = AllianceWar.objects.select_related('attacker', 'defender').filter(pk=services.object_id(war_id)).first()
    if war is None:
        raise services.GameError('Alliance war not found.', 404)
    return war


def _player_id(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise services.GameError('Choose a player in the opposing alliance.')
    try:
        value = int(value)
    except (ValueError, OverflowError):
        raise services.GameError('Choose a player in the opposing alliance.') from None
    if value <= 0 or value > 9_223_372_036_854_775_807:
        raise services.GameError('Choose a player in the opposing alliance.')
    return value


def _get_battle(player, battle_id=None):
    query = WarBattle.objects.select_related(
        'war', 'attacker__player__user', 'defender__player__user', 'attacker__alliance', 'defender__alliance'
    ).filter(Q(attacker__player=player) | Q(defender__player=player))
    if battle_id is None:
        return query.filter(status='active').first()
    battle = query.filter(pk=services.object_id(battle_id)).first()
    if battle is None:
        # Do not reveal another member's private battle, even to their alliance.
        raise services.GameError('War battle not found.', 404)
    return battle


def _side(battle, player):
    if battle.attacker.player_id == player.pk:
        return 'player'
    if battle.defender.player_id == player.pk:
        return 'opponent'
    raise services.GameError('Only the two participants can view this battle.', 403)


def battle_json(battle, player):
    from .profiles import image_urls

    side = _side(battle, player)
    state = battle.state if side == 'player' else _swap_sides(battle.state)
    result = engine.public_state(state, include_remaining_deck=battle.status == 'active')
    own = battle.attacker if side == 'player' else battle.defender
    opponent = battle.defender if side == 'player' else battle.attacker
    seconds = services.rules()['plan_seconds']
    result.update(
        id=str(battle.id),
        mode='war',
        war_id=str(battle.war_id),
        deadline=battle.deadline.isoformat(),
        created_at=battle.created_at.isoformat(),
        finished_at=battle.finished_at.isoformat() if battle.finished_at else None,
        plan_seconds=seconds,
        siege_start_round=catalog.FATIGUE_ROUND,
        planning_starts_at=battle.state.get(
            '_planning_starts_at', (battle.deadline - timedelta(seconds=seconds)).isoformat()
        ),
        fort_name=own.player.fort_name,
        fort_image_url=image_urls(own.player)['fort_image_url'],
        opponent_name=opponent.player.user.username,
        opponent_fort_name=opponent.player.fort_name,
        opponent_fort_image_url=image_urls(opponent.player)['fort_image_url'],
        submitted=side in battle.plans,
        opponent_submitted=engine._other(side) in battle.plans,
        coin_reward=None,
        supply_rewards=[],
        crest_earned=None,
        stage_cleared=None,
        chapter_id=None,
        stage_number=None,
    )
    replay = battle.state.get('_war_replays', {}).get(side)
    if replay:
        result['replay'] = deepcopy(replay)
    if battle.status == 'active':
        result['draft_plan'] = deepcopy(battle.plans.get(side, battle.drafts.get(side, {})))
    return result


def war_json(war, player=None, now=None):
    from .profiles import avatar_urls

    now = now or timezone.now()
    participants = list(war.participants.select_related('player__user', 'alliance').order_by('player_id'))
    avatars = avatar_urls([member.player_id for member in participants])
    own = next((member for member in participants if player and member.player_id == player.pk), None)
    can_attack = bool(
        own and war.status == 'active' and now < war.deadline and not own.eliminated_at and not own.active_battle_id
    )
    teams = []
    for alliance in (war.attacker, war.defender):
        teams.append(
            {
                'alliance_id': str(alliance.pk),
                'name': alliance.name,
                'bank_coins': alliance.bank_coins,
                'members': [
                    {
                        'player_id': member.player_id,
                        'username': member.player.user.username,
                        'avatar_url': avatars.get(member.player_id),
                        'eliminated': member.eliminated_at is not None,
                        'eliminated_at': member.eliminated_at.isoformat() if member.eliminated_at else None,
                        'elimination_reason': member.elimination_reason,
                        'battle_id': str(member.active_battle_id) if member.active_battle_id else None,
                        'can_attack': bool(
                            can_attack
                            and member.alliance_id != own.alliance_id
                            and not member.eliminated_at
                            and not member.active_battle_id
                        ),
                    }
                    for member in participants
                    if member.alliance_id == alliance.pk
                ],
            }
        )
    history = []
    for battle in war.battles.select_related('attacker', 'defender').order_by('-created_at', '-id'):
        winner = battle.state.get('winner')
        winner_id = (
            battle.attacker.player_id
            if winner == 'player'
            else battle.defender.player_id
            if winner == 'opponent'
            else None
        )
        history.append(
            {
                'id': str(battle.pk),
                'attacker_player_id': battle.attacker.player_id,
                'defender_player_id': battle.defender.player_id,
                'status': battle.status,
                'winner_player_id': winner_id,
                'round': battle.state['round'],
                'created_at': battle.created_at.isoformat(),
                'finished_at': battle.finished_at.isoformat() if battle.finished_at else None,
            }
        )
    return {
        'id': str(war.pk),
        'status': war.status,
        'attacker': {'id': str(war.attacker_id), 'name': war.attacker.name},
        'defender': {'id': str(war.defender_id), 'name': war.defender.name},
        'winner_alliance_id': str(war.winner_id) if war.winner_id else None,
        'finish_reason': war.finish_reason,
        'created_at': war.created_at.isoformat(),
        'deadline': war.deadline.isoformat(),
        'hard_deadline': _hard_deadline(war).isoformat(),
        'finished_at': war.finished_at.isoformat() if war.finished_at else None,
        'teams': teams,
        'battles': history,
        'current_battle_id': str(own.active_battle_id) if own and own.active_battle_id else None,
        'can_attack': can_attack,
        'loot': deepcopy(war.loot),
    }


def _merge_inventory(first, second):
    merged = dict(first)
    for key, quantity in second.items():
        merged[key] = merged.get(key, 0) + quantity
    return merged


def _finish_war(war, winner, reason, now):
    if war.status != 'active':
        return
    domain = _domain()
    alliances = list(Alliance.objects.filter(pk__in=[war.attacker_id, war.defender_id]).order_by('id'))
    for alliance in alliances:
        domain.advance_alliance(alliance, now)
    if winner:
        winning = next(alliance for alliance in alliances if alliance.pk == winner)
        losing = next(alliance for alliance in alliances if alliance.pk != winner)
        projects = list(CraftProject.objects.filter(alliance=losing, status='active').order_by('id'))
        war.loot = {
            'coins': losing.bank_coins,
            'materials': deepcopy(losing.materials),
            'items': deepcopy(losing.items),
            'projects': [str(project.pk) for project in projects],
            'from_alliance_id': str(losing.pk),
            'to_alliance_id': str(winning.pk),
        }
        winning.bank_coins += losing.bank_coins
        winning.materials = _merge_inventory(winning.materials, losing.materials)
        winning.items = _merge_inventory(winning.items, losing.items)
        losing.bank_coins, losing.materials, losing.items = 0, {}, {}
        CraftProject.objects.filter(pk__in=[project.pk for project in projects]).update(
            alliance=winning, updated_at=now
        )
    war.status, war.winner_id, war.finish_reason, war.finished_at = 'finished', winner, reason, now
    war.save(update_fields=['status', 'winner', 'finish_reason', 'finished_at', 'loot'])
    cooldown = now + timedelta(seconds=getattr(settings, 'BATTLE_ALLIANCE_COOLDOWN_SECONDS', 86_400))
    for alliance in alliances:
        alliance.state, alliance.active_war_id = 'peaceful', None
        alliance.cooldown_until = cooldown
        alliance.peace_requested_at, alliance.peace_at = None, None
        alliance.save(
            update_fields=[
                'bank_coins',
                'materials',
                'items',
                'state',
                'active_war',
                'cooldown_until',
                'peace_requested_at',
                'peace_at',
            ]
        )
        domain.event(
            alliance,
            None,
            'war_finished',
            'The alliance war has ended.',
            {
                'war_id': str(war.pk),
                'winner_alliance_id': str(winner) if winner else None,
                'reason': reason,
                'loot': war.loot,
            },
        )
    # Original participants retain the lock even after leaving or changing alliances.
    war.participants.update(active_battle=None, cooldown_until=cooldown)


def _settle_war(war, now):
    if war.status != 'active':
        return
    survivors = set(war.participants.filter(eliminated_at__isnull=True).values_list('alliance_id', flat=True))
    if not survivors:
        _finish_war(war, None, 'both_eliminated', now)
    elif len(survivors) == 1:
        _finish_war(war, next(iter(survivors)), 'all_opponents_eliminated', now)
    elif now >= war.deadline and not war.battles.filter(status='active').exists():
        _finish_war(war, None, 'deadline', now)


def _eliminate(war, participants, reason, now):
    if war.status != 'active':
        return
    changed = WarParticipant.objects.filter(
        pk__in=[participant.pk for participant in participants], eliminated_at__isnull=True
    ).update(eliminated_at=now, elimination_reason=reason)
    if not changed:
        return
    war.last_elimination_at = now
    # Once the challenge window closes, existing battles finish without reopening it.
    if now < war.deadline:
        war.deadline = min(now + _idle_duration(), _hard_deadline(war))
    war.save(update_fields=['last_elimination_at', 'deadline'])


def _finish_battle(battle, now, reason='battle_lost'):
    if battle.status != 'active' or battle.state['status'] != 'finished':
        return
    battle.status, battle.finished_at = 'finished', now
    battle.plans, battle.drafts = {}, {}
    battle.save(update_fields=['status', 'finished_at', 'plans', 'drafts'])
    WarParticipant.objects.filter(active_battle=battle).update(active_battle=None)
    winner = battle.state['winner']
    losers = (
        [battle.attacker, battle.defender]
        if winner == 'draw'
        else [battle.defender]
        if winner == 'player'
        else [battle.attacker]
    )
    war = _get_war(battle.war_id)
    _eliminate(war, losers, 'battle_draw' if winner == 'draw' else reason, now)
    _settle_war(war, now)


def _resolve_battle(battle, now):
    previous = battle.state
    plans = {side: battle.plans.get(side, battle.drafts.get(side, {})) for side in engine.SIDES}
    resolved = engine.resolve_round(previous, plans['player'], plans['opponent'])
    _remove_personal_progression(previous, resolved)
    # Build each replay independently: swapping a player-filtered replay would leak
    # the attacker's hand and omit the defender's own cards.
    resolved['_war_replays'] = {
        'player': replays.build(previous, resolved),
        'opponent': replays.build(_swap_sides(previous), _swap_sides(resolved)),
    }
    duration = resolved['_war_replays']['player']['duration_ms']
    planning_starts_at = now + timedelta(milliseconds=duration)
    resolved['_planning_starts_at'] = planning_starts_at.isoformat()
    battle.state = resolved
    battle.deadline = planning_starts_at + timedelta(seconds=services.rules()['plan_seconds'])
    battle.plans, battle.drafts = {}, {}
    battle.save(update_fields=['state', 'deadline', 'plans', 'drafts'])
    _finish_battle(battle, now)


def _expire_battle(battle, now):
    if battle.status == 'active' and battle.deadline <= now:
        _resolve_battle(battle, now)


def _advance_war(war, now):
    for battle in war.battles.filter(status='active', deadline__lte=now).select_related('attacker', 'defender'):
        _expire_battle(battle, now)
    war.refresh_from_db()
    _settle_war(war, now)


@transaction.atomic
def advance_wars(now=None):
    """Worker/read-path maintenance, serialized with bank and membership changes."""
    now = now or timezone.now()
    _domain().lock_domain()
    wars = list(AllianceWar.objects.filter(status='active').order_by('created_at'))
    for war in wars:
        _advance_war(war, now)
    return len(wars)


tick_wars = advance_wars


@transaction.atomic
def declare_war(player, defender_id):
    now = timezone.now()
    domain = _domain()
    domain.lock_domain()
    advance_wars(now)
    membership = AllianceMembership.objects.select_related('alliance').filter(player=player).first()
    if membership is None:
        raise services.GameError('Join an alliance before declaring war.', 403)
    attacker = membership.alliance
    defender = Alliance.objects.filter(pk=services.object_id(defender_id)).first()
    if defender is None:
        raise services.GameError('The opposing alliance does not exist.', 404)
    if attacker.pk == defender.pk:
        raise services.GameError('Choose a different alliance.')
    for alliance in (attacker, defender):
        domain.advance_alliance(alliance, now)
        if alliance.state != 'ready' or alliance.active_war_id:
            raise services.GameError('Both alliances must be ready and free of another war.', 409)
        if alliance.cooldown_until and alliance.cooldown_until > now:
            raise services.GameError('Both alliances must finish their war cooldown first.', 409)
        minimum = getattr(settings, 'BATTLE_ALLIANCE_MINIMUM_BANK', 200)
        if alliance.bank_coins < minimum:
            raise services.GameError(f'Each alliance needs at least {minimum} coins in its bank.', 409)
    if attacker.bank_coins + defender.bank_coins > services.MAX_COINS:
        raise services.GameError('The combined war banks exceed the coin balance limit.', 409)
    memberships = list(
        AllianceMembership.objects.filter(alliance__in=[attacker, defender])
        .select_related('player__user')
        .order_by('player_id')
    )
    player_ids = [member.player_id for member in memberships]
    if (
        WarParticipant.objects.filter(player_id__in=player_ids)
        .filter(Q(war__status='active') | Q(cooldown_until__gt=now))
        .exists()
    ):
        raise services.GameError('A member is still committed to a war or its cooldown.', 409)
    players = domain.lock_players(*player_ids)
    snapshots = {}
    for member in memberships:
        snapshots[member.player_id] = domain.snapshot_deck(players[member.player_id])
    war = AllianceWar.objects.create(
        attacker=attacker,
        defender=defender,
        declared_by=player,
        created_at=now,
        last_elimination_at=now,
        deadline=min(
            now + _idle_duration(),
            now + timedelta(seconds=getattr(settings, 'BATTLE_ALLIANCE_WAR_MAX_SECONDS', 259_200)),
        ),
    )
    # Older web processes may still start a battle from this field during the
    # deployment. Keep a valid compatibility copy; this version never reads it.
    for player_id, cards in snapshots.items():
        for card in cards:
            card['id'] = f'war-{war.pk}-{player_id}-{card["id"]}'
    WarParticipant.objects.bulk_create(
        [
            WarParticipant(
                war=war, alliance_id=member.alliance_id, player_id=member.player_id, deck=snapshots[member.player_id]
            )
            for member in memberships
        ]
    )
    for alliance in (attacker, defender):
        alliance.state, alliance.active_war = 'war', war
        alliance.peace_at, alliance.peace_requested_at = None, None
        alliance.save(update_fields=['state', 'active_war', 'peace_at', 'peace_requested_at'])
        domain.event(
            alliance,
            player,
            'war_started',
            'An alliance war has begun. All shared assets are at stake.',
            {
                'war_id': str(war.pk),
                'attacker_id': str(attacker.pk),
                'defender_id': str(defender.pk),
            },
        )
    # An abandoned ready alliance is still attackable during its peace countdown.
    _settle_war(war, now)
    return war_json(_get_war(war.pk), player, now)


@transaction.atomic
def get_war(player, war_id):
    now = timezone.now()
    _domain().lock_domain()
    war = _get_war(war_id)
    _advance_war(war, now)
    return war_json(_get_war(war_id), player, now)


@transaction.atomic
def start_battle(player, war_id, target_player_id):
    now = timezone.now()
    _domain().lock_domain()
    war = _get_war(war_id)
    _advance_war(war, now)
    if war.status != 'active' or now >= war.deadline:
        raise services.GameError('This war is no longer accepting new battles.', 409)
    attacker = war.participants.select_related('player__user').filter(player=player).first()
    defender = war.participants.select_related('player__user').filter(player_id=_player_id(target_player_id)).first()
    if attacker is None or attacker.eliminated_at:
        raise services.GameError('Only surviving participants can start a war battle.', 403)
    if defender is None or defender.alliance_id == attacker.alliance_id or defender.eliminated_at:
        raise services.GameError('Choose a surviving player from the opposing alliance.', 409)
    if attacker.active_battle_id or defender.active_battle_id:
        raise services.GameError('Both players must be free of another war battle.', 409)
    # Domain -> sorted Player locks matches alliance economy operations. Normal
    # matches use only the Player lock, so campaign play cannot grant immunity or
    # race a deck edit/item consumption while these two battle copies are made.
    players = _domain().lock_players(attacker.player_id, defender.player_id)
    decks = []
    for participant in (attacker, defender):
        deck = _domain().snapshot_deck(players[participant.player_id])
        for card in deck:
            card['id'] = f'war-{war.pk}-{participant.player_id}-{card["id"]}'
        decks.append(deck)
    state = engine.new_match(*decks)
    state['_planning_starts_at'] = now.isoformat()
    battle = WarBattle.objects.create(
        war=war,
        attacker=attacker,
        defender=defender,
        state=state,
        created_at=now,
        deadline=now + timedelta(seconds=services.rules()['plan_seconds']),
    )
    WarParticipant.objects.filter(pk__in=[attacker.pk, defender.pk]).update(active_battle=battle)
    return battle_json(battle, player)


@transaction.atomic
def get_battle(player, battle_id=None):
    now = timezone.now()
    _domain().lock_domain()
    battle = _get_battle(player, battle_id)
    if battle is None:
        return None
    _expire_battle(battle, now)
    return battle_json(battle, player)


@transaction.atomic
def submit_plan(player, battle_id, plan, draft=False):
    now = timezone.now()
    _domain().lock_domain()
    battle = _get_battle(player, battle_id)
    side = _side(battle, player)
    if battle.status != 'active':
        raise services.GameError('This war battle has already finished.', 409)
    if battle.deadline <= now:
        _expire_battle(battle, now)
        result = battle_json(battle, player)
        result['notice'] = 'The planning deadline passed. Saved plans were resolved.'
        return result
    if not isinstance(plan, dict) or type(plan.get('round')) is not int or plan['round'] != battle.state['round']:
        raise services.GameError('The round has changed. Refresh the battle before submitting a plan.', 409)
    if side in battle.plans:
        raise services.GameError('Your plan is locked until the round resolves.', 409)
    try:
        validated = engine.validate_plan(
            battle.state, side, {key: value for key, value in plan.items() if key != 'round'}
        )
    except (ValueError, TypeError, KeyError) as exc:
        raise services.GameError(str(exc)) from exc
    if draft:
        battle.drafts[side] = validated
        battle.save(update_fields=['drafts'])
    else:
        battle.plans[side] = validated
        battle.save(update_fields=['plans'])
        if all(current in battle.plans for current in engine.SIDES):
            _resolve_battle(battle, now)
    return battle_json(battle, player)


def _concede_battle(battle, side, now, reason='conceded'):
    previous = battle.state
    battle.state = engine.concede(previous, side)
    _remove_personal_progression(previous, battle.state)
    # A concession is immediate; never replay a previous round over its result.
    battle.state.pop('_war_replays', None)
    battle.save(update_fields=['state'])
    _finish_battle(battle, now, reason)


@transaction.atomic
def concede_battle(player, battle_id):
    now = timezone.now()
    _domain().lock_domain()
    battle = _get_battle(player, battle_id)
    _expire_battle(battle, now)
    if battle.status == 'active':
        _concede_battle(battle, _side(battle, player), now)
    return battle_json(battle, player)


@transaction.atomic
def forfeit_member(player, alliance, now=None):
    """Membership deletion must call this first, while holding the domain lock."""
    now = now or timezone.now()
    _domain().lock_domain()
    participants = list(
        WarParticipant.objects.filter(
            player=player, alliance=alliance, war__status='active', eliminated_at__isnull=True
        ).select_related('war')
    )
    for participant in participants:
        if participant.active_battle_id:
            battle = _get_battle(player, participant.active_battle_id)
            _expire_battle(battle, now)
            if battle.status == 'active':
                _concede_battle(battle, _side(battle, player), now, 'left_alliance')
        participant.refresh_from_db()
        if participant.eliminated_at is None:
            war = _get_war(participant.war_id)
            if war.status != 'active':
                continue
            _eliminate(war, [participant], 'left_alliance', now)
            _settle_war(war, now)


leave_war = forfeit_member

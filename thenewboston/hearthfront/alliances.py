"""Shared alliance membership and bank transactions, serialized before player locks."""

import json
from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.db.models import Count, F, OuterRef, Subquery, Window
from django.db.models.functions import RowNumber
from django.http import HttpResponse, HttpResponseNotModified
from django.utils import timezone

from thenewboston.hearthfront.models import Account

from . import campaign, catalog, services
from .alliance_models import (
    Alliance,
    AllianceEmblem,
    AllianceEvent,
    AllianceJoinRequest,
    AllianceLock,
    AllianceMembership,
    AllianceMutation,
    CraftInventory,
)
from .models import Card, Match, Player, PlayerImage, WalletEvent

GameError = services.GameError
MAX_COINS = services.MAX_COINS


def rules():
    return {
        'minimum_bank': int(getattr(settings, 'BATTLE_ALLIANCE_MINIMUM_BANK', 200)),
        'forge_tiers': list(getattr(settings, 'BATTLE_ALLIANCE_FORGE_TIERS', [200, 1000, 3000])),
        'ready_exit_seconds': int(getattr(settings, 'BATTLE_ALLIANCE_READY_EXIT_SECONDS', 3600)),
    }


def lock_domain():
    """Call inside atomic(), before any Player or Account lock."""
    return AllianceLock.objects.select_for_update().get_or_create(pk=1)[0]


lock_alliances = lock_domain


def lock_players(*players):
    ids = [p.pk if isinstance(p, Player) else p for p in players]
    return {p.pk: p for p in Player.objects.select_for_update().filter(pk__in=ids).order_by('pk')}


def event(alliance, actor, kind, message, data=None):
    return AllianceEvent.objects.create(alliance=alliance, actor=actor, kind=kind, message=message, data=data or {})


def get_alliance(alliance_id):
    alliance = (
        Alliance.objects.annotate(
            emblem_version=Subquery(AllianceEmblem.objects.filter(alliance_id=OuterRef('pk')).values('version')[:1])
        )
        .filter(pk=services.object_id(alliance_id))
        .first()
    )
    if alliance is None:
        raise GameError('Alliance not found.', 404)
    return alliance


def require_member(player, alliance_id=None):
    query = AllianceMembership.objects.select_related('alliance').filter(player=player)
    if alliance_id is not None:
        query = query.filter(alliance_id=services.object_id(alliance_id))
    membership = query.first()
    if not membership:
        raise GameError('You must belong to this alliance.', 403)
    return membership.alliance


def advance_alliance(alliance, now=None):
    """Settle old eligibility, including the precise end of an exit countdown."""
    from . import crafting

    now = now or timezone.now()
    boundary = min(now, alliance.peace_at) if alliance.state == 'ready' and alliance.peace_at else now
    crafting.advance_alliance_projects(alliance, boundary)
    if alliance.state == 'ready' and alliance.peace_at and now >= alliance.peace_at:
        alliance.state = 'peaceful'
        alliance.peace_at = alliance.peace_requested_at = None
        alliance.save(update_fields=['state', 'peace_at', 'peace_requested_at'])
        event(alliance, None, 'peaceful', 'The alliance returned to peace.')
        crafting.advance_alliance_projects(alliance, now)
    return alliance


def mutation(player, request_id, payload, operation):
    if not request_id:
        raise GameError('A request_id is required for this transaction.')
    request_id = services.object_id(request_id)
    fingerprint = json.dumps(payload, sort_keys=True, separators=(',', ':'))
    previous = AllianceMutation.objects.filter(player=player, request_id=request_id).first()
    if previous:
        if previous.fingerprint != fingerprint:
            raise GameError('This request_id was already used for a different transaction.', 409)
        return {**previous.result, 'replayed': True}
    result = operation()
    AllianceMutation.objects.create(player=player, request_id=request_id, fingerprint=fingerprint, result=result)
    return result


def _text(value, label, limit, optional=False):
    if not isinstance(value, str) or any(ord(c) < 32 for c in value):
        raise GameError(f'Enter a valid {label}.')
    value = value.strip()
    if len(value) > limit or (not optional and not value):
        raise GameError(f'{label.capitalize()} must be {"0" if optional else "1"}–{limit} characters.')
    return value


def quantity(value):
    value = services.positive_int(value, 'Quantity')
    if value > 100:
        raise GameError('Move at most 100 items or supplies at a time.')
    return value


def adjust_counts(current, changes, sign=1):
    result = dict(current)
    for key, amount in changes.items():
        total = result.get(key, 0) + sign * amount
        if total < 0:
            raise GameError('Not enough materials or items.', 409)
        if total > MAX_COINS:
            raise GameError('The inventory cannot hold this amount.', 409)
        if total:
            result[key] = total
        else:
            result.pop(key, None)
    return result


def require_outgoing(alliance, coins=0):
    if alliance.state == 'war':
        raise GameError('The entire bank is locked until the war ends.', 409)
    if alliance.bank_coins < coins:
        raise GameError('Not enough coins in the alliance bank.', 409)
    if alliance.state == 'ready' and alliance.bank_coins - coins < rules()['minimum_bank']:
        raise GameError('The ready-for-war coin reserve must stay in the bank.', 409)


def can_rejoin(alliance, player, *, has_members=None, has_alliance=None):
    """Only the last departing member may reopen an otherwise unstaffed bank."""
    if not player or alliance.state == 'war' or alliance.active_war_id:
        return False
    if has_members is None:
        count = getattr(alliance, 'directory_member_count', None)
        has_members = count > 0 if count is not None else alliance.memberships.exists()
    if has_members:
        return False
    if has_alliance is None:
        has_alliance = getattr(alliance, 'viewer_has_alliance', None)
    if has_alliance is None:
        has_alliance = AllianceMembership.objects.filter(player=player).exists()
    if has_alliance:
        return False
    if hasattr(alliance, 'directory_last_departing_id'):
        return alliance.directory_last_departing_id == player.pk
    return alliance.events.filter(kind='left').values_list('actor_id', flat=True).first() == player.pk


def admit_member(alliance, player):
    """Use the same roster and war eligibility rules for approval and recovery."""
    player = services.lock_player(player)
    if alliance.state == 'war' or alliance.active_war_id:
        raise GameError('New members must wait until the war ends.', 409)
    if AllianceMembership.objects.filter(player=player).exists():
        raise GameError('This player already belongs to an alliance.', 409)
    if alliance.state == 'ready':
        require_war_eligible([player.pk])
    cards = services.repair_deck(player)
    AllianceMembership.objects.create(
        player=player, alliance=alliance, war_deck=[services.card_json(card) for card in cards]
    )
    # Membership is exclusive. Clear applications and invitations atomically so
    # leaving later cannot revive old offers, regardless of the admission path.
    AllianceJoinRequest.objects.filter(player=player, status='pending').update(status='cancelled')


def emblem_url(alliance):
    version = getattr(alliance, 'emblem_version', None)
    if not hasattr(alliance, 'emblem_version'):
        version = AllianceEmblem.objects.filter(alliance=alliance).values_list('version', flat=True).first()
    return f'/api/hearthfront/alliances/{alliance.pk}/emblem/{version}' if version else None


def request_json(request, *, has_members=None):
    if has_members is None:
        has_members = request.alliance.memberships.exists()
    return {
        'id': str(request.id),
        'alliance_id': str(request.alliance_id),
        'alliance_name': request.alliance.name,
        'username': request.player.user.username,
        'kind': request.kind,
        'status': request.status,
        'created_at': request.created_at.isoformat(),
        'alliance_empty': not has_members,
        'can_rejoin': can_rejoin(request.alliance, request.player, has_members=has_members),
    }


def alliance_json(alliance, player=None, detail=False):
    from . import crafting, profiles

    memberships = list(alliance.memberships.select_related('player__user').order_by('joined_at')) if detail else None
    member_count = len(memberships) if memberships is not None else getattr(alliance, 'directory_member_count', None)
    if member_count is None:
        member_count = alliance.memberships.count()
    if memberships is not None:
        mine = bool(player and any(member.player_id == player.pk for member in memberships))
    elif hasattr(alliance, 'viewer_alliance_id'):
        mine = alliance.pk == alliance.viewer_alliance_id
    else:
        mine = bool(player and alliance.memberships.filter(player=player).exists())
    result = {
        'id': str(alliance.id),
        'name': alliance.name,
        'description': alliance.description,
        'emblem_url': emblem_url(alliance),
        'state': alliance.state,
        'bank_coins': alliance.bank_coins,
        'materials': alliance.materials,
        'items': alliance.items,
        'member_count': member_count,
        'peace_at': alliance.peace_at.isoformat() if alliance.peace_at else None,
        'cooldown_until': alliance.cooldown_until.isoformat() if alliance.cooldown_until else None,
        'active_war_id': str(alliance.active_war_id) if alliance.active_war_id else None,
        'forge_slots': crafting.forge_slots(alliance),
        'minimum_bank': rules()['minimum_bank'],
        'mine': mine,
        'can_rejoin': can_rejoin(alliance, player, has_members=member_count > 0),
        'member_preview': getattr(alliance, 'directory_member_preview', []),
    }
    if detail:
        from django.db.models import Q

        from .alliance_models import AllianceWar

        result['recent_wars'] = [
            {
                'id': str(w.id),
                'status': w.status,
                'winner_alliance_id': str(w.winner_id) if w.winner_id else None,
                'finished_at': w.finished_at.isoformat() if w.finished_at else None,
            }
            for w in AllianceWar.objects.filter(Q(attacker=alliance) | Q(defender=alliance)).order_by('-created_at')[
                :20
            ]
        ]
        events = list(alliance.events.select_related('actor__user')[:100])
        avatars = profiles.avatar_urls({m.player_id for m in memberships} | {e.actor_id for e in events if e.actor_id})
        result['member_preview'] = [
            {'player_id': m.player_id, 'username': m.player.user.username, 'avatar_url': avatars.get(m.player_id)}
            for m in memberships[:4]
        ]
        result.update(
            members=[
                {
                    'player_id': m.player_id,
                    'username': m.player.user.username,
                    'avatar_url': avatars.get(m.player_id),
                    'joined_at': m.joined_at.isoformat(),
                    'deck_size': len(m.player.deck),
                    'war_deck_size': len(m.player.deck),  # Older clients use this display field.
                }
                for m in memberships
            ],
            projects=crafting.projects_json(alliance),
            recipes=crafting.recipes_json('alliance'),
            events=[
                {
                    'id': e.id,
                    'kind': e.kind,
                    'message': e.message,
                    'data': e.data,
                    'actor': e.actor.user.username if e.actor else None,
                    'actor_id': e.actor_id,
                    'actor_avatar_url': avatars.get(e.actor_id),
                    'created_at': e.created_at.isoformat(),
                }
                for e in events
            ],
        )
        if result['mine']:
            own = next(m for m in memberships if m.player_id == player.pk)
            current_player = services.lock_player(own.player)
            cards = services.repair_deck(current_player)
            result['current_deck_size'] = len(current_player.deck)
            result['deck_refill'] = current_player.deck_refill or None
            # Compatibility for an older browser during a rolling deployment;
            # this is a view of the shared deck, never a separate saved deck.
            result['saved_war_deck'] = [services.card_json(card) for card in cards]
            for member in result['members']:
                if member['player_id'] == current_player.pk:
                    member['deck_size'] = member['war_deck_size'] = len(current_player.deck)
            result['requests'] = [
                request_json(r, has_members=member_count > 0)
                for r in alliance.join_requests.filter(status='pending').select_related('player__user', 'alliance')
            ]
    return result


@transaction.atomic
def overview(player):
    lock_domain()
    now = timezone.now()
    membership = AllianceMembership.objects.filter(player=player).first()
    last_departure = AllianceEvent.objects.filter(alliance_id=OuterRef('pk'), kind='left').order_by(
        '-created_at', '-id'
    )
    alliances = list(
        Alliance.objects.annotate(
            directory_member_count=Count('memberships'),
            directory_last_departing_id=Subquery(last_departure.values('actor_id')[:1]),
            emblem_version=Subquery(AllianceEmblem.objects.filter(alliance_id=OuterRef('pk')).values('version')[:1]),
        ).order_by('name_key')[:200]
    )
    # Bound the preview to four members per alliance; one query includes image
    # versions without loading uploaded binary data or saved war decks.
    preview_members = (
        AllianceMembership.objects.filter(alliance__in=alliances)
        .annotate(
            preview_order=Window(
                expression=RowNumber(), partition_by=[F('alliance_id')], order_by=[F('joined_at').asc(), F('pk').asc()]
            ),
            avatar_version=Subquery(
                PlayerImage.objects.filter(player_id=OuterRef('player_id'), kind='avatar').values('version')[:1]
            ),
        )
        .filter(preview_order__lte=4)
        .order_by('alliance_id', 'joined_at', 'pk')
        .values('alliance_id', 'player_id', 'player__user__username', 'avatar_version')
    )
    previews = {}
    for member in preview_members:
        player_id, version = member['player_id'], member['avatar_version']
        previews.setdefault(member['alliance_id'], []).append(
            {
                'player_id': player_id,
                'username': member['player__user__username'],
                'avatar_url': f'/api/hearthfront/media/{player_id}/avatar/{version}' if version else None,
            }
        )
    for alliance in alliances:
        alliance.directory_member_preview = previews.get(alliance.pk, [])
        alliance.viewer_alliance_id = membership.alliance_id if membership else None
        alliance.viewer_has_alliance = membership is not None
        # The worker advances other forges. Directory polling only settles the
        # viewer's forge and due peace transitions, keeping this lock bounded.
        if (membership and alliance.pk == membership.alliance_id) or (
            alliance.state == 'ready' and alliance.peace_at and alliance.peace_at <= now
        ):
            advance_alliance(alliance, now)
    mine = next((a for a in alliances if membership and a.pk == membership.alliance_id), None)
    if membership and mine is None:
        mine = advance_alliance(get_alliance(membership.alliance_id), now)
    return {
        'alliances': [alliance_json(a, player) for a in alliances],
        'mine': alliance_json(mine, player, True) if mine else None,
        'invitations': [
            request_json(r)
            for r in AllianceJoinRequest.objects.filter(player=player, status='pending').select_related(
                'player__user', 'alliance'
            )
        ],
        'settings': rules(),
        'player_id': player.pk,
    }


@transaction.atomic
def detail(player, alliance_id):
    lock_domain()
    alliance = advance_alliance(get_alliance(alliance_id))
    return {'alliance': alliance_json(alliance, player, True)}


@transaction.atomic
def create(player, name, description=''):
    lock_domain()
    player = lock_players(player)[player.pk]
    if AllianceMembership.objects.filter(player=player).exists():
        raise GameError('Leave your current alliance first.', 409)
    name, description = _text(name, 'alliance name', 40), _text(description, 'description', 300, True)
    if Alliance.objects.filter(name_key=name.casefold()).exists():
        raise GameError('An alliance already has that name.', 409)
    alliance = Alliance.objects.create(name=name, name_key=name.casefold(), description=description)
    admit_member(alliance, player)
    event(alliance, player, 'created', f'{player.user.username} founded the alliance.')
    return {'alliance': alliance_json(alliance, player, True)}


@transaction.atomic
def request_join(player, alliance_id):
    lock_domain()
    player = lock_players(player)[player.pk]
    alliance = advance_alliance(get_alliance(alliance_id))
    if AllianceMembership.objects.filter(player=player).exists():
        raise GameError('Leave your current alliance before requesting membership.', 409)
    existing = AllianceJoinRequest.objects.filter(player=player, alliance=alliance, status='pending').first()
    if can_rejoin(alliance, player):
        admit_member(alliance, player)
        if existing:
            existing.status = 'accepted'
            existing.save(update_fields=['status'])
        event(alliance, player, 'rejoined', f'{player.user.username} rejoined the empty alliance.')
        return {'alliance': alliance_json(alliance, player, True), 'rejoined': True}
    if not alliance.memberships.exists():
        raise GameError(
            'This alliance has no members to approve requests. Its last member must rejoin to reopen it.', 409
        )
    request = existing or AllianceJoinRequest.objects.create(player=player, alliance=alliance)
    event(alliance, player, 'join_requested', f'{player.user.username} requested membership.')
    return {'request': request_json(request)}


@transaction.atomic
def invite(player, alliance_id, username):
    lock_domain()
    alliance = advance_alliance(require_member(player, alliance_id))
    username = _text(username, 'username', 150)
    target = Player.objects.select_related('user').filter(user__username=username).first()
    if not target:
        raise GameError('Player not found.', 404)
    lock_players(player, target)
    if AllianceMembership.objects.filter(player=target).exists():
        raise GameError('This player already belongs to an alliance.', 409)
    if AllianceJoinRequest.objects.filter(player=target, alliance=alliance, status='pending').exists():
        raise GameError('A request or invitation is already pending.', 409)
    request = AllianceJoinRequest.objects.create(player=target, alliance=alliance, kind='invitation', invited_by=player)
    event(alliance, player, 'invited', f'{player.user.username} invited {username}.')
    return {'request': request_json(request)}


@transaction.atomic
def resolve_request(player, alliance_id, request_id, action):
    lock_domain()
    alliance = advance_alliance(get_alliance(alliance_id))
    request = (
        AllianceJoinRequest.objects.select_related('player__user', 'alliance')
        .filter(pk=services.object_id(request_id), alliance=alliance)
        .first()
    )
    if not request or request.status != 'pending':
        raise GameError('Pending membership request not found.', 404)
    lock_players(player, request.player)
    if action not in ('accept', 'deny', 'withdraw'):
        raise GameError('Choose accept, deny, or withdraw.')
    if action == 'withdraw':
        if request.kind != 'request' or request.player_id != player.pk:
            raise GameError('Only the applicant can withdraw their application.', 403)
        request.status = 'withdrawn'
        request.save(update_fields=['status'])
        event(alliance, player, 'application_withdrawn', f'{player.user.username} withdrew their application.')
        return {'request': request_json(request)}
    if request.kind == 'invitation':
        if request.player_id != player.pk:
            raise GameError('Only the invited player can accept or decline this invitation.', 403)
    else:
        require_member(player, alliance_id)
    if action == 'accept':
        admit_member(alliance, request.player)
    request.status = 'accepted' if action == 'accept' else 'denied'
    request.save(update_fields=['status'])
    event(
        alliance,
        player,
        'membership_' + request.status,
        f'{player.user.username} {request.status} membership for {request.player.user.username}.',
    )
    return {'alliance': alliance_json(alliance, player, True)}


def save_emblem(player, alliance_id, upload):
    from . import profiles

    # Reject outsiders before spending CPU on image decoding, then check again
    # under the membership lock in case the uploader left while it decoded.
    require_member(player, alliance_id)
    content, width, height = profiles.normalize_image(upload, 'avatar')
    with transaction.atomic():
        lock_domain()
        alliance = require_member(player, alliance_id)
        AllianceEmblem.objects.update_or_create(
            alliance=alliance,
            defaults={'content': content, 'width': width, 'height': height, 'version': uuid4()},
        )
        event(alliance, player, 'emblem_updated', f'{player.user.username} updated the alliance emblem.')
        return {'alliance': alliance_json(alliance, player, True)}


@transaction.atomic
def delete_emblem(player, alliance_id):
    lock_domain()
    alliance = require_member(player, alliance_id)
    removed, _ = AllianceEmblem.objects.filter(alliance=alliance).delete()
    if removed:
        event(alliance, player, 'emblem_removed', f'{player.user.username} removed the alliance emblem.')
    return {'alliance': alliance_json(alliance, player, True)}


def emblem_response(alliance_id, version, request):
    version = services.object_id(version)
    image = AllianceEmblem.objects.filter(alliance_id=services.object_id(alliance_id), version=version).first()
    if image is None:
        raise GameError('Emblem not found.', 404)
    etag = f'"{version}"'
    if request.headers.get('If-None-Match') == etag:
        response = HttpResponseNotModified()
    else:
        response = HttpResponse(b'' if request.method == 'HEAD' else bytes(image.content), content_type='image/webp')
        response['Content-Length'] = len(image.content)
        response['Content-Disposition'] = 'inline; filename="alliance-emblem.webp"'
    response['ETag'] = etag
    response['Cache-Control'] = 'public, max-age=31536000, immutable'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@transaction.atomic
def leave(player, alliance_id):
    lock_domain()
    player = lock_players(player)[player.pk]
    alliance = advance_alliance(require_member(player, alliance_id))
    if alliance.state == 'war':
        from . import alliance_wars

        alliance_wars.forfeit_member(player, alliance=alliance, now=timezone.now())
    AllianceMembership.objects.filter(player=player, alliance=alliance).delete()
    if alliance.state == 'ready' and not alliance.memberships.exists() and not alliance.peace_at:
        alliance.peace_requested_at = timezone.now()
        alliance.peace_at = alliance.peace_requested_at + timedelta(seconds=rules()['ready_exit_seconds'])
        alliance.save(update_fields=['peace_requested_at', 'peace_at'])
    event(alliance, player, 'left', f'{player.user.username} left the alliance.')
    return {'left': str(alliance.pk)}


@transaction.atomic
def set_stance(player, alliance_id, state):
    lock_domain()
    alliance = advance_alliance(require_member(player, alliance_id))
    now = timezone.now()
    if state not in ('ready', 'peaceful'):
        raise GameError('Choose peaceful or ready.')
    if alliance.state == 'war':
        raise GameError('This alliance must finish its war first.', 409)
    if state == 'ready':
        if alliance.cooldown_until and now < alliance.cooldown_until:
            raise GameError('The alliance is still in its peace cooldown.', 409)
        if alliance.bank_coins < rules()['minimum_bank']:
            raise GameError(f'The bank needs at least {rules()["minimum_bank"]} coins to become ready.', 409)
        if alliance.state != 'ready':
            memberships = list(alliance.memberships.order_by('player_id'))
            require_war_eligible([m.player_id for m in memberships], now)
            players = lock_players(*(m.player_id for m in memberships))
            for membership in memberships:
                # Keep older web processes functional during rolling deploys;
                # current battle creation never reads this compatibility copy.
                membership.war_deck = snapshot_deck(players[membership.player_id])
                membership.save(update_fields=['war_deck'])
        alliance.state, alliance.peace_at, alliance.peace_requested_at = 'ready', None, None
    elif alliance.state == 'ready' and not alliance.peace_at:
        alliance.peace_requested_at = now
        alliance.peace_at = now + timedelta(seconds=rules()['ready_exit_seconds'])
    alliance.save(update_fields=['state', 'peace_at', 'peace_requested_at'])
    event(alliance, player, 'stance', f'{player.user.username} chose {state}.', {'requested_state': state})
    return {'alliance': alliance_json(alliance, player, True)}


@transaction.atomic
def bank(
    player,
    alliance_id,
    *,
    direction,
    kind,
    amount=1,
    material_id=None,
    definition_id=None,
    card_id=None,
    request_id=None,
):
    from . import crafting

    lock_domain()
    player = lock_players(player)[player.pk]
    payload = dict(
        operation='bank',
        alliance_id=str(alliance_id),
        direction=direction,
        kind=kind,
        amount=amount,
        material_id=material_id,
        definition_id=definition_id,
        card_id=card_id,
    )

    def perform():
        alliance = advance_alliance(require_member(player, alliance_id))
        if direction not in ('deposit', 'withdraw') or kind not in ('coins', 'material', 'item'):
            raise GameError('Choose a valid bank transaction.')
        if alliance.state == 'war':
            raise GameError('The entire bank is locked until the war ends.', 409)
        incoming = direction == 'deposit'
        value = services.positive_int(amount) if kind == 'coins' else quantity(amount)
        if not incoming:
            require_outgoing(alliance, value if kind == 'coins' else 0)
        if kind == 'coins':
            account = Account.objects.select_for_update().get(pk=player.account_id)
            new_personal = account.balance - value if incoming else account.balance + value
            new_bank = alliance.bank_coins + value if incoming else alliance.bank_coins - value
            if not 0 <= new_personal <= MAX_COINS or not 0 <= new_bank <= MAX_COINS:
                raise GameError('Insufficient coins or the resulting balance exceeds its limit.', 409)
            account.balance, alliance.bank_coins = new_personal, new_bank
            account.save(update_fields=['balance'])
            alliance.save(update_fields=['bank_coins'])
            WalletEvent.objects.create(
                player=player,
                amount=-value if incoming else value,
                kind='alliance_bank',
                description=f'{direction.capitalize()} {value} coins {"to" if incoming else "from"} {alliance.name}',
                reference=str(alliance.id),
            )
        elif kind == 'material':
            if not isinstance(material_id, str) or material_id not in crafting.supplies():
                raise GameError('Unknown crafting material.')
            inventory, _ = CraftInventory.objects.get_or_create(player=player)
            inventory.materials = adjust_counts(inventory.materials, {material_id: value}, -1 if incoming else 1)
            alliance.materials = adjust_counts(alliance.materials, {material_id: value}, 1 if incoming else -1)
            inventory.save(update_fields=['materials'])
            alliance.save(update_fields=['materials'])
        elif incoming:
            if value != 1:
                raise GameError('Deposit one physical item card at a time.')
            card = services.available_card(player, card_id)
            definition = catalog.CARD_DEFINITIONS.get(card.definition_id, {})
            if card.starter or definition.get('type') != 'item':
                raise GameError('Only unprotected item cards can enter the shared bank.')
            if any(str(card.pk) in match.card_ids for match in Match.objects.filter(player=player, status='active')):
                raise GameError('This item is committed to an active campaign match.', 409)
            from .alliance_models import WarParticipant

            if WarParticipant.objects.filter(player=player, war__status='active').exists():
                raise GameError('Finish your war before depositing collection items.', 409)
            card.destroyed_at = timezone.now()
            card.save(update_fields=['destroyed_at'])
            services.repair_deck(player)
            alliance.items = adjust_counts(alliance.items, {card.definition_id: 1})
            alliance.save(update_fields=['items'])
        else:
            if (
                not isinstance(definition_id, str)
                or catalog.CARD_DEFINITIONS.get(definition_id, {}).get('type') != 'item'
            ):
                raise GameError('Choose a collectible item.')
            campaign.require_crest(player, catalog.edition_id(definition_id))
            alliance.items = adjust_counts(alliance.items, {definition_id: value}, -1)
            alliance.save(update_fields=['items'])
            Card.objects.bulk_create([Card(owner=player, definition_id=definition_id, health=1) for _ in range(value)])
        if kind == 'coins':
            asset_name = 'coin' if value == 1 else 'coins'
        elif kind == 'material':
            asset_name = crafting.supplies()[material_id]['name']
        else:
            asset_id = card.definition_id if incoming else definition_id
            asset_name = catalog.CARD_DEFINITIONS[asset_id]['name']
        event(
            alliance,
            player,
            'bank_' + direction,
            f'{player.user.username} {"deposited" if incoming else "withdrew"} {value:,} {asset_name}.',
            payload,
        )
        return {'alliance': alliance_json(alliance, player, True)}

    return mutation(player, request_id, payload, perform)


def snapshot_deck(player):
    """Copy the current shared deck for one battle, under the player lock."""
    return [services.card_json(card) for card in services.repair_deck(player)]


@transaction.atomic
def update_war_deck(player, alliance_id):
    """Deprecated client compatibility: refresh the shared deck without a lock-in."""
    lock_domain()
    player = lock_players(player)[player.pk]
    alliance = advance_alliance(require_member(player, alliance_id))
    services.repair_deck(player)
    return {'alliance': alliance_json(alliance, player, True)}


def require_war_eligible(player_ids, now=None):
    from django.db.models import Q

    from .alliance_models import WarParticipant

    if (
        WarParticipant.objects.filter(player_id__in=player_ids)
        .filter(Q(war__status='active') | Q(cooldown_until__gt=now or timezone.now()))
        .exists()
    ):
        raise GameError('A member is still committed to a war or its cooldown.', 409)

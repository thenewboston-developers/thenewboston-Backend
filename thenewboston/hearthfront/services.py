"""Transactional Hearthfront services and isolated game coin accounting."""

import secrets
import unicodedata
from collections import Counter
from datetime import timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from . import balance, campaign, catalog, editions, engine, replays
from .models import Account, Card, GameTransfer, Listing, Match, Player, PlayerCrest, WalletEvent

MAX_COINS = 9_007_199_254_740_991


class GameError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def rules():
    return {
        'pack_cost': getattr(settings, 'BATTLE_PACK_PRICE', catalog.PACK_PRICE),
        'pack_size': getattr(settings, 'BATTLE_PACK_SIZE', catalog.PACK_SIZE),
        'marketplace_fee_percent': getattr(settings, 'BATTLE_MARKET_FEE_PERCENT', catalog.MARKET_FEE_PERCENT),
        'plan_seconds': getattr(settings, 'BATTLE_PLAN_SECONDS', catalog.PLAN_SECONDS),
        'win_reward': getattr(settings, 'BATTLE_WIN_REWARD', catalog.WIN_REWARD),
        'deck_size': catalog.DECK_SIZE,
        'max_copies': catalog.MAX_COPIES,
        'max_level': catalog.MAX_LEVEL,
    }


def positive_int(value, label='Amount'):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= MAX_COINS:
        raise GameError(f'{label} must be a positive whole number no greater than {MAX_COINS}.')
    return value


def object_id(value):
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        raise GameError('Invalid card, listing, or match ID.')


def lock_player(player):
    return Player.objects.select_for_update().get(pk=player.pk)


def no_active_match(player):
    if Match.objects.filter(player=player, status='active').exists():
        raise GameError('Finish or concede your current match before changing cards.', 409)


def available_card(player, card_id):
    card = (
        Card.objects.select_for_update().filter(id=object_id(card_id), owner=player, destroyed_at__isnull=True).first()
    )
    if not card:
        raise GameError('Card not found in your collection.', 404)
    if Listing.objects.filter(card=card, status='active').exists():
        raise GameError('Cancel this card’s marketplace listing first.', 409)
    return card


def card_json(card):
    result = catalog.make_card(card.definition_id, str(card.id), starter=card.starter, xp=card.xp)
    result.update(battles=card.matches, wins=card.wins)
    return result


def collection(player):
    listed = {str(x.card_id): str(x.id) for x in Listing.objects.filter(seller=player, status='active')}
    result = []
    for card in Card.objects.filter(owner=player, destroyed_at__isnull=True).order_by('created_at', 'id'):
        data = card_json(card)
        data.update(listed=str(card.id) in listed, listing_id=listed.get(str(card.id)))
        result.append(data)
    return result


@transaction.atomic
def ensure_player(user):
    """Provision a starter collection once for an existing thenewboston account.

    The parent user row is the lock even before Player exists, so concurrent
    first visits cannot grant duplicate cards or orphan a wallet.
    """
    if not user.is_authenticated or not user.is_active:
        raise GameError('Sign in to continue.', 401)
    existing = Player.objects.filter(user_id=user.pk).first()
    if existing:
        return existing
    user = get_user_model().objects.select_for_update().get(pk=user.pk)
    existing = Player.objects.filter(user=user).first()
    if existing:
        return existing
    account = Account.objects.create(balance=0)
    player = Player.objects.create(user=user, account=account)
    PlayerCrest.objects.create(player=player, edition_id=editions.FOUNDING_EDITION, source='welcome')
    cards = [
        Card(
            owner=player,
            definition_id=definition_id,
            starter=True,
            health=catalog.CARD_DEFINITIONS[definition_id]['base_health'],
        )
        for definition_id in catalog.STARTER_IDS
        for _ in range(catalog.MAX_COPIES)
    ]
    Card.objects.bulk_create(cards)
    player.deck = [str(card.id) for card in cards]
    player.save(update_fields=['deck'])
    return player


def me(player):
    from .profiles import image_urls

    account = Account.objects.get(pk=player.account_id)
    active = Match.objects.filter(player=player, status='active').values_list('id', flat=True).first()
    return {
        'user': {
            'username': player.user.username,
            'is_staff': player.user.is_staff,
            'analytics_id': str(player.user_id),
        },
        'fort_name': player.fort_name,
        **image_urls(player),
        'account': {'account_number': account.account_number, 'balance': account.balance},
        'active_match_id': str(active) if active else None,
        'deck_refill': Player.objects.values_list('deck_refill', flat=True).get(pk=player.pk) or None,
        'settings': rules(),
        'crests': campaign.crests_json(player),
        'unlocked_edition_ids': sorted(campaign.crest_ids(player)),
    }


@transaction.atomic
def save_fort_name(player, fort_name):
    if not isinstance(fort_name, str):
        raise GameError('Fort name must be text.')
    if any(unicodedata.category(character) in {'Cc', 'Cf', 'Cs', 'Zl', 'Zp'} for character in fort_name):
        raise GameError('Fort name cannot contain control characters or invisible formatting.')
    fort_name = fort_name.strip()
    if not 1 <= len(fort_name) <= 40:
        raise GameError('Fort name must contain 1 to 40 characters.')
    player = lock_player(player)
    player.fort_name = fort_name
    player.save(update_fields=['fort_name'])
    return me(player)


def validate_deck(player, card_ids):
    if not isinstance(card_ids, list) or len(card_ids) != catalog.DECK_SIZE:
        raise GameError(f'A deck must contain exactly {catalog.DECK_SIZE} cards.')
    ids = [str(object_id(value)) for value in card_ids]
    if len(set(ids)) != len(ids):
        raise GameError('Each physical card can appear in your deck only once.')
    cards = list(Card.objects.select_for_update().filter(owner=player, id__in=ids, destroyed_at__isnull=True))
    if len(cards) != len(ids):
        raise GameError('Your deck includes a card you do not own.')
    if any(card.definition_id not in catalog.CARD_DEFINITIONS for card in cards):
        raise GameError('Your deck includes a retired or unavailable card.')
    for edition_id in {catalog.edition_id(card.definition_id) for card in cards}:
        campaign.require_crest(player, edition_id)
    if Listing.objects.filter(card_id__in=ids, status='active').exists():
        raise GameError('Listed cards cannot be used in a deck.')
    if any(count > catalog.MAX_COPIES for count in Counter(card.definition_id for card in cards).values()):
        raise GameError(f'A deck allows at most {catalog.MAX_COPIES} copies of each card.')
    if not any(catalog.CARD_DEFINITIONS[card.definition_id]['type'] == 'character' for card in cards):
        raise GameError('A deck must include at least one character.')
    indexed = {str(card.id): card for card in cards}
    return [indexed[value] for value in ids]


def repair_deck(player):
    """Keep the actual shared deck playable, under the caller's Player lock.

    Never take the alliance domain lock here: campaign resolution already holds
    the player lock. Protected starters cannot be traded or consumed, so every
    account retains enough legal copies to refill its 24-card deck.
    """
    available = list(Card.objects.filter(owner=player).order_by('created_at', 'id'))
    indexed = {str(card.id): card for card in available}
    listed = set(Listing.objects.filter(seller=player, status='active').values_list('card_id', flat=True))
    crests = campaign.crest_ids(player)
    counts, kept, selected = Counter(), [], set()
    previous = player.deck if isinstance(player.deck, list) else []

    def eligible(card):
        definition = catalog.CARD_DEFINITIONS.get(card.definition_id)
        return (
            card.destroyed_at is None
            and card.pk not in listed
            and definition
            and catalog.edition_id(card.definition_id) in crests
            and counts[card.definition_id] < catalog.MAX_COPIES
        )

    for value in previous:
        card = indexed.get(str(value))
        if card and str(card.pk) not in selected and eligible(card) and len(kept) < catalog.DECK_SIZE:
            kept.append(card)
            selected.add(str(card.pk))
            counts[card.definition_id] += 1
    if len(kept) == catalog.DECK_SIZE and not any(
        catalog.CARD_DEFINITIONS[card.definition_id]['type'] == 'character' for card in kept
    ):
        card = kept.pop()
        selected.remove(str(card.pk))
        counts[card.definition_id] -= 1
    added = []
    for card in available:
        if len(kept) == catalog.DECK_SIZE:
            break
        definition = catalog.CARD_DEFINITIONS.get(card.definition_id, {})
        if card.starter and definition.get('type') == 'character' and str(card.pk) not in selected and eligible(card):
            kept.append(card)
            selected.add(str(card.pk))
            counts[card.definition_id] += 1
            added.append({'id': str(card.pk), 'name': definition['name']})
    ids = [str(card.pk) for card in kept]
    # Validate the complete replacement before saving anything. No partial deck
    # or new card creation is needed, including for offline war defenders.
    if len(ids) != catalog.DECK_SIZE:
        raise GameError('Your collection needs its protected starter cards restored. Contact support.', 409)
    if ids != player.deck:
        validate_deck(player, ids)
        removed = [
            {
                'id': str(value),
                'name': catalog.CARD_DEFINITIONS.get(indexed[str(value)].definition_id, {}).get(
                    'name', 'Unavailable card'
                )
                if str(value) in indexed
                else 'Unavailable card',
            }
            for value in previous
            if str(value) not in selected
        ]
        player.deck = ids
        count = len(added)
        player.deck_refill = {
            'id': str(uuid4()),
            'added_cards': added,
            'removed_cards': removed,
            'removed_count': len(removed),
            'created_at': timezone.now().isoformat(),
            'message': f'Your deck was refilled with {count} protected starter {"card" if count == 1 else "cards"} '
            'so it stays ready for every battle. Review or edit your deck whenever you like.',
        }
        player.save(update_fields=['deck', 'deck_refill'])
    return kept


@transaction.atomic
def deck_json(player):
    player = lock_player(player)
    repair_deck(player)
    return {'card_ids': player.deck, 'deck_refill': player.deck_refill or None}


@transaction.atomic
def save_deck(player, card_ids):
    player = lock_player(player)
    cards = validate_deck(player, card_ids)
    player.deck = [str(card.id) for card in cards]
    player.deck_refill = {}
    player.save(update_fields=['deck', 'deck_refill'])
    return player.deck


def spend(player, amount, kind, description, reference=''):
    account = Account.objects.select_for_update().get(pk=player.account_id)
    if account.balance < amount:
        raise GameError('Not enough coins.', 409)
    account.balance -= amount
    account.save(update_fields=['balance'])
    WalletEvent.objects.create(player=player, amount=-amount, kind=kind, description=description, reference=reference)
    return account


@transaction.atomic
def buy_pack(player, edition_id=editions.FOUNDING_EDITION):
    player = lock_player(player)
    campaign.require_crest(player, edition_id)
    cost, size = rules()['pack_cost'], rules()['pack_size']
    spend(player, cost, 'pack', f'Opened a {size}-card {editions.EDITIONS[edition_id]["name"]} pack')
    definitions = [catalog.CARD_DEFINITIONS[value] for value in catalog.pack_definition_ids(edition_id)]
    weights = [{'common': 8, 'uncommon': 4, 'rare': 2, 'legendary': 1}[d['rarity']] for d in definitions]
    cards = []
    for definition in secrets.SystemRandom().choices(definitions, weights=weights, k=size):
        cards.append(
            Card.objects.create(
                owner=player, definition_id=definition['definition_id'], health=definition.get('base_health', 1)
            )
        )
    return {
        'cards': [card_json(card) for card in cards],
        'spent': cost,
        'account': me(player)['account'],
        'edition_id': edition_id,
    }


def listing_json(listing, viewer, owned_editions=None):
    edition_id = catalog.edition_id(listing.card.definition_id)
    has_crest = edition_id in (campaign.crest_ids(viewer) if owned_editions is None else owned_editions)
    return {
        'id': str(listing.id),
        'card': card_json(listing.card),
        'seller': listing.seller.user.username,
        'price': listing.price,
        'mine': listing.seller_id == viewer.id,
        'status': listing.status,
        'created_at': listing.created_at.isoformat(),
        'can_buy': has_crest and listing.seller_id != viewer.id and listing.status == 'active',
        'required_crest_id': edition_id,
        'required_crest_name': editions.EDITIONS[edition_id]['crest_name'],
        'lock_reason': None if has_crest else campaign.lock_message(edition_id),
    }


@transaction.atomic
def list_card(player, card_id, price):
    price = positive_int(price, 'Price')
    player = lock_player(player)
    no_active_match(player)
    card = available_card(player, card_id)
    if card.starter:
        raise GameError('Starter cards cannot be traded.')
    if card.definition_id not in catalog.CARD_DEFINITIONS:
        raise GameError('Retired cards cannot be listed for sale.')
    campaign.require_crest(player, catalog.edition_id(card.definition_id))
    listing = Listing.objects.create(card=card, seller=player, price=price)
    repair_deck(player)
    return listing_json(listing, player)


@transaction.atomic
def cancel_listing(player, listing_id):
    player = lock_player(player)
    listing = (
        Listing.objects.select_for_update().filter(id=object_id(listing_id), seller=player, status='active').first()
    )
    if not listing:
        raise GameError('Active listing not found.', 404)
    listing.status, listing.closed_at = 'cancelled', timezone.now()
    listing.save(update_fields=['status', 'closed_at'])
    return {'cancelled': str(listing.id)}


@transaction.atomic
def buy_listing(player, listing_id):
    # Lock players in stable order before cards/accounts, shared with all inventory services.
    preliminary = Listing.objects.filter(id=object_id(listing_id)).first()
    if not preliminary:
        raise GameError('Listing not found.', 404)
    players = {
        p.pk: p
        for p in Player.objects.select_for_update().filter(pk__in=[player.pk, preliminary.seller_id]).order_by('pk')
    }
    player, seller = players[player.pk], players[preliminary.seller_id]
    if player.pk == seller.pk:
        raise GameError('You cannot buy your own listing.')
    no_active_match(player)
    no_active_match(seller)
    listing = Listing.objects.select_for_update().select_related('card').get(pk=preliminary.pk)
    if listing.status != 'active' or listing.card.owner_id != seller.id or listing.card.destroyed_at:
        raise GameError('This listing is no longer available.', 409)
    if listing.card.definition_id not in catalog.CARD_DEFINITIONS:
        raise GameError('This card has retired and is no longer available.', 409)
    campaign.require_crest(player, catalog.edition_id(listing.card.definition_id))
    accounts = {
        a.pk: a
        for a in Account.objects.select_for_update()
        .filter(pk__in=[player.account_id, seller.account_id])
        .order_by('account_number')
    }
    buyer_account, seller_account = accounts[player.account_id], accounts[seller.account_id]
    if buyer_account.balance < listing.price:
        raise GameError('Not enough coins.', 409)
    fee = (listing.price * rules()['marketplace_fee_percent'] + 99) // 100
    if seller_account.balance + listing.price - fee > MAX_COINS:
        raise GameError('The seller’s balance cannot accept this payment.', 409)
    buyer_account.balance -= listing.price
    seller_account.balance += listing.price - fee
    buyer_account.save(update_fields=['balance'])
    seller_account.save(update_fields=['balance'])
    listing.card.owner = player
    listing.card.save(update_fields=['owner'])
    listing.buyer, listing.status, listing.closed_at = player, 'sold', timezone.now()
    listing.save(update_fields=['buyer', 'status', 'closed_at'])
    name = catalog.CARD_DEFINITIONS[listing.card.definition_id]['name']
    WalletEvent.objects.create(
        player=player,
        amount=-listing.price,
        kind='market_buy',
        description=f'Bought {name}',
        reference=str(listing.id),
    )
    WalletEvent.objects.create(
        player=seller,
        amount=listing.price - fee,
        kind='market_sale',
        description=f'Sold {name}; {fee} coin fee burned',
        reference=str(listing.id),
    )
    return {'card': card_json(listing.card), 'fee': fee, 'account': me(player)['account']}


@transaction.atomic
def grant_coins(username, amount, actor=None, reason='Manual admin grant'):
    amount = positive_int(amount)
    reason = str(reason).strip()
    if not reason or len(reason) > 250:
        raise GameError('A grant reason of 1–250 characters is required.')
    player = Player.objects.select_for_update().filter(user__username=username).first()
    if not player:
        raise GameError('Player not found.', 404)
    account = Account.objects.select_for_update().get(pk=player.account_id)
    if account.balance + amount > MAX_COINS:
        raise GameError('The resulting balance would exceed the supported maximum.')
    account.balance += amount
    account.save(update_fields=['balance'])
    WalletEvent.objects.create(player=player, amount=amount, kind='admin_grant', description=reason, actor=actor)
    return {
        'username': username,
        'granted': amount,
        'account': {'account_number': account.pk, 'balance': account.balance},
    }


def transfer_fee():
    return max(0, int(getattr(settings, 'HEARTHFRONT_TRANSFER_FEE', 1)))


def transfer_json(transfer):
    return {
        'id': str(transfer.pk),
        'sender': transfer.sender_id,
        'recipient': transfer.recipient_id,
        'amount': transfer.amount,
        'transaction_fee': transfer.transaction_fee,
        'created_at': transfer.created_at.isoformat(),
    }


@transaction.atomic
def transfer_coins(player, recipient=None, amount=None, request_id=None, *, recipient_username=None):
    from .transfers import resolve_recipient

    amount = positive_int(amount)
    recipient = resolve_recipient(recipient, recipient_username)
    if recipient == player.account_id:
        raise GameError('You cannot transfer coins to your own account.')
    # Match marketplace lock order: all participants, then their wallets.
    # Locking just the sender can deadlock with concurrent reverse transfers.
    participants = list(
        Player.objects.select_for_update().filter(account_id__in=[player.account_id, recipient]).order_by('pk')
    )
    if len(participants) != 2:
        raise GameError('Recipient player not found.', 404)
    player = next(value for value in participants if value.pk == player.pk)
    transfer_id = object_id(request_id) if request_id is not None else uuid4()
    existing = GameTransfer.objects.filter(pk=transfer_id).first()
    if existing:
        if existing.sender_id != player.account_id or existing.recipient_id != recipient or existing.amount != amount:
            raise GameError('This transfer request ID was already used for a different transfer.', 409)
        return {'block': transfer_json(existing), 'account': me(player)['account'], 'replayed': True}
    accounts = {
        account.pk: account
        for account in Account.objects.select_for_update().filter(pk__in=[player.account_id, recipient]).order_by('pk')
    }
    sender_account, recipient_account = accounts[player.account_id], accounts[recipient]
    fee = transfer_fee()
    if sender_account.balance < amount + fee:
        raise GameError('Not enough coins to cover the amount and transfer fee.', 409)
    if recipient_account.balance + amount > MAX_COINS:
        raise GameError('The recipient’s balance cannot accept this payment.', 409)
    sender_account.balance -= amount + fee
    recipient_account.balance += amount
    sender_account.save(update_fields=['balance'])
    recipient_account.save(update_fields=['balance'])
    transfer = GameTransfer.objects.create(
        id=transfer_id,
        sender=sender_account,
        recipient=recipient_account,
        amount=amount,
        transaction_fee=fee,
    )
    return {'block': transfer_json(transfer), 'account': me(player)['account'], 'replayed': False}


def public_transfer_history(username, page=1):
    from .transfers import public_transfer_history as history

    return history(username, page)


def wallet(player):
    from django.db.models import Q

    account = me(player)['account']
    events = [
        {
            'id': f'event-{event.id}',
            'amount': event.amount,
            'kind': event.kind,
            'description': event.description,
            'created_at': event.created_at.isoformat(),
            'reference': event.reference,
        }
        for event in player.wallet_events.all()[:100]
    ]
    transfers = GameTransfer.objects.filter(Q(sender_id=player.account_id) | Q(recipient_id=player.account_id))
    for transfer in transfers[:100]:
        outgoing = transfer.sender_id == player.account_id
        events.append(
            {
                'id': str(transfer.id),
                'amount': -(transfer.amount + transfer.transaction_fee) if outgoing else transfer.amount,
                'kind': 'transfer_out' if outgoing else 'transfer_in',
                'description': 'Hearthfront coins sent' if outgoing else 'Hearthfront coins received',
                'counterparty': transfer.recipient_id if outgoing else transfer.sender_id,
                'fee': transfer.transaction_fee if outgoing else 0,
                'created_at': transfer.created_at.isoformat(),
                'reference': str(transfer.id),
            }
        )
    events = sorted(events, key=lambda event: event['created_at'], reverse=True)[:100]
    return {
        'account': account,
        **account,
        'events': events,
        'transactions': events,
        'transaction_fee': transfer_fee(),
    }


def award_victory_coins(match):
    """Credit the configured reward once, when the player wins. Called under the player lock."""
    amount = rules()['win_reward']
    if match.state.get('winner') != 'player' or '_coin_reward' in match.state or amount <= 0:
        return
    account = Account.objects.select_for_update().get(pk=match.player.account_id)
    # A balance at the supported maximum simply receives no further reward.
    amount = min(amount, MAX_COINS - account.balance)
    if amount <= 0:
        return
    account.balance += amount
    account.save(update_fields=['balance'])
    description = 'Victory reward'
    if match.chapter_id:
        stage = editions.chapter_stages(match.chapter_id)[match.stage_number - 1]
        description = f'Victory reward · {stage["opponent_name"]}'
    WalletEvent.objects.create(
        player=match.player, amount=amount, kind='battle_reward', description=description, reference=str(match.id)
    )
    match.state['_coin_reward'] = {'amount': amount}


def match_json(match):
    from .profiles import image_urls

    result = engine.public_state(match.state, include_remaining_deck=match.status == 'active')
    result.update(
        id=str(match.id),
        deadline=match.deadline.isoformat(),
        created_at=match.created_at.isoformat(),
        fort_name=match.player.fort_name,
        fort_image_url=image_urls(match.player)['fort_image_url'],
        plan_seconds=rules()['plan_seconds'],
        siege_start_round=catalog.FATIGUE_ROUND,
        planning_starts_at=match.state.get(
            '_planning_starts_at', (match.deadline - timedelta(seconds=rules()['plan_seconds'])).isoformat()
        ),
        chapter_id=match.chapter_id or None,
        edition_id=match.chapter_id or None,
        stage_number=match.stage_number,
        crest_earned=match.state.get('_crest_earned'),
        coin_reward=match.state.get('_coin_reward'),
        supply_rewards=match.state.get('_supply_rewards', []),
        stage_cleared=match.state.get('_stage_cleared'),
    )
    if match.chapter_id:
        chapter = editions.EDITIONS[match.chapter_id]
        stage = editions.chapter_stages(match.chapter_id)[match.stage_number - 1]
        result.update(
            chapter_name=chapter['chapter_name'],
            stage_name=stage['name'],
            opponent_name=stage['opponent_name'],
            campaign_progress=campaign.progress_json(match.player, match.chapter_id),
        )
        if result.get('boss'):
            result['boss'].update(editions.boss_ability(match.chapter_id) or {})
        if match.status == 'finished':
            result.update(
                next_stage=campaign.next_stage_json(match),
                chapter_path=campaign.chapter_path_json(match),
            )
    if match.state.get('_replay'):
        result['replay'] = catalog.normalize_display_names(match.state['_replay'])
    if match.status == 'active':
        result['draft_plan'] = match.draft_plan
    return result


@transaction.atomic
def apply_match_updates(match):
    # A player may edit their next battle's deck while this match is running.
    # Read the latest saved deck under its lock rather than saving a stale copy
    # attached to a match object loaded before the edit.
    match.player = lock_player(match.player)
    updates = engine.collection_updates(match.state)
    for data in updates['cards']:
        fields = {
            'health': data.get('health', 1),
            'xp': data.get('xp', 0),
            'matches': data.get('battles', 0),
            'wins': data.get('wins', 0),
        }
        if data['type'] == 'character':
            # A rolling deployment can resume a battle whose earlier rounds used
            # the old rules. Restore only character copies in this live match;
            # completed historical battles are never reapplied.
            fields['destroyed_at'] = None
        Card.objects.filter(id=data['id'], owner=match.player).update(**fields)
    dead = list(updates['consumed_ids'])
    Card.objects.filter(id__in=dead, owner=match.player, starter=False, destroyed_at__isnull=True).update(
        destroyed_at=timezone.now()
    )
    if match.state['status'] == 'finished':
        from .crafting import award_victory_supplies

        award_victory_supplies(match)
        match.status, match.finished_at = 'finished', timezone.now()
        match.ai_plan, match.draft_plan = {}, {}
        campaign.record_victory(match)
        award_victory_coins(match)
    if dead:
        repair_deck(match.player)
    match.save()


def next_ai_plan(match):
    # The opponent commits before the human can submit, and receives public visibility only.
    match.ai_plan = engine.heuristic_plan(engine.public_state(match.state, 'opponent'), 'opponent')


def advance_match(match, plan):
    previous = match.state
    try:
        match.state = engine.resolve_round(match.state, plan, match.ai_plan)
    except (ValueError, TypeError, KeyError) as exc:
        raise GameError(str(exc)) from exc
    match.draft_plan = {}
    replay = replays.build(previous, match.state)
    match.state['_replay'] = replay
    planning_starts_at = timezone.now() + timedelta(milliseconds=replay['duration_ms'])
    match.state['_planning_starts_at'] = planning_starts_at.isoformat()
    match.deadline = planning_starts_at + timedelta(seconds=rules()['plan_seconds'])
    if match.state['status'] == 'active':
        next_ai_plan(match)
    apply_match_updates(match)
    return match


def expire_if_needed(match):
    if match.status == 'active' and match.deadline <= timezone.now():
        advance_match(match, match.draft_plan or {})
    return match


@transaction.atomic
def start_match(player, chapter_id=None, stage_number=None):
    player = lock_player(player)
    no_active_match(player)
    if chapter_id is not None:
        campaign.validate_stage(player, chapter_id, stage_number)
    elif stage_number is not None:
        raise GameError('Choose a chapter for this stage.')
    cards = repair_deck(player)
    # Saved battle history makes this account-wide across browsers and devices.
    # The player lock also serializes simultaneous first-battle requests.
    show_start_notice = not Match.objects.filter(player=player).exists()
    opponent = campaign.opponent_cards(chapter_id, stage_number) if chapter_id is not None else None
    boss = editions.CHAPTER_BOSSES.get(chapter_id) if stage_number == editions.STAGE_COUNT else None
    owned_cards = [card_json(card) for card in cards]
    state = (
        engine.new_match(owned_cards, opponent_cards=opponent, boss=boss)
        if opponent is not None
        else engine.new_match(owned_cards)
    )
    state['_balance_snapshot'] = balance.snapshot_match(state)
    planning_starts_at = timezone.now()
    state['_planning_starts_at'] = planning_starts_at.isoformat()
    match = Match(
        player=player,
        state=state,
        card_ids=[str(card.id) for card in cards],
        chapter_id=chapter_id or '',
        stage_number=stage_number,
        deadline=planning_starts_at + timedelta(seconds=rules()['plan_seconds']),
    )
    next_ai_plan(match)
    match.save()
    result = match_json(match)
    # Only the successful creation response can show onboarding. Resuming or
    # refreshing this match must not show it again.
    result['show_start_notice'] = show_start_notice
    return result


def locked_match(player, match_id=None):
    player = lock_player(player)
    query = Match.objects.select_for_update().filter(player=player)
    match = query.filter(pk=object_id(match_id)).first() if match_id else query.filter(status='active').first()
    if not match:
        if match_id:
            raise GameError('Match not found.', 404)
        return None
    match.player = player
    return match


@transaction.atomic
def get_match(player, match_id=None):
    match = locked_match(player, match_id)
    return match_json(expire_if_needed(match)) if match else None


@transaction.atomic
def submit_plan(player, match_id, plan, draft=False):
    match = locked_match(player, match_id)
    if match.status != 'active':
        raise GameError('This match has already finished.', 409)
    if match.deadline <= timezone.now():
        # Resolve the expired round without accepting a late order. Return new state so the
        # transaction commits; raising here would roll back the timeout resolution.
        expire_if_needed(match)
        result = match_json(match)
        result['notice'] = 'The previous round’s planning time expired; its saved plan was resolved.'
        return result
    if not isinstance(plan, dict):
        raise GameError('Plan must be an object.')
    if type(plan.get('round')) is not int or plan.get('round') != match.state['round']:
        raise GameError('The round has changed. Refresh the match before submitting a plan.', 409)
    plan = {key: value for key, value in plan.items() if key != 'round'}
    try:
        engine.validate_plan(match.state, 'player', plan)
    except (ValueError, TypeError, KeyError) as exc:
        raise GameError(str(exc)) from exc
    if draft:
        match.draft_plan = plan
        match.save(update_fields=['draft_plan'])
    else:
        advance_match(match, plan)
    return match_json(match)


@transaction.atomic
def concede_match(player, match_id):
    match = locked_match(player, match_id)
    expire_if_needed(match)
    if match.status == 'active':
        match.state = engine.concede(match.state, 'player')
        apply_match_updates(match)
    return match_json(match)

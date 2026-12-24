"""Public, explicitly selected player data and bounded database-backed images."""

import re
import unicodedata
import warnings
from io import BytesIO
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Case, Count, Exists, ExpressionWrapper, F, FloatField, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Lower
from django.http import HttpResponse, HttpResponseNotModified
from PIL import Image, ImageOps, UnidentifiedImageError

from . import balance, catalog, services
from .models import Card, Listing, Match, Player, PlayerImage

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
MAX_IMAGE_EDGE = 8192
IMAGE_KINDS = frozenset(('avatar', 'fort'))
IMAGE_FORMATS = ('JPEG', 'PNG', 'WEBP')
PAGE_SIZE = 25


def parse_page(value):
    if isinstance(value, bool) or not re.fullmatch(r'[0-9]{1,7}', str(value)):
        raise services.GameError('Page must be a positive whole number.')
    number = int(value)
    if not 1 <= number <= 1_000_000:
        raise services.GameError('Page must be between 1 and 1000000.')
    return number


def paginate(queryset, page=1, page_size=PAGE_SIZE, serializer=None, count_queryset=None):
    page = parse_page(page)
    count = (queryset if count_queryset is None else count_queryset).count()
    offset = (page - 1) * page_size
    records = list(queryset[offset : offset + page_size]) if offset < count else []
    return {
        'results': [serializer(value) for value in records] if serializer else records,
        'count': count,
        'page': page,
        'pages': max(1, (count + page_size - 1) // page_size),
    }


def public_players():
    images = PlayerImage.objects.filter(player_id=OuterRef('pk'))
    return (
        Player.objects.select_related('user', 'account')
        .only(
            'id',
            'fort_name',
            'created_at',
            'user__id',
            'user__username',
            'account__account_number',
            'account__balance',
        )
        .annotate(
            avatar_version=Subquery(images.filter(kind='avatar').values('version')[:1]),
            fort_version=Subquery(images.filter(kind='fort').values('version')[:1]),
        )
    )


def image_urls(player):
    if hasattr(player, 'avatar_version') and hasattr(player, 'fort_version'):
        versions = {'avatar': player.avatar_version, 'fort': player.fort_version}
    else:
        versions = dict(PlayerImage.objects.filter(player=player).values_list('kind', 'version'))
    return {
        field: f'/api/hearthfront/media/{player.pk}/{kind}/{versions[kind]}' if versions.get(kind) else None
        for kind, field in (('avatar', 'avatar_url'), ('fort', 'fort_image_url'))
    }


def avatar_urls(player_ids):
    """Fetch roster thumbnails in one query without loading image binary data."""
    return {
        player_id: f'/api/hearthfront/media/{player_id}/avatar/{version}'
        for player_id, version in PlayerImage.objects.filter(player_id__in=player_ids, kind='avatar').values_list(
            'player_id', 'version'
        )
    }


def public_identity(player):
    return {
        'username': player.user.username,
        'fort_name': player.fort_name,
        **image_urls(player),
        'account_number': player.account_id,
        'balance': player.account.balance,
        'joined_at': player.created_at.isoformat(),
    }


def player_search(prefix='', page=1):
    if (
        not isinstance(prefix, str)
        or len(prefix) > 150
        or any(unicodedata.category(character) in {'Cc', 'Cf', 'Cs'} for character in prefix)
    ):
        raise services.GameError('Search by a username prefix of at most 150 characters.')
    queryset = (
        public_players().filter(user__username__istartswith=prefix.strip()).order_by(Lower('user__username'), 'pk')
    )
    return paginate(queryset, page, 10, public_identity)


def ranked_players():
    finished = Q(matches__status='finished')
    return (
        public_players()
        .annotate(
            battle_count=Count('matches', filter=finished),
            win_count=Count('matches', filter=finished & Q(matches__winner='player')),
            loss_count=Count('matches', filter=finished & Q(matches__winner='opponent')),
            draw_count=Count('matches', filter=finished & Q(matches__winner='draw')),
            username_key=Lower('user__username'),
        )
        .annotate(
            win_percent=Case(
                When(battle_count=0, then=Value(0.0)),
                default=ExpressionWrapper(F('win_count') * 100.0 / F('battle_count'), output_field=FloatField()),
                output_field=FloatField(),
            )
        )
        .order_by('-win_count', '-win_percent', 'username_key', 'pk')
    )


def profile_json(player, rank):
    return {
        **public_identity(player),
        'stats': {
            'wins': player.win_count,
            'losses': player.loss_count,
            'draws': player.draw_count,
            'battles': player.battle_count,
            'win_rate': round(player.win_percent, 2),
        },
        'rank': rank,
    }


def leaderboard(page=1):
    # Counting players does not require the match aggregation used to order them.
    result = paginate(ranked_players(), page, count_queryset=Player.objects.all())
    offset = (result['page'] - 1) * PAGE_SIZE
    result['results'] = [profile_json(player, offset + index + 1) for index, player in enumerate(result['results'])]
    return result


def get_profile(username):
    from .campaign import crests_json

    username = get_user_model()._meta.get_field('username').clean(username, None)
    player = ranked_players().filter(user__username=username).first()
    if player is None:
        raise services.GameError('Player not found.', 404)
    ahead = (
        Q(win_count__gt=player.win_count)
        | Q(win_count=player.win_count, win_percent__gt=player.win_percent)
        | Q(win_count=player.win_count, win_percent=player.win_percent, username_key__lt=player.username_key)
        | Q(
            win_count=player.win_count,
            win_percent=player.win_percent,
            username_key=player.username_key,
            pk__lt=player.pk,
        )
    )
    return {**profile_json(player, ranked_players().filter(ahead).count() + 1), 'crests': crests_json(player)}


def battle_history(username, page=1):
    from .editions import chapter_stages

    username = get_user_model()._meta.get_field('username').clean(username, None)
    player = Player.objects.only('id').filter(user__username=username).first()
    if player is None:
        raise services.GameError('Player not found.', 404)
    records = (
        Match.objects.filter(player=player, status='finished')
        .order_by('-finished_at', '-created_at', '-id')
        .values('id', 'created_at', 'finished_at', 'state__round', 'state__winner', 'chapter_id', 'stage_number')
    )
    return paginate(
        records,
        page,
        serializer=lambda match: {
            'id': str(match['id']),
            'result': {'player': 'win', 'opponent': 'loss', 'draw': 'draw'}.get(match['state__winner'], 'draw'),
            'round': match['state__round'],
            'created_at': match['created_at'].isoformat(),
            'finished_at': match['finished_at'].isoformat() if match['finished_at'] else None,
            'opponent': (
                chapter_stages(match['chapter_id'])[match['stage_number'] - 1]['opponent_name']
                if match['chapter_id']
                else 'The woodland outpost'
            ),
            'chapter_id': match['chapter_id'] or None,
            'stage_number': match['stage_number'],
        },
    )


def public_battle(match_id):
    """Read a completed battlefield without resolving rounds or exposing either hand."""
    from .editions import EDITIONS, chapter_stages

    match = (
        Match.objects.select_related('player__user').filter(id=services.object_id(match_id), status='finished').first()
    )
    if match is None:
        raise services.GameError('Completed battle not found.', 404)

    identity = {
        'username': match.player.user.username,
        'fort_name': match.player.fort_name,
        **image_urls(match.player),
    }
    result = {
        'id': str(match.id),
        'status': 'finished',
        'read_only': True,
        'round': match.state['round'],
        'energy': match.state['energy'],
        'winner': match.state['winner'],
        'created_at': match.created_at.isoformat(),
        'finished_at': match.finished_at.isoformat() if match.finished_at else None,
        'player': identity,
        'fort_name': identity['fort_name'],
        'fort_image_url': identity['fort_image_url'],
        'opponent_name': 'The woodland outpost',
        'chapter_id': match.chapter_id or None,
        'edition_id': match.chapter_id or None,
        'stage_number': match.stage_number,
        'sides': {},
        'log': balance.combat_events(match.state),
    }
    # Keep an explicit public projection. Private replay/snapshot data contains
    # original hands and draw order, and must never be copied into this response.
    for side in ('player', 'opponent'):
        board = match.state['sides'][side]
        result['sides'][side] = {
            'fort': board['fort'],
            'hand_count': len(board.get('hand', [])),
            'deck_count': len(board.get('deck', [])),
            **{
                zone: [public_battle_card(card) for card in board.get(zone, [])]
                for zone in ('lanes', 'bench', 'fallen', 'spent')
            },
        }
    if match.chapter_id:
        stage = chapter_stages(match.chapter_id)[match.stage_number - 1]
        result.update(
            chapter_name=EDITIONS[match.chapter_id]['chapter_name'],
            stage_name=stage['name'],
            opponent_name=stage['opponent_name'],
        )
    return catalog.normalize_display_names(result)


def public_battle_card(card):
    if card is None:
        return None
    result = balance.safe_card(card)
    if result['type'] == 'character':
        result['effective_attack'] = result['attack'] + result.get('match_attack_bonus', 0)
    return result


def inventory_owner(username):
    username = get_user_model()._meta.get_field('username').clean(username, None)
    player = Player.objects.only('id', 'deck').filter(user__username=username).first()
    if player is None:
        raise services.GameError('Player not found.', 404)
    return player


def saved_card_ids(player):
    """Read legacy saved decks defensively without changing them on a public GET."""
    if not isinstance(player.deck, list):
        return []
    ids = []
    seen = set()
    for value in player.deck:
        if not isinstance(value, str):
            continue
        try:
            card_id = str(UUID(value))
        except ValueError:
            continue
        if card_id not in seen:
            ids.append(card_id)
            seen.add(card_id)
    return ids


def owned_cards(player):
    return Card.objects.filter(owner=player, destroyed_at__isnull=True).annotate(
        listed=Exists(Listing.objects.filter(card_id=OuterRef('pk'), seller=player, status='active'))
    )


def public_card(card, deck_ids):
    return {**services.card_json(card), 'listed': card.listed, 'in_deck': str(card.id) in deck_ids}


def public_collection(username, page=1):
    player = inventory_owner(username)
    deck_ids = set(saved_card_ids(player))
    return paginate(
        owned_cards(player).order_by('created_at', 'id'),
        page,
        page_size=24,
        serializer=lambda card: public_card(card, deck_ids),
    )


def public_deck(username):
    player = inventory_owner(username)
    card_ids = saved_card_ids(player)
    cards = {str(card.id): card for card in owned_cards(player).filter(id__in=card_ids)}
    deck_ids = set(card_ids)
    return {
        'cards': [public_card(cards[card_id], deck_ids) for card_id in card_ids if card_id in cards],
        'capacity': catalog.DECK_SIZE,
    }


def normalize_image(upload, kind):
    if kind not in IMAGE_KINDS:
        raise services.GameError('Unknown image type.', 404)
    if not upload or not hasattr(upload, 'read'):
        raise services.GameError('Choose one image file.')
    if upload.size > MAX_UPLOAD_BYTES:
        raise services.GameError('Images must be at most 5 MiB.', 413)
    content = upload.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise services.GameError('Images must be at most 5 MiB.', 413)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(BytesIO(content), formats=IMAGE_FORMATS) as source:
                width, height = source.size
                if width * height > MAX_IMAGE_PIXELS or max(width, height) > MAX_IMAGE_EDGE:
                    raise services.GameError('Images must be at most 16 megapixels and 8192 pixels per edge.', 413)
                if getattr(source, 'n_frames', 1) != 1:
                    raise services.GameError('Choose a still JPEG, PNG, or WebP image.')
                source.verify()
            with Image.open(BytesIO(content), formats=IMAGE_FORMATS) as source:
                source.load()
                image = ImageOps.exif_transpose(source)
                image = image.convert('RGBA' if 'A' in image.getbands() or 'transparency' in image.info else 'RGB')
                if kind == 'avatar':
                    image = ImageOps.fit(image, (512, 512), method=Image.Resampling.LANCZOS)
                else:
                    image.thumbnail((1600, 1200), Image.Resampling.LANCZOS)
                result = BytesIO()
                image.save(result, format='WEBP', quality=86, method=4, exif=b'', icc_profile=b'')
                normalized = result.getvalue()
                limit = 512 * 1024 if kind == 'avatar' else 2 * 1024 * 1024
                if len(normalized) > limit:
                    raise services.GameError('This image is too detailed to store. Try a smaller image.')
                return normalized, image.width, image.height
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise services.GameError('This image is too large to process.', 413)
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, OverflowError):
        raise services.GameError('Choose a valid JPEG, PNG, or WebP image.')


def save_image(player, kind, upload):
    content, width, height = normalize_image(upload, kind)
    with transaction.atomic():
        player = services.lock_player(player)
        PlayerImage.objects.update_or_create(
            player=player,
            kind=kind,
            defaults={'content': content, 'width': width, 'height': height, 'version': uuid4()},
        )
        return services.me(player)


@transaction.atomic
def delete_image(player, kind):
    if kind not in IMAGE_KINDS:
        raise services.GameError('Unknown image type.', 404)
    player = services.lock_player(player)
    PlayerImage.objects.filter(player=player, kind=kind).delete()
    return services.me(player)


def media_response(player_id, kind, version, request):
    if kind not in IMAGE_KINDS or not str(player_id).isdigit() or not 0 < int(player_id) < 2**63:
        raise services.GameError('Image not found.', 404)
    version = services.object_id(version)
    image = PlayerImage.objects.filter(player_id=player_id, kind=kind, version=version).first()
    if image is None:
        raise services.GameError('Image not found.', 404)
    etag = f'"{version}"'
    if request.headers.get('If-None-Match') == etag:
        response = HttpResponseNotModified()
    else:
        response = HttpResponse(b'' if request.method == 'HEAD' else bytes(image.content), content_type='image/webp')
        response['Content-Length'] = len(image.content)
        response['Content-Disposition'] = f'inline; filename="{kind}.webp"'
    response['ETag'] = etag
    response['Cache-Control'] = 'public, max-age=31536000, immutable'
    response['X-Content-Type-Options'] = 'nosniff'
    return response

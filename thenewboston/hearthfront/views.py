from functools import wraps
from io import BytesIO

from django.core.exceptions import RequestDataTooBig, TooManyFieldsSent, TooManyFilesSent, ValidationError
from django.core.files.uploadhandler import FileUploadHandler, StopUpload
from django.db import IntegrityError
from django.http import JsonResponse
from django.http.multipartparser import MultiPartParserError
from django.http.response import HttpResponseBase
from django.middleware.csrf import get_token
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes
from rest_framework.exceptions import APIException, ParseError, ValidationError as RestValidationError
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework_simplejwt.authentication import JWTAuthentication

from . import campaign, catalog, editions, profiles, services
from .models import Listing, Match, Player


class RequestTooLarge(APIException):
    status_code = 413
    default_detail = 'Request is too large.'
    default_code = 'request_too_large'


class BoundedJSONParser(JSONParser):
    """Read at most 64 KiB, including when session CSRF triggers DRF parsing."""

    def parse(self, stream, media_type=None, parser_context=None):
        request = (parser_context or {}).get('request')
        if request:
            try:
                length = int(request.META.get('CONTENT_LENGTH') or 0)
            except ValueError:
                raise ParseError('Invalid request size.') from None
            if length > 64_000:
                raise RequestTooLarge()
        body = stream.read(64_001)
        if len(body) > 64_000:
            raise RequestTooLarge()
        try:
            return super().parse(BytesIO(body), media_type=media_type, parser_context=parser_context)
        except (ValueError, RecursionError, UnicodeDecodeError):
            raise ParseError('Request body must be valid JSON.') from None


class ImageUploadLimit(FileUploadHandler):
    """Stop oversized/multiple files before Django stores their remaining bytes."""

    def __init__(self, request):
        super().__init__(request)
        self.received = 0
        self.files = 0

    def new_file(self, *args, **kwargs):
        self.files += 1
        if self.files > 1:
            self.request.image_upload_error = ('Choose one image file.', 400)
            raise StopUpload(connection_reset=True)
        super().new_file(*args, **kwargs)

    def receive_data_chunk(self, raw_data, start):
        self.received += len(raw_data)
        if self.received > profiles.MAX_UPLOAD_BYTES:
            self.request.image_upload_error = ('Images must be at most 5 MiB.', 413)
            raise StopUpload(connection_reset=True)
        return raw_data

    def file_complete(self, file_size):
        return None


def absolute_media(value, request, is_url=False):
    """Media is hosted by the API origin, independently of the React asset host."""
    if isinstance(value, dict):
        return {key: absolute_media(item, request, key == 'url' or key.endswith('_url')) for key, item in value.items()}
    if isinstance(value, list):
        return [absolute_media(item, request, is_url) for item in value]
    if is_url and isinstance(value, str) and value.startswith('/api/hearthfront/'):
        return request.build_absolute_uri(value)
    return value


def endpoint(methods=('GET',), public=False, multipart=False):
    """Use the site's JWT authentication while retaining bounded game payloads.

    Session authentication supports Django staff sessions and enforces CSRF on
    mutations. JWT requests do not use cross-site ambient cookie credentials.
    """

    def decorate(function):
        @wraps(function)
        def wrapped(request, *args, **kwargs):
            try:
                if not public:
                    if not request.user.is_authenticated:
                        return JsonResponse({'error': 'Sign in to continue.'}, status=401)
                    request.player = services.ensure_player(request.user)
                if request.method in ('POST', 'PUT', 'PATCH') and not multipart:
                    data = request.data
                    if not isinstance(data, dict):
                        raise services.GameError('Request body must be an object.')
                    pending = [data]
                    while pending:
                        value = pending.pop()
                        if isinstance(value, dict):
                            pending.extend(value.keys())
                            pending.extend(value.values())
                        elif isinstance(value, list):
                            pending.extend(value)
                        elif isinstance(value, str):
                            try:
                                value.encode('utf-8')
                            except UnicodeEncodeError:
                                raise services.GameError('Text must contain valid Unicode characters.')
                elif request.method == 'POST' and multipart:
                    if request._request.content_type != 'multipart/form-data':
                        raise services.GameError('Upload an image using multipart form data.', 415)
                    files = request.FILES
                    if (
                        sum(len(value.encode('utf-8')) for values in request.POST.lists() for value in values[1])
                        > 64_000
                    ):
                        raise services.GameError('Image form fields are too large.', 413)
                    if getattr(request._request, 'image_upload_error', None):
                        raise services.GameError(*request._request.image_upload_error)
                    if (
                        set(files) != {'file'}
                        or len(files.getlist('file')) != 1
                        or set(request.POST) - {'csrfmiddlewaretoken'}
                    ):
                        raise services.GameError('Provide exactly one image in the file field.')
                result = function(request, *args, **kwargs)
                if isinstance(result, HttpResponseBase):
                    return result
                response = JsonResponse(absolute_media(result, request))
                if not public or request.user.is_authenticated:
                    response['Cache-Control'] = 'private, no-store'
                    response['Vary'] = 'Authorization, Cookie'
                return response
            except services.GameError as exc:
                return JsonResponse({'error': str(exc)}, status=exc.status)
            except ValidationError as exc:
                return JsonResponse(
                    {'error': ' '.join(exc.messages), 'details': getattr(exc, 'message_dict', exc.messages)}, status=400
                )
            except (RestValidationError, ParseError) as exc:
                return JsonResponse({'error': 'Request body is invalid.', 'details': exc.detail}, status=400)
            except (ValueError, RecursionError, UnicodeDecodeError):
                return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
            except IntegrityError:
                return JsonResponse(
                    {'error': 'This operation conflicts with an existing account, listing, or match.'}, status=409
                )
            except RequestDataTooBig:
                return JsonResponse({'error': 'Request is too large.'}, status=413)
            except (TooManyFilesSent, TooManyFieldsSent, MultiPartParserError):
                return JsonResponse({'error': 'Provide exactly one image file.'}, status=400)

        wrapped = authentication_classes([JWTAuthentication, SessionAuthentication])(wrapped)
        wrapped = permission_classes([AllowAny])(wrapped)
        wrapped = parser_classes([MultiPartParser] if multipart else [BoundedJSONParser])(wrapped)
        view = api_view(list(methods))(wrapped)
        if not multipart:
            return view

        @csrf_exempt
        @wraps(view)
        def bounded_upload(request, *args, **kwargs):
            if request.method == 'POST':
                try:
                    length = int(request.META.get('CONTENT_LENGTH') or 0)
                except ValueError:
                    return JsonResponse({'error': 'Invalid request size.'}, status=400)
                if length > profiles.MAX_UPLOAD_BYTES + 64 * 1024:
                    return JsonResponse({'error': 'Images must be at most 5 MiB.'}, status=413)
                request.upload_handlers.insert(0, ImageUploadLimit(request))
            try:
                return view(request, *args, **kwargs)
            except RequestDataTooBig:
                return JsonResponse({'error': 'Image request is too large.'}, status=413)
            except (TooManyFilesSent, TooManyFieldsSent, MultiPartParserError):
                return JsonResponse({'error': 'Provide exactly one image file.'}, status=400)

        return bounded_upload

    return decorate


@ensure_csrf_cookie
@endpoint(public=True)
def csrf(request):
    return {'csrfToken': get_token(request)}


@endpoint(('GET', 'PATCH'))
def me(request):
    if request.method == 'PATCH':
        if set(request.data) != {'fort_name'}:
            raise services.GameError('Provide only a fort_name field.')
        return services.save_fort_name(request.player, request.data['fort_name'])
    return services.me(request.player)


@endpoint(public=True)
def players(request):
    return profiles.player_search(request.GET.get('prefix', ''), request.GET.get('page', 1))


@endpoint(public=True)
def leaderboard(request):
    return profiles.leaderboard(request.GET.get('page', 1))


@endpoint(public=True)
def public_profile(request, username):
    return profiles.get_profile(username)


@endpoint(public=True)
def profile_collection(request, username):
    return profiles.public_collection(username, request.GET.get('page', 1))


@endpoint(public=True)
def profile_deck(request, username):
    return profiles.public_deck(username)


@endpoint(public=True)
def profile_battles(request, username):
    return profiles.battle_history(username, request.GET.get('page', 1))


@endpoint(public=True)
def public_battle(request, match_id):
    return profiles.public_battle(match_id)


@endpoint(public=True)
def profile_transfers(request, username):
    return services.public_transfer_history(username, page=request.GET.get('page', 1))


@endpoint(('POST', 'DELETE'), multipart=True)
def profile_image(request, kind):
    kind = 'fort' if kind == 'fort-image' else kind
    if request.method == 'DELETE':
        return profiles.delete_image(request.player, kind)
    return profiles.save_image(request.player, kind, request.FILES['file'])


@endpoint(('GET', 'HEAD'), public=True)
def player_media(request, player_id, kind, version):
    return profiles.media_response(player_id, kind, version, request)


@endpoint(public=True)
def card_catalog(request):
    edition_id = request.GET.get('edition_id')
    if edition_id is not None:
        campaign.get_edition(edition_id)
    cards = catalog.serialize_catalog()
    if edition_id is not None:
        cards = [card for card in cards if card['edition_id'] == edition_id]
    player = Player.objects.filter(user=request.user).first() if request.user.is_authenticated else None
    return {'cards': cards, 'settings': services.rules(), 'editions': campaign.editions_json(player)}


@endpoint(public=True)
def edition_catalog(request):
    player = Player.objects.filter(user=request.user).first() if request.user.is_authenticated else None
    return {'editions': campaign.editions_json(player), 'settings': services.rules()}


@endpoint()
def chapter_campaign(request):
    return campaign.campaign_json(request.player)


@endpoint(('POST',))
def chapter_start(request, edition_id, stage_number):
    if request.data:
        raise services.GameError('Chapter battles use your saved deck. No additional fields are needed.')
    return services.start_match(request.player, edition_id, int(stage_number))


@endpoint()
def collection(request):
    return {**services.deck_json(request.player), 'cards': services.collection(request.player)}


@endpoint(('GET', 'PUT'))
def deck(request):
    if request.method == 'PUT':
        ids = services.save_deck(request.player, request.data.get('card_ids'))
        return {'card_ids': ids, 'deck_refill': None}
    return services.deck_json(request.player)


@endpoint(('POST',))
def packs(request):
    return services.buy_pack(request.player, request.data.get('edition_id', editions.FOUNDING_EDITION))


@endpoint(('GET', 'POST'))
def listings(request):
    if request.method == 'POST':
        return services.list_card(request.player, request.data.get('card_id'), request.data.get('price'))
    records = (
        Listing.objects.filter(status='active', card__definition_id__in=catalog.CARD_DEFINITIONS)
        .select_related('card', 'seller__user')
        .order_by('-created_at')[:200]
    )
    owned_editions = campaign.crest_ids(request.player)
    return {'listings': [services.listing_json(listing, request.player, owned_editions) for listing in records]}


@endpoint(('POST',))
def listing_buy(request, listing_id):
    return services.buy_listing(request.player, listing_id)


@endpoint(('POST',))
def listing_cancel(request, listing_id):
    return services.cancel_listing(request.player, listing_id)


@endpoint(('GET', 'POST'))
def matches(request):
    if request.method == 'GET':
        return {
            'matches': [
                {
                    'id': str(match.id),
                    'status': match.status,
                    'winner': match.state.get('winner'),
                    'round': match.state.get('round'),
                    'created_at': match.created_at.isoformat(),
                    'finished_at': match.finished_at.isoformat() if match.finished_at else None,
                    'chapter_id': match.chapter_id or None,
                    'stage_number': match.stage_number,
                }
                for match in Match.objects.filter(player=request.player).order_by('-created_at')[:30]
            ]
        }
    return services.start_match(request.player)


@endpoint()
def match_current(request):
    return services.get_match(request.player) or {'match': None}


@endpoint()
def match_detail(request, match_id):
    return services.get_match(request.player, match_id)


@endpoint(('POST',))
def match_plan(request, match_id):
    return services.submit_plan(request.player, match_id, request.data)


@endpoint(('POST',))
def match_draft(request, match_id):
    return services.submit_plan(request.player, match_id, request.data, draft=True)


@endpoint(('POST',))
def match_concede(request, match_id):
    return services.concede_match(request.player, match_id)


@endpoint()
def wallet(request):
    return services.wallet(request.player)


@endpoint(('POST',))
def wallet_transfer(request):
    return services.transfer_coins(
        request.player,
        request.data.get('recipient'),
        request.data.get('amount'),
        request.data.get('request_id'),
        recipient_username=request.data.get('recipient_username'),
    )


@endpoint(('POST',))
def admin_grant(request):
    if not request.user.is_staff or not request.user.has_perm('hearthfront.change_player'):
        raise services.GameError('A staff account with player management permission is required.', 403)
    return services.grant_coins(
        request.data.get('username'),
        request.data.get('amount'),
        actor=request.user,
        reason=request.data.get('reason', 'Manual admin grant'),
    )

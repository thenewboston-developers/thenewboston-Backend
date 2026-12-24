"""Public game coin transfers, restricted to existing Hearthfront players."""

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Q

from .models import GameTransfer, Player


def _validate_username(username):
    from .services import GameError

    if not isinstance(username, str) or not 1 <= len(username) <= 150:
        raise GameError('Username must contain 1 to 150 characters.')
    try:
        username.encode('utf-8')
        get_user_model()._meta.get_field('username').run_validators(username)
    except (ValidationError, UnicodeEncodeError):
        raise GameError('Username contains invalid characters.')


def resolve_recipient(recipient, recipient_username):
    from .services import GameError

    if recipient is not None and recipient_username is not None:
        raise GameError('Provide a recipient username or Hearthfront wallet ID, not both.')
    if recipient_username is not None:
        _validate_username(recipient_username)
        # Search suggestions supply the canonical username. No fuzzy or
        # case-insensitive fallback can select a different person's wallet.
        matches = list(
            Player.objects.filter(user__username=recipient_username).values_list('account_id', flat=True)[:2]
        )
        if not matches:
            raise GameError('Recipient player not found. Select an existing username.', 404)
        if len(matches) != 1:
            raise GameError('Recipient username is ambiguous. Use the Hearthfront wallet ID.', 409)
        return matches[0]
    if (
        not isinstance(recipient, str)
        or len(recipient) != 64
        or any(character not in '0123456789abcdefABCDEF' for character in recipient)
    ):
        raise GameError('Recipient must be a Hearthfront wallet ID (64 hexadecimal characters).')
    recipient = recipient.lower()
    if not Player.objects.filter(account_id=recipient).exists():
        raise GameError('Recipient player not found.', 404)
    return recipient


def public_transfer_history(username, page=1):
    from .profiles import image_urls, paginate, public_players
    from .services import GameError

    _validate_username(username)
    player = Player.objects.only('account_id').filter(user__username=username).first()
    if not player:
        raise GameError('Player not found.', 404)
    account_number = player.account_id
    blocks = GameTransfer.objects.filter(Q(sender_id=account_number) | Q(recipient_id=account_number), amount__gt=0)
    response = paginate(blocks, page=page)
    page_blocks = response['results']
    accounts = {block.recipient_id if block.sender_id == account_number else block.sender_id for block in page_blocks}
    identities = {
        counterpart.account_id: {
            'username': counterpart.user.username,
            'avatar_url': image_urls(counterpart)['avatar_url'],
            'account_number': counterpart.account_id,
        }
        for counterpart in public_players().filter(account_id__in=accounts).select_related('user')
    }
    results = []
    for block in page_blocks:
        sent = block.sender_id == account_number
        counterpart = block.recipient_id if sent else block.sender_id
        results.append(
            {
                'id': str(block.id),
                'direction': 'sent' if sent else 'received',
                'amount': block.amount,
                'fee': block.transaction_fee,
                'created_at': block.created_at.isoformat(),
                'counterparty': identities.get(
                    counterpart,
                    {'username': None, 'avatar_url': None, 'account_number': counterpart},
                ),
            }
        )
    response['results'] = results
    return response

"""The actions waiting for a member on the chats homepage."""

from django.utils import timezone

from thenewboston.game_hub.hub import game_updates

from .replies import reply_updates

PAGE_SIZE = 12
PRIORITY = {'turn': 0, 'rematch': 1, 'invite': 2}


def whats_new(user, offset):
    # A player waiting on us comes first. Unread conversations come before unfinished solo games.
    games = game_updates(user, timezone.now())
    games.sort(key=lambda row: (row['updated_at'], row['game'], row['id']), reverse=True)
    multiplayer = [row for row in games if row['mode'] == 'human']
    multiplayer.sort(key=lambda row: PRIORITY[row['kind']])
    solo = [row for row in games if row['mode'] == 'computer']

    # Only load comment previews for the portion of this page that reaches the inbox.
    results = multiplayer[offset : offset + PAGE_SIZE]
    reply_offset = max(0, offset - len(multiplayer))
    count, replies = reply_updates(user, PAGE_SIZE - len(results), offset=reply_offset)
    results.extend(replies)
    solo_offset = max(0, reply_offset - count)
    results.extend(solo[solo_offset : solo_offset + PAGE_SIZE - len(results)])
    return {'count': len(games) + count, 'results': results}

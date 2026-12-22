import unicodedata

from ..constants import MAX_REACTION_CODE_POINTS, MAX_REACTION_NAMES
from ..models import PostReaction

KEYCAP = '\u20e3'
KEYCAP_BASES = frozenset('0123456789#*')
# Characters that only change or connect the ones next to them: the joiner of family and profession emojis, the
# selector that asks for the emoji look, and the tags that spell out the region of a flag
JOINERS = frozenset(('\u200d', '\ufe0f', KEYCAP)) | {chr(code) for code in range(0xE0020, 0xE0080)}
# Punctuation that has an emoji look: the double exclamation mark, the exclamation question mark, the wavy dash and
# the part alternation mark
PUNCTUATION = frozenset('\u203c\u2049\u3030\u303d')
SYMBOL_CATEGORIES = frozenset(('Sk', 'Sm', 'So'))


def _is_symbol(character):
    if character in ('\u00a9', '\u00ae') or character in PUNCTUATION:
        return True

    # Everything below this is text: letters, digits and the symbols of a keyboard
    return ord(character) >= 0x2000 and unicodedata.category(character) in SYMBOL_CATEGORIES


def is_emoji(value):
    """
    Whether the text is one emoji, as far as that can be told without the list of every emoji there is: it is short,
    made of pictographs and what joins them, and has no letters, digits or spaces in it.
    """
    if not isinstance(value, str) or not 0 < len(value) <= MAX_REACTION_CODE_POINTS:
        return False

    if value[0] in KEYCAP_BASES:
        return value in (f'{value[0]}{KEYCAP}', f'{value[0]}\ufe0f{KEYCAP}')

    return any(map(_is_symbol, value)) and all(_is_symbol(character) or character in JOINERS for character in value)


def get_post_reactions(post):
    """
    The reactions of a post, one entry per emoji in the order the emojis were first used. Who reacted is for everyone
    to see, like who liked a post, so the same entries go to every viewer: each of them finds out from `user_ids`
    whether an emoji is one of their own.
    """
    prefetched = getattr(post, '_prefetched_objects_cache', {}).get('reactions')
    reactions = prefetched if prefetched is not None else get_reaction_read_queryset().filter(post=post)
    return group_reactions(reactions)


def group_reactions(reactions):
    """The same emoji counts, names and selection data for posts in every channel."""
    groups = {}

    for reaction in reactions:
        group = groups.setdefault(
            reaction.emoji, {'emoji': reaction.emoji, 'count': 0, 'user_ids': [], 'usernames': []}
        )
        group['count'] += 1
        group['user_ids'].append(reaction.user_id)

        if len(group['usernames']) < MAX_REACTION_NAMES:
            group['usernames'].append(reaction.user.username)

    return list(groups.values())


def get_reaction_read_queryset():
    # Only the name of each user is shown, so their other columns stay where they are
    return PostReaction.objects.select_related('user').only('emoji', 'post_id', 'user_id', 'user__username')

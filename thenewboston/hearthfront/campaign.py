"""Crest eligibility, edition browsing, and transactional chapter progression."""

import random

from . import catalog, editions
from .models import ChapterProgress, Match, PlayerCrest


def get_edition(edition_id):
    from .services import GameError

    if not isinstance(edition_id, str) or edition_id not in editions.EDITIONS:
        raise GameError('Choose a valid edition.')
    return editions.EDITIONS[edition_id]


def crest_ids(player):
    if player is None:
        return set()
    owned = set(player.crests.values_list('edition_id', flat=True))
    if editions.FOUNDING_EDITION not in owned:
        # A signup handled by the previous release can race the data migration.
        # The founding crest is unconditional; other crests always require wins.
        PlayerCrest.objects.get_or_create(
            player=player, edition_id=editions.FOUNDING_EDITION, defaults={'source': 'welcome'}
        )
        owned.add(editions.FOUNDING_EDITION)
    return owned


def crests_json(player):
    crest_ids(player)
    return [
        {
            'edition_id': crest.edition_id,
            'name': editions.EDITIONS[crest.edition_id]['crest_name'],
            'earned_at': crest.earned_at.isoformat(),
            'image_url': editions.edition_metadata(crest.edition_id)['crest_image_url'],
        }
        for crest in player.crests.order_by('earned_at', 'id')
        if crest.edition_id in editions.EDITIONS
    ]


def lock_message(edition_id):
    edition = get_edition(edition_id)
    return (
        f'Complete all five stages of {edition["chapter_name"]} to earn the {edition["crest_name"]} '
        f'and own {edition["name"]} cards.'
    )


def require_crest(player, edition_id):
    from .services import GameError

    get_edition(edition_id)
    if edition_id not in crest_ids(player):
        message = (
            lock_message(edition_id)
            if edition_id != editions.FOUNDING_EDITION
            else ('Your account needs its Old Boston Crest. Please contact support.')
        )
        raise GameError(message, 403)


def editions_json(player=None):
    owned = crest_ids(player)
    return [
        {
            **editions.edition_metadata(edition_id),
            'card_count': len(catalog.edition_definition_ids(edition_id)),
            'owned': edition_id in owned,
            'can_buy_packs': edition_id in owned,
            'unlock_message': None
            if edition_id in owned
            else ('Sign in to collect cards and earn crests.' if not player else lock_message(edition_id)),
        }
        for edition_id in editions.EDITIONS
    ]


def stage_definition_ids(edition_id, stage_number):
    """A stable, inspectable lineup with a playable curve at every stage."""
    characters = [catalog.CARD_DEFINITIONS[value] for value in catalog.edition_character_ids(edition_id)]
    selected = []
    for rarity, count in editions.STAGE_DECKS[stage_number - 1].items():
        candidates = sorted(
            (card for card in characters if card['rarity'] == rarity),
            key=lambda card: (card['play_cost'], card['definition_id']),
        )
        selected.extend(card['definition_id'] for card in candidates[:count])
    selected.extend(catalog.edition_item_ids(edition_id))
    if len(selected) != catalog.DECK_SIZE // catalog.MAX_COPIES:
        raise ValueError('Each chapter requires nine characters and three edition items per stage.')
    return selected


def opponent_cards(edition_id, stage_number, rng=None):
    rng = rng or random.Random()
    return [
        catalog.make_card(
            definition_id,
            card_id=f'ai-{rng.getrandbits(96):024x}',
            level=editions.STAGE_LEVELS[stage_number - 1],
        )
        for definition_id in stage_definition_ids(edition_id, stage_number)
        for _ in range(catalog.MAX_COPIES)
    ]


def progress_json(player, edition_id):
    completed = (
        ChapterProgress.objects.filter(player=player, edition_id=edition_id)
        .values_list('completed_stages', flat=True)
        .first()
        or 0
    )
    return {
        'completed_stages': completed,
        'next_stage': completed + 1 if completed < editions.STAGE_COUNT else None,
        'completed': completed == editions.STAGE_COUNT,
    }


def campaign_json(player):
    owned = crest_ids(player)
    progress = dict(player.chapter_progress.values_list('edition_id', 'completed_stages'))
    chapters = []
    for edition_id, definition in editions.EDITIONS.items():
        if not definition['chapter_name']:
            continue
        completed = progress.get(edition_id, 0)
        unlocked = definition['required_crest_id'] in owned
        chapters.append(
            {
                **editions.edition_metadata(edition_id),
                'edition_id': edition_id,
                'name': definition['chapter_name'],
                'edition_name': definition['name'],
                'unlocked': unlocked,
                'completed': completed == editions.STAGE_COUNT,
                'completed_stages': completed,
                'next_stage': completed + 1 if completed < editions.STAGE_COUNT else None,
                'stages': [
                    {
                        **stage,
                        'completed': stage['number'] <= completed,
                        'unlocked': unlocked and stage['number'] <= completed + 1,
                        'opponent_preview_ids': stage_definition_ids(edition_id, stage['number']),
                    }
                    for stage in editions.chapter_stages(edition_id)
                ],
            }
        )
    active = Match.objects.filter(player=player, status='active').first()
    return {
        'chapters': chapters,
        'crests': crests_json(player),
        'active_match_id': str(active.id) if active else None,
        'active_match': {
            'id': str(active.id),
            'chapter_id': active.chapter_id or None,
            'stage_number': active.stage_number,
        }
        if active
        else None,
    }


def validate_stage(player, edition_id, stage_number):
    from .services import GameError

    definition = get_edition(edition_id)
    if not definition['chapter_name']:
        raise GameError('Old Boston is already unlocked. Begin with The Oddwick Parade.')
    if type(stage_number) is not int or not 1 <= stage_number <= editions.STAGE_COUNT:
        raise GameError('Choose a stage between 1 and 5.')
    required = definition['required_crest_id']
    if required not in crest_ids(player):
        raise GameError(f'Earn the {editions.EDITIONS[required]["crest_name"]} to begin this chapter.', 403)
    progress = progress_json(player, edition_id)
    if stage_number > progress['completed_stages'] + 1:
        raise GameError('Complete the previous stage before beginning this one.', 403)


def next_stage_json(match):
    """The stage a finished chapter victory can continue to, including the next chapter."""
    if not match.chapter_id or match.status != 'finished' or match.state.get('winner') != 'player':
        return None
    edition_id, number = match.chapter_id, match.stage_number + 1
    if number > editions.STAGE_COUNT:
        # This chapter's crest opens the next chapter's first stage.
        edition_id = next(
            (key for key, value in editions.EDITIONS.items() if value['required_crest_id'] == match.chapter_id),
            None,
        )
        if edition_id is None or match.chapter_id not in crest_ids(match.player):
            return None
        number = 1
    stage = editions.chapter_stages(edition_id)[number - 1]
    return {
        'edition_id': edition_id,
        'chapter_name': editions.EDITIONS[edition_id]['chapter_name'],
        'stage_number': number,
        'stage_name': stage['name'],
        'opponent_name': stage['opponent_name'],
        'is_boss': stage['is_boss'],
        'new_chapter': edition_id != match.chapter_id,
    }


def chapter_path_json(match):
    """Compact stage track for the victory celebration."""
    progress = progress_json(match.player, match.chapter_id)
    return [
        {
            'number': stage['number'],
            'name': stage['name'],
            'is_boss': stage['is_boss'],
            'completed': stage['number'] <= progress['completed_stages'],
        }
        for stage in editions.chapter_stages(match.chapter_id)
    ]


def record_victory(match):
    """Called under the match's player lock; a completion grants only one crest."""
    if not match.chapter_id or match.state.get('winner') != 'player':
        return
    progress, _ = ChapterProgress.objects.select_for_update().get_or_create(
        player=match.player,
        edition_id=match.chapter_id,
    )
    first_clear = match.stage_number == progress.completed_stages + 1
    if first_clear:
        progress.completed_stages = match.stage_number
        progress.save(update_fields=['completed_stages', 'updated_at'])
    match.state['_stage_cleared'] = {
        'edition_id': match.chapter_id,
        'stage_number': match.stage_number,
        'first_clear': first_clear,
        'boss': match.stage_number == editions.STAGE_COUNT,
    }
    if progress.completed_stages == editions.STAGE_COUNT:
        crest, created = PlayerCrest.objects.get_or_create(player=match.player, edition_id=match.chapter_id)
        if created:
            match.state['_crest_earned'] = {
                'edition_id': crest.edition_id,
                'name': editions.EDITIONS[crest.edition_id]['crest_name'],
            }

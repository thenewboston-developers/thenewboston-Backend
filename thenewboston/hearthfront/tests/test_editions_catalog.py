"""Edition boundaries preserve the founding set and avoid rarity power creep."""

from collections import Counter

import pytest

from thenewboston.hearthfront import catalog, editions


@pytest.mark.parametrize('edition', catalog.EDITION_IDS)
def test_each_edition_keeps_a_complete_disjoint_32_card_pack_pool(edition):
    ids = catalog.edition_definition_ids(edition)
    size = 40 if edition == 'hearthlands' else 32
    assert len(ids) == size and len(set(ids)) == size
    assert len(catalog.pack_definition_ids(edition)) == 32
    assert len(catalog.edition_character_ids(edition)) == 29
    assert len(catalog.edition_item_ids(edition)) == (11 if edition == 'hearthlands' else 3)
    for slug in ids:
        assert catalog.edition_id(slug) == edition
        assert catalog.make_card(slug)['edition_id'] == edition
    items = [catalog.CARD_DEFINITIONS[slug] for slug in catalog.edition_item_ids(edition, include_craft_only=False)]
    assert {(card['item_type'], card['play_cost'], card['amount']) for card in items} == {
        ('heal', 1, 3),
        ('boost', 1, 2),
        ('shield', 1, 3),
    }
    assert not set(ids) & set(catalog._RETIRED_DEFINITIONS)


def test_new_editions_keep_the_same_rarity_energy_and_combat_budgets():
    def budgets(edition):
        keys = ('rarity', 'play_cost', 'attack_cost', 'base_attack', 'base_health', 'ability')
        return Counter(
            tuple(catalog.CARD_DEFINITIONS[slug][key] for key in keys)
            for slug in catalog.edition_character_ids(edition)
        )

    founding = budgets('hearthlands')
    for edition in catalog.EDITION_IDS[1:]:
        assert budgets(edition) == founding
        elements = Counter(catalog.CARD_DEFINITIONS[slug]['element'] for slug in catalog.edition_character_ids(edition))
        assert set(elements) == {'fire', 'water', 'nature', 'lightning'}
        assert min(elements.values()) >= 5


def test_founder_starters_and_retired_copies_remain_founder_only():
    assert {card['edition_id'] for card in catalog.starter_cards()} == {'hearthlands'}
    assert catalog.edition_id('kevin') == 'hearthlands'
    assert catalog.make_card('kevin')['base_attack'] == 6
    assert len(catalog.CARD_DEFINITIONS) == 136
    assert len(catalog.CHARACTER_IDS) == 116 and len(catalog.ITEM_IDS) == 20
    assert len({card['name'] for card in catalog.CARD_DEFINITIONS.values()}) == 136


def test_required_oddwick_characters_are_public_and_collectible():
    for slug, name in {
        'harry-the-hot-dog': 'Harry the Hot Dog',
        'meatball-jones': 'Meatball Jones',
        'dinky-the-donut': 'Dinky the Donut',
        'cheese-face': 'Cheese Face',
    }.items():
        assert catalog.CARD_DEFINITIONS[slug]['name'] == name
        assert catalog.edition_id(slug) == 'oddwick'
        assert catalog.make_card(slug)['starter'] is False


def test_invalid_edition_does_not_fall_back_to_unrestricted_pool():
    with pytest.raises(ValueError, match='Unknown edition'):
        catalog.edition_definition_ids('missing')
    with pytest.raises(KeyError):
        catalog.edition_id('missing')


def test_public_edition_art_urls_use_the_frontend_game_asset_namespace():
    for edition_id in editions.EDITIONS:
        metadata = editions.edition_metadata(edition_id)
        image = 'world/woodland-keep-hero.png' if edition_id == 'hearthlands' else f'editions/{edition_id}-hero.webp'
        assert metadata['image_url'] == f'/static/hearthfront/images/{image}'
        assert metadata['crest_image_url'] == f'/static/hearthfront/images/crests/{edition_id}.svg'

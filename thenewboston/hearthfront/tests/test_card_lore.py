"""Lore remains display-only, including when reading historical battles."""

from copy import deepcopy

from thenewboston.hearthfront import catalog


def test_every_public_card_has_its_own_lore_separate_from_mechanics():
    cards = catalog.serialize_catalog()
    lore = [card['description'] for card in cards]
    assert all(description.strip() for description in lore)
    assert len(set(lore)) == len(cards)
    for description in lore:
        assert 'restores 2 health' not in description
        assert 'Attack this' not in description
        assert 'damage this round' not in description
        assert 'whenever a character dies' not in description


def test_old_battle_cards_receive_lore_without_changing_combat_or_saved_data():
    original = {
        'hand': [catalog.make_card('healing-potion', card_id='old-potion')],
        'lanes': [catalog.make_card('linda-the-lich', card_id='old-linda', health=2, xp=15)],
        'log': [{'type': 'ability', 'message': 'Linda the Lich gains 2 Attack for this match.'}],
    }
    original['hand'][0]['description'] = 'Restore 3 health during this battle.'
    original['lanes'][0]['description'] = 'Gains 1 Attack whenever a character dies while on the board.'
    original['lanes'][0]['match_attack_bonus'] = 2
    saved = deepcopy(original)

    result = catalog.normalize_display_names(original)

    assert original == saved
    for group in ('hand', 'lanes'):
        before, after = original[group][0], result[group][0]
        assert after['description'] == catalog.CARD_DEFINITIONS[before['definition_id']]['description']
        assert after['description'] != before['description']
        assert {key: value for key, value in after.items() if key != 'description'} == {
            key: value for key, value in before.items() if key != 'description'
        }
    assert result['log'] == original['log']

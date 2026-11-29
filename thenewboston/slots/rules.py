"""Slots rules. Preserve every installed version's mappings for replaying historical fairness receipts."""

from itertools import permutations

from thenewboston.casino.contracts import GameRules

SLOT_WEIGHTS = ((0, 5885), (1, 1600), (2, 2000), (5, 400), (10, 100), (50, 10), (100, 5))
SLOT_SYMBOLS = {
    0: ['cherry', 'lemon', 'bar'],
    1: ['cherry'] * 3,
    2: ['lemon'] * 3,
    5: ['bell'] * 3,
    10: ['bar'] * 3,
    50: ['diamond'] * 3,
    100: ['seven'] * 3,
}
SLOT_REEL_SYMBOLS = ('cherry', 'lemon', 'bell', 'bar', 'diamond', 'seven')
# Every ordered line of three different symbols, in itertools.permutations order (120 lines).
SLOT_LOSING_LINES = tuple(list(line) for line in permutations(SLOT_REEL_SYMBOLS, 3))


class SlotsRules(GameRules):
    def normalize_selection(self, selection):
        if selection not in (None, {}):
            raise ValueError('Slots does not accept a selection.')
        return {}

    def multiplier(self, selection):
        return self.max_multiplier

    def outcome(self, random, selection):
        draw = random.below(10000)
        cursor = 0
        for multiplier, weight in SLOT_WEIGHTS:
            cursor += weight
            if draw < cursor:
                return {'draw': draw, 'multiplier': multiplier, 'symbols': SLOT_SYMBOLS[multiplier]}
        raise AssertionError('Invalid slot probability table')

    def catalog_data(self, maximum_bet):
        return {
            'payout_table': [
                {'multiplier': multiplier, 'probability': weight / 10000} for multiplier, weight in SLOT_WEIGHTS
            ]
        }

    def verify(self):
        if sum(weight for _, weight in SLOT_WEIGHTS) != 10000:
            raise ValueError('Slot probabilities do not sum to 100%.')
        if sum(multiplier * weight for multiplier, weight in SLOT_WEIGHTS) != 9600:
            raise ValueError('Slot RTP is not 96%.')
        if max(multiplier for multiplier, _ in SLOT_WEIGHTS) != 100 or self.max_multiplier != 100:
            raise ValueError('Slot maximum payout is not 100x.')


SLOTS_V1 = SlotsRules(
    game='slots', version=1, name='Slots', max_multiplier=100, house_edge=0.04, catalog_multiplier=100
)


class VariedLossSlotsRules(SlotsRules):
    """Version 2: the draws and payouts of version 1; a losing draw shows a line of three different symbols."""

    def outcome(self, random, selection):
        result = super().outcome(random, selection)
        if result['multiplier'] == 0:
            # Display only: the draw has already decided the loss, so the line can never change a payout.
            result = {**result, 'symbols': list(SLOT_LOSING_LINES[result['draw'] % len(SLOT_LOSING_LINES)])}
        return result

    def verify(self):
        super().verify()
        if len({tuple(line) for line in SLOT_LOSING_LINES}) != 120 or any(
            len(set(line)) != 3 for line in SLOT_LOSING_LINES
        ):
            raise ValueError('Losing slot lines must be 120 distinct lines of three different symbols.')


SLOTS_V2 = VariedLossSlotsRules(
    game='slots', version=2, name='Slots', max_multiplier=100, house_edge=0.04, catalog_multiplier=100
)


# Version 3 has its own outcome scale and symbols. Historical versions above remain unchanged.
SLOT_V3_WEIGHTS = (
    (0, 68055),
    (1, 14000),
    (2, 12000),
    (5, 4000),
    (10, 1500),
    (25, 300),
    (50, 100),
    (100, 30),
    (250, 10),
    (1000, 5),
)
SLOT_V3_REEL_SYMBOLS = ('cherry', 'lemon', 'bell', 'bar', 'star', 'diamond', 'seven', 'crown', 'gold_seven')
SLOT_V3_SYMBOLS = {
    multiplier: [symbol] * 3 for (multiplier, _), symbol in zip(SLOT_V3_WEIGHTS[1:], SLOT_V3_REEL_SYMBOLS, strict=True)
}
SLOT_V3_LOSING_LINES = tuple(list(line) for line in permutations(SLOT_V3_REEL_SYMBOLS, 3))


class JackpotSlotsRules(SlotsRules):
    """Version 3: 96% RTP, with a 1,000x prize on five of 100,000 equally likely draws."""

    def outcome(self, random, selection):
        draw = random.below(100000)
        cursor = 0
        for multiplier, weight in SLOT_V3_WEIGHTS:
            cursor += weight
            if draw < cursor:
                symbols = (
                    SLOT_V3_SYMBOLS[multiplier]
                    if multiplier
                    else SLOT_V3_LOSING_LINES[draw % len(SLOT_V3_LOSING_LINES)]
                )
                return {'draw': draw, 'multiplier': multiplier, 'symbols': list(symbols)}
        raise AssertionError('Invalid slot probability table')

    def catalog_data(self, maximum_bet):
        return {
            'payout_table': [
                {'multiplier': multiplier, 'probability': weight / 100000} for multiplier, weight in SLOT_V3_WEIGHTS
            ]
        }

    def verify(self):
        if sum(weight for _, weight in SLOT_V3_WEIGHTS) != 100000:
            raise ValueError('Slot probabilities do not sum to 100%.')
        if sum(multiplier * weight for multiplier, weight in SLOT_V3_WEIGHTS) != 96000 or self.house_edge != 0.04:
            raise ValueError('Slot RTP is not 96%.')
        if max(multiplier for multiplier, _ in SLOT_V3_WEIGHTS) != 1000 or (
            self.max_multiplier != 1000 or self.catalog_multiplier != 1000
        ):
            raise ValueError('Slot maximum payout is not 1000x.')
        if len({tuple(line) for line in SLOT_V3_LOSING_LINES}) != 504 or any(
            len(set(line)) != 3 for line in SLOT_V3_LOSING_LINES
        ):
            raise ValueError('Losing slot lines must be 504 distinct lines of three different symbols.')


SLOTS_V3 = JackpotSlotsRules(
    game='slots', version=3, name='Slots', max_multiplier=1000, house_edge=0.04, catalog_multiplier=1000
)

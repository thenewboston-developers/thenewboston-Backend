"""Lumen Switchback. Preserve this path mapping and payout table for historical receipts."""

from math import comb

from thenewboston.casino.contracts import GameRules

PLINKO_ROWS = 12
PLINKO_PATHS = 2**PLINKO_ROWS
PLINKO_MULTIPLIERS = (50, 18, 8, 3, 1, 0, 0, 0, 1, 3, 8, 18, 50)
PLINKO_RETURN = 3898


class PlinkoRules(GameRules):
    def normalize_selection(self, selection):
        if selection is not None and (not isinstance(selection, dict) or selection):
            raise ValueError('Lumen Switchback does not accept a selection.')
        return {}

    def multiplier(self, selection):
        return self.max_multiplier

    def outcome(self, random, selection):
        # A uniform 12-bit integer represents twelve independent, equally likely clockwise or counterclockwise turns.
        draw = random.below(PLINKO_PATHS)
        path = [(draw >> shift) & 1 for shift in reversed(range(PLINKO_ROWS))]
        slot = sum(path)
        return {'draw': draw, 'path': path, 'slot': slot, 'multiplier': PLINKO_MULTIPLIERS[slot]}

    def catalog_data(self, maximum_bet):
        return {
            'rows': PLINKO_ROWS,
            'payout_table': [
                {'slot': slot, 'multiplier': multiplier, 'probability': comb(PLINKO_ROWS, slot) / PLINKO_PATHS}
                for slot, multiplier in enumerate(PLINKO_MULTIPLIERS)
            ],
        }

    def verify(self):
        if PLINKO_ROWS != 12 or len(PLINKO_MULTIPLIERS) != PLINKO_ROWS + 1:
            raise ValueError('Lumen Switchback must have twelve turns and thirteen exits.')
        if PLINKO_MULTIPLIERS != PLINKO_MULTIPLIERS[::-1] or any(
            type(multiplier) is not int or multiplier < 0 for multiplier in PLINKO_MULTIPLIERS
        ):
            raise ValueError('Lumen Switchback payouts must be symmetric nonnegative whole-number multipliers.')
        weights = [comb(PLINKO_ROWS, slot) for slot in range(PLINKO_ROWS + 1)]
        if (
            sum(weights) != PLINKO_PATHS
            or sum(multiplier * weight for multiplier, weight in zip(PLINKO_MULTIPLIERS, weights, strict=True))
            != PLINKO_RETURN
        ):
            raise ValueError('Lumen Switchback RTP must be 3898/4096.')
        if max(PLINKO_MULTIPLIERS) != 50 or self.max_multiplier != 50 or self.catalog_multiplier != 50:
            raise ValueError('Lumen Switchback maximum payout must be 50x.')
        if self.house_edge != 1 - PLINKO_RETURN / PLINKO_PATHS:
            raise ValueError('Lumen Switchback house edge does not match its payout table.')


PLINKO_V1 = PlinkoRules(
    game='plinko',
    version=1,
    name='Lumen Switchback',
    max_multiplier=50,
    house_edge=1 - PLINKO_RETURN / PLINKO_PATHS,
    catalog_multiplier=50,
)


# Payouts are stored as integer fifths so a 0.2x exit never rounds or uses float money arithmetic.
PLINKO_V2_ROWS = 16
PLINKO_V2_PATHS = 2**PLINKO_V2_ROWS
PLINKO_V2_BET_INCREMENT = 5
PLINKO_V2_PAYOUT_FIFTHS = (5000, 650, 130, 45, 20, 10, 1, 1, 1, 1, 1, 10, 20, 45, 130, 650, 5000)
PLINKO_V2_MULTIPLIERS = tuple(
    numerator // 5 if numerator % 5 == 0 else numerator / 5 for numerator in PLINKO_V2_PAYOUT_FIFTHS
)
PLINKO_V2_RETURN_FIFTHS = 324326


class HighRiskPlinkoRules(PlinkoRules):
    """Version 2: sixteen unbiased turns, two 1,000x exits and exact whole-TNB partial returns."""

    def validate_amount(self, amount):
        if amount % PLINKO_V2_BET_INCREMENT:
            raise ValueError('Lumen Switchback wagers must be multiples of 5 TNB so 0.2x payouts remain whole TNB.')

    def minimum_bet(self, configured):
        return max(PLINKO_V2_BET_INCREMENT, (configured + 4) // PLINKO_V2_BET_INCREMENT * PLINKO_V2_BET_INCREMENT)

    def outcome(self, random, selection):
        draw = random.below(PLINKO_V2_PATHS)
        path = [(draw >> shift) & 1 for shift in reversed(range(PLINKO_V2_ROWS))]
        slot = sum(path)
        return {'draw': draw, 'path': path, 'slot': slot, 'multiplier': PLINKO_V2_MULTIPLIERS[slot]}

    def payout(self, amount, result):
        self.validate_amount(amount)
        return amount // PLINKO_V2_BET_INCREMENT * PLINKO_V2_PAYOUT_FIFTHS[result['slot']]

    def catalog_data(self, maximum_bet):
        return {
            'bet_increment': PLINKO_V2_BET_INCREMENT,
            'max_bet': maximum_bet(self.max_multiplier) // PLINKO_V2_BET_INCREMENT * PLINKO_V2_BET_INCREMENT,
            'rows': PLINKO_V2_ROWS,
            'payout_table': [
                {'slot': slot, 'multiplier': multiplier, 'probability': comb(PLINKO_V2_ROWS, slot) / PLINKO_V2_PATHS}
                for slot, multiplier in enumerate(PLINKO_V2_MULTIPLIERS)
            ],
        }

    def verify(self):
        if PLINKO_V2_ROWS != 16 or len(PLINKO_V2_PAYOUT_FIFTHS) != PLINKO_V2_ROWS + 1:
            raise ValueError('Lumen Switchback must have sixteen turns and seventeen exits.')
        if PLINKO_V2_PAYOUT_FIFTHS != PLINKO_V2_PAYOUT_FIFTHS[::-1] or any(
            type(numerator) is not int or numerator < 0 for numerator in PLINKO_V2_PAYOUT_FIFTHS
        ):
            raise ValueError('Lumen Switchback payouts must be symmetric nonnegative integer fifths.')
        weights = [comb(PLINKO_V2_ROWS, slot) for slot in range(PLINKO_V2_ROWS + 1)]
        if (
            sum(weights) != PLINKO_V2_PATHS
            or sum(numerator * weight for numerator, weight in zip(PLINKO_V2_PAYOUT_FIFTHS, weights, strict=True))
            != PLINKO_V2_RETURN_FIFTHS
        ):
            raise ValueError('Lumen Switchback RTP must be 162163/163840.')
        if max(PLINKO_V2_MULTIPLIERS) != 1000 or self.max_multiplier != 1000 or self.catalog_multiplier != 1000:
            raise ValueError('Lumen Switchback maximum payout must be 1000x.')
        if self.house_edge != 1 - PLINKO_V2_RETURN_FIFTHS / (PLINKO_V2_PATHS * PLINKO_V2_BET_INCREMENT):
            raise ValueError('Lumen Switchback house edge does not match its payout table.')


PLINKO_V2 = HighRiskPlinkoRules(
    game='plinko',
    version=2,
    name='Lumen Switchback',
    max_multiplier=1000,
    house_edge=1 - PLINKO_V2_RETURN_FIFTHS / (PLINKO_V2_PATHS * PLINKO_V2_BET_INCREMENT),
    catalog_multiplier=1000,
)

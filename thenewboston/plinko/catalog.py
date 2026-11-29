from thenewboston.casino.contracts import GameDefinition

from .rules import PLINKO_V1, PLINKO_V2

PLINKO = GameDefinition(
    game='plinko', rules=(PLINKO_V1, PLINKO_V2), default_version=2, default_min_bet=5, catalog_order=2
)

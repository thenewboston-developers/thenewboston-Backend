from thenewboston.casino.contracts import GameDefinition

from .rules import SLOTS_V1, SLOTS_V2, SLOTS_V3

SLOTS = GameDefinition(game='slots', rules=(SLOTS_V1, SLOTS_V2, SLOTS_V3), default_version=3, catalog_order=0)

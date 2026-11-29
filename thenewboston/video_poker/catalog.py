from thenewboston.casino.contracts import GameDefinition

from .rules import VIDEO_POKER_V1, VIDEO_POKER_V2

VIDEO_POKER = GameDefinition(
    game='video_poker', rules=(VIDEO_POKER_V1, VIDEO_POKER_V2), default_version=2, catalog_order=5
)

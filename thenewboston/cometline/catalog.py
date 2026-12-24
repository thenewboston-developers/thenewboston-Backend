"""The comets a member can fly, and the names new skies are given."""

import random

FIRST_COMET = 'first_light'
# Looks only: no comet flies any better than another. Prices are in TNB and go to the game reward fund, which pays for
# the coins everyone picks up. A comet that has been sold must stay in this list.
COMETS = {
    FIRST_COMET: {'name': 'First Light', 'price': 0},
    'ember': {'name': 'Ember', 'price': 100},
    'tidewater': {'name': 'Tidewater', 'price': 250},
    'petal': {'name': 'Petal', 'price': 500},
    'aurora': {'name': 'Aurora', 'price': 1000},
    'prism': {'name': 'Prism', 'price': 2500},
}

ADJECTIVES = (
    'Amber', 'Bashful', 'Borrowed', 'Brave', 'Clockwork', 'Copper', 'Curious', 'Dancing', 'Daring', 'Dreaming',
    'Drowsy', 'Electric', 'Faithful', 'Floating', 'Forgotten', 'Gentle', 'Giant', 'Glass', 'Hidden', 'Hopeful',
    'Humming', 'Ivory', 'Jolly', 'Laughing', 'Little', 'Lucky', 'Marble', 'Midnight', 'Paper', 'Patient', 'Quiet',
    'Restless', 'Sailing', 'Silver', 'Singing', 'Sleeping', 'Snowy', 'Stubborn', 'Tangled', 'Tiny', 'Velvet',
    'Wandering', 'Whispering', 'Wooden',
)  # fmt: skip
FIGURES = (
    'Accordion', 'Anchor', 'Badger', 'Balloon', 'Bicycle', 'Bridge', 'Candle', 'Carousel', 'Cartographer', 'Castle',
    'Compass', 'Crane', 'Dolphin', 'Dragonfly', 'Elephant', 'Falcon', 'Feather', 'Ferryman', 'Fox', 'Gardener',
    'Giraffe', 'Hammock', 'Harp', 'Hedgehog', 'Heron', 'Hummingbird', 'Juggler', 'Kettle', 'Key', 'Kite', 'Lantern',
    'Lighthouse', 'Lion', 'Lobster', 'Mammoth', 'Moth', 'Narwhal', 'Octopus', 'Otter', 'Owl', 'Peacock', 'Pelican',
    'Penguin', 'Piano', 'Rabbit', 'Raven', 'Sailboat', 'Seahorse', 'Snail', 'Stag', 'Swan', 'Teapot', 'Telescope',
    'Tortoise', 'Trumpet', 'Turtle', 'Umbrella', 'Violin', 'Whale', 'Windmill',
)  # fmt: skip


def name_a_sky(taken=()):
    """A constellation for the day to go by, such as The Paper Fox, that is not one of the names in `taken`."""
    while True:
        name = f'The {random.choice(ADJECTIVES)} {random.choice(FIGURES)}'
        if name not in taken:
            return name

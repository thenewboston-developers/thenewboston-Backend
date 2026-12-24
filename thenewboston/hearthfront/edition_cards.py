"""Edition rosters with sidegrade combat budgets and no new engine mechanics.

The numerical role budgets match Old Boston at each rarity. Element choices
change the matchups rather than making later chapters universally stronger.
"""

EDITION_ROLES = (
    (1, 1, 2, 3, 'common', None),
    (1, 1, 3, 1, 'common', None),
    (2, 1, 4, 2, 'common', None),
    (2, 1, 1, 6, 'common', 'rest_two'),
    (3, 1, 1, 9, 'common', None),
    (3, 1, 1, 8, 'common', None),
    (3, 1, 3, 5, 'common', None),
    (3, 2, 5, 3, 'uncommon', None),
    (3, 2, 4, 4, 'uncommon', None),
    (3, 2, 5, 3, 'uncommon', None),
    (4, 2, 5, 6, 'uncommon', None),
    (4, 2, 6, 4, 'rare', None),
    (5, 2, 3, 6, 'legendary', 'death_attack'),
    (7, 3, 7, 9, 'legendary', None),
    (2, 1, 2, 4, 'common', None),
    (4, 2, 4, 7, 'rare', None),
    (1, 1, 1, 5, 'common', None),
    (2, 1, 3, 3, 'common', None),
    (2, 1, 2, 5, 'common', None),
    (2, 1, 3, 3, 'common', None),
    (1, 1, 1, 4, 'common', None),
    (2, 1, 1, 7, 'common', None),
    (3, 1, 3, 5, 'uncommon', None),
    (4, 2, 5, 5, 'uncommon', None),
    (3, 2, 4, 4, 'uncommon', None),
    (2, 2, 5, 2, 'uncommon', None),
    (4, 2, 5, 5, 'rare', None),
    (4, 1, 3, 8, 'rare', None),
    (5, 2, 6, 5, 'rare', None),
)

EDITION_CHARACTERS = {
    'oddwick': (
        ('harry-the-hot-dog', 'Harry the Hot Dog', 'fire', 'Small mustache. Big condiment energy.'),
        ('meatball-jones', 'Meatball Jones', 'nature', 'Rolling with the punches.'),
        ('dinky-the-donut', 'Dinky the Donut', 'water', 'A hole lot of enthusiasm.'),
        ('cheese-face', 'Cheese Face', 'nature', 'Aged to perfection. In no particular hurry.'),
        ('uncle-umbrella', 'Uncle Umbrella', 'water', 'Open to constructive criticism.'),
        ('pudding-pete', 'Pudding Pete', 'fire', 'Has never held a firm opinion.'),
        ('barry-the-banana', 'Barry the Banana', 'lightning', 'Always splits before cleanup.'),
        ('velvet-vivienne', 'Velvet Vivienne', 'fire', 'The spotlight usually catches fire.'),
        ('professor-pickle', 'Professor Pickle', 'nature', 'His findings are in a pickle.'),
        ('pixel-penny', 'Pixel Penny', 'lightning', 'Corrects your grammar. Electrically.'),
        ('sir-sofa', 'Sir Sofa', 'water', 'Please take a seat. Somewhere else.'),
        ('madame-macaroni', 'Madame Macaroni', 'fire', 'Al dente. All business.'),
        (
            'the-marshmallow-marquis',
            'The Marshmallow Marquis',
            'lightning',
            'A velvet voice beneath a crown of sugar and ash.',
        ),
        ('king-casserole', 'King Casserole', 'fire', 'A family recipe for destruction.'),
        ('morris-the-mug', 'Morris the Mug', 'lightning', 'Running on lukewarm ambition.'),
        ('lady-lollipop', 'Lady Lollipop', 'nature', 'Sweetness is a tactical decision.'),
        ('bert-the-biscuit', 'Bert the Biscuit', 'fire', 'Crumbles under mild scrutiny.'),
        ('gloria-glitterbrain', 'Gloria Glitterbrain', 'water', 'Her dissertation has sprinkles.'),
        ('randy-the-radish', 'Randy the Radish', 'nature', 'Rooting for absolutely everyone.'),
        ('mildred-moonspoon', 'Mildred Moonspoon', 'lightning', 'A teaspoon short of a full moon.'),
        ('wobble-walter', 'Wobble Walter', 'water', 'Balance is somebody else’s problem.'),
        ('neil-the-napkin', 'Neil the Napkin', 'nature', 'Folds under pressure. Blocks anyway.'),
        ('tessa-teacup', 'Tessa Teacup', 'water', 'Spills only the important secrets.'),
        ('captain-croissant', 'Captain Croissant', 'fire', 'Flaky leadership. Crisp execution.'),
        ('dr-dottie-dumpling', 'Dr. Dottie Dumpling', 'lightning', 'Peer-reviewed. Lightly steamed.'),
        ('louie-the-lava-lamp', 'Louie the Lava Lamp', 'fire', 'Unlicensed mood lighting.'),
        ('count-crouton', 'Count Crouton', 'water', 'An unusually well-dressed square.'),
        ('duchess-doodle', 'Duchess Doodle', 'nature', 'The fine print has teeth.'),
        ('the-grand-flan', 'The Grand Flan', 'lightning', 'The wobble before the storm.'),
    ),
    'starfall': (
        ('blip-the-arrival', 'Blip the Arrival', 'water', 'Packed everything except directions.'),
        ('gloop-gardener', 'Gloop Gardener', 'nature', 'The plants are also his cousins.'),
        ('zippy-zog', 'Zippy Zog', 'lightning', 'Fast learner. Slow landings.'),
        ('moss-moonling', 'Moss Moonling', 'nature', 'Homesick for a very particular patch of moonlight.'),
        ('orb-the-tourist', 'Orb the Tourist', 'fire', 'Has photographed every wrong landmark.'),
        ('puddle-pilot', 'Puddle Pilot', 'water', 'The cockpit is technically a bowl.'),
        ('fizz-bix', 'Fizz Bix', 'lightning', 'Static is his second language.'),
        ('nova-nyx', 'Nova Nyx', 'fire', 'First contact. Last warning.'),
        ('kelp-from-kepler', 'Kelp from Kepler', 'nature', 'A branching career in exploration.'),
        ('dr-lyra-lens', 'Dr. Lyra Lens', 'lightning', 'Her hypothesis has antennae.'),
        ('crater-carl', 'Crater Carl', 'water', 'A rock-solid travel companion.'),
        ('vesper-voidseer', 'Vesper Voidseer', 'lightning', 'Already saw you coming. Eventually.'),
        (
            'the-nebula-nanny',
            'The Nebula Nanny',
            'nature',
            'Every wandering star knows her lullaby.',
        ),
        ('emperor-eclipse', 'Emperor Eclipse', 'fire', 'His shadow has diplomatic immunity.'),
        ('tilt-the-tinkerer', 'Tilt the Tinkerer', 'nature', 'Repairs nearly the right spaceship.'),
        ('admiral-azura', 'Admiral Azura', 'water', 'The tide extends beyond your planet.'),
        ('pebble-probe', 'Pebble Probe', 'fire', 'Landing gear sold separately.'),
        ('stella-spore', 'Stella Spore', 'nature', 'Collects samples. Loses the labels.'),
        ('wriggle-watt', 'Wriggle Watt', 'lightning', 'Excitable in every sense.'),
        ('bubbles-bellatrix', 'Bubbles Bellatrix', 'water', 'A promising theory. Very bubbly.'),
        ('sproutnik', 'Sproutnik', 'nature', 'A small step for shrubbery.'),
        ('flop-the-faraway', 'Flop the Faraway', 'water', 'Long journey. Short attention span.'),
        ('mira-meteor', 'Mira Meteor', 'fire', 'Makes quite an entrance.'),
        ('captain-quasar', 'Captain Quasar', 'lightning', 'The uniform is mostly magnetic.'),
        ('professor-parallax', 'Professor Parallax', 'water', 'Depends how you look at it.'),
        ('rubble-rover', 'Rubble Rover', 'fire', 'No roads. No permits. No problem.'),
        ('the-comet-corsair', 'The Comet Corsair', 'lightning', 'Steals hearts. Also satellites.'),
        ('matriarch-mycelia', 'Matriarch Mycelia', 'nature', 'The entire forest is listening.'),
        ('aster-the-infinite', 'Aster the Infinite', 'water', 'Several oceans deep in thought.'),
    ),
    'neon-nexus': (
        ('beep-the-intern', 'Beep the Intern', 'lightning', 'First day. Third reboot.'),
        ('compost-bot', 'Compost Bot', 'nature', 'Recycling everyone’s bad ideas.'),
        ('splash-cache', 'Splash Cache', 'water', 'Memory leaks. Actual leaks.'),
        ('patch-the-medic', 'Patch the Medic', 'nature', 'A gentle bedside manner. Occasional rebooting.'),
        ('toast-2000', 'Toast 2000', 'fire', 'A warm welcome. Slightly burnt.'),
        ('buffer-betty', 'Buffer Betty', 'water', 'One moment. Still one moment.'),
        ('cable-carl', 'Cable Carl', 'nature', 'Tied up in another meeting.'),
        ('ruby-runtime', 'Ruby Runtime', 'fire', 'Elegant code. Spectacular exits.'),
        ('fern-firmware', 'Fern Firmware', 'nature', 'A naturally branching intellect.'),
        ('ada-overclock', 'Ada Overclock', 'lightning', 'A brilliant mind. Six open terminals.'),
        ('bulkhead-bob', 'Bulkhead Bob', 'water', 'Emotionally and structurally supportive.'),
        ('oracle-omega', 'Oracle Omega', 'lightning', 'The future has a loading bar.'),
        (
            'mother-mainframe',
            'Mother Mainframe',
            'nature',
            'The city sleeps. Mother never closes a window.',
        ),
        ('the-singularity-smith', 'The Singularity Smith', 'fire', 'Forging tomorrow. Mind the sparks.'),
        ('ping-the-custodian', 'Ping the Custodian', 'water', 'Clears the cache. And the hallway.'),
        ('warden-verdant', 'Warden Verdant', 'nature', 'Root access denied.'),
        ('floppy-frank', 'Floppy Frank', 'lightning', 'Old hardware. New insecurities.'),
        ('dr-daisy-debug', 'Dr. Daisy Debug', 'nature', 'Finds bugs. Gives them names.'),
        ('cinder-sprocket', 'Cinder Sprocket', 'fire', 'Still learning what not to touch.'),
        ('vera-variables', 'Vera Variables', 'water', 'Everything is under consideration.'),
        ('sprig-processor', 'Sprig Processor', 'nature', 'Low power. High hopes.'),
        ('wally-wifi', 'Wally Wi-Fi', 'lightning', 'Strong signal. Weak social skills.'),
        ('celeste-chrome', 'Celeste Chrome', 'water', 'Impeccable finish. Unfinished business.'),
        ('captain-kernel', 'Captain Kernel', 'fire', 'Runs a very tight process.'),
        ('quantum-quinn', 'Quantum Quinn', 'lightning', 'Both answers. Somehow neither.'),
        ('rocket-rivet', 'Rocket Rivet', 'fire', 'Certified for enthusiasm only.'),
        ('the-firewall-duke', 'The Firewall Duke', 'water', 'Your request has been politely obliterated.'),
        ('archivist-ivy', 'Archivist Ivy', 'nature', 'Remembers what you deleted.'),
        ('nexus-nine', 'Nexus Nine', 'lightning', 'Consensus has become inevitable.'),
    ),
}

EDITION_ITEMS = {
    'oddwick': (
        ('suspicious-soup', 'Suspicious Soup', 'heal', 'The recipe refuses to answer questions.'),
        ('pepper-pop', 'Pepper Pop', 'boost', 'A tiny bottle with a very loud opinion.'),
        ('porcelain-promise', 'Porcelain Promise', 'shield', 'Fragile china. Unbreakable manners.'),
    ),
    'starfall': (
        ('nebula-nectar', 'Nebula Nectar', 'heal', 'Starlight, steeped overnight.'),
        ('comet-concentrate', 'Comet Concentrate', 'boost', 'The tail end of a spectacular vintage.'),
        ('orbit-veil', 'Orbit Veil', 'shield', 'Woven from the quiet between falling stars.'),
    ),
    'neon-nexus': (
        ('repair-gel', 'Repair Gel', 'heal', 'Smells like mint. Tastes like a voided warranty.'),
        ('overclock-cell', 'Overclock Cell', 'boost', 'The warning label is still compiling.'),
        ('backup-barrier', 'Backup Barrier', 'shield', 'For when the first brilliant plan goes offline.'),
    ),
}


def build_edition_cards(character_factory):
    """Build the 32-card public pool for each additional edition."""
    cards = []
    for edition, roster in EDITION_CHARACTERS.items():
        for (slug, name, element, description), role in zip(roster, EDITION_ROLES, strict=True):
            play, attack_cost, attack, health, rarity, ability = role
            card = character_factory(
                slug, name, play, attack_cost, attack, health, element, rarity, description, ability
            )
            card['edition_id'] = edition
            cards.append(card)
        for slug, name, item_type, description in EDITION_ITEMS[edition]:
            amount = 2 if item_type == 'boost' else 3
            cards.append(
                {
                    'id': slug,
                    'definition_id': slug,
                    'name': name,
                    'type': 'item',
                    'item_type': item_type,
                    'play_cost': 1,
                    'amount': amount,
                    'rarity': 'common',
                    'description': description,
                    'edition_id': edition,
                }
            )
    return cards

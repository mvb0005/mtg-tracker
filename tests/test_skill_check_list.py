"""The skill's check_list.py slots, card by card, over real rules text
(Scryfall's, copied here so nothing is fetched)."""

import collections
import sys

import pytest

from mtgtracker import skillpack

sys.path.insert(0, str(skillpack.SKILL_DIR / "scripts"))

import check_list
import tags

CARDS = {
    "Sol Ring": {
        "type_line": "Artifact",
        "oracle_text": "{T}: Add {C}{C}.",
    },
    "Cultivate": {
        "type_line": "Sorcery",
        "oracle_text": (
            "Search your library for up to two basic land cards, reveal those cards, put one onto"
            " the battlefield tapped and the other into your hand, then shuffle."),
    },
    "Growth Spiral": {
        "type_line": "Instant",
        "oracle_text": "Draw a card. You may put a land card from your hand onto the battlefield.",
    },
    "Smothering Tithe": {
        "type_line": "Enchantment",
        "oracle_text": (
            "Whenever an opponent draws a card, that player may pay {2}. If the player doesn't, "
            "you create a Treasure token. (It's an artifact with \"{T}, Sacrifice this token: Add "
            "one mana of any color.\")"),
    },
    "Generous Plunderer": {
        "type_line": "Creature — Human Rogue",
        "oracle_text": (
            "Menace\nAt the beginning of your upkeep, you may create a Treasure token. When you "
            "do, target opponent creates a tapped Treasure token.\nWhenever this creature attacks,"
            " it deals damage to defending player equal to the number of artifacts they control."),
    },
    "Tempting Contract": {
        "type_line": "Artifact",
        "oracle_text": (
            "At the beginning of your upkeep, each opponent may create a Treasure token. For each"
            " opponent who does, you create a Treasure token."),
    },
    "Curse of Opulence": {
        "type_line": "Enchantment — Aura Curse",
        "oracle_text": (
            "Enchant player\nWhenever enchanted player is attacked, create a Gold token. Each "
            "opponent attacking that player does the same. (A Gold token is an artifact with "
            "\"Sacrifice this token: Add one mana of any color.\")"),
    },
    "Prismari Command": {
        "type_line": "Instant",
        "oracle_text": (
            "Choose two —\n• Prismari Command deals 2 damage to any target.\n• Target player draws "
            "two cards, then discards two cards.\n• Target player creates a Treasure token.\n• "
            "Destroy target artifact."),
    },
    "An Offer You Can't Refuse": {
        "type_line": "Instant",
        "oracle_text": (
            "Counter target noncreature spell. Its controller creates two Treasure tokens. "
            "(They're artifacts with \"{T}, Sacrifice this token: Add one mana of any color.\")"),
    },
    "Excavation Technique": {
        "type_line": "Sorcery",
        "oracle_text": (
            "Demonstrate (When you cast this spell, you may copy it. If you do, choose an "
            "opponent to also copy it. Players may choose new targets for their copies.)\nDestroy "
            "target nonland permanent. Its controller creates two Treasure tokens."),
    },
    "Brainstorm": {
        "type_line": "Instant",
        "oracle_text": (
            "Draw three cards, then put two cards from your hand on top of your library in any "
            "order."),
    },
    "Mulldrifter": {
        "type_line": "Creature — Elemental",
        "oracle_text": (
            "Flying\nWhen this creature enters, draw two cards.\nEvoke {2}{U} (You may cast this "
            "spell for its evoke cost. If you do, it's sacrificed when it enters.)"),
    },
    "Tireless Tracker": {
        "type_line": "Creature — Human Scout",
        "oracle_text": (
            "Landfall — Whenever a land you control enters, investigate. (Create a Clue token. "
            "It's an artifact with \"{2}, Sacrifice this token: Draw a card.\")\nWhenever you "
            "sacrifice a Clue, put a +1/+1 counter on this creature."),
    },
    "Treasure Cruise": {
        "type_line": "Sorcery",
        "oracle_text": (
            "Delve (Each card you exile from your graveyard while casting this spell pays for "
            "{1}.)\nDraw three cards."),
    },
    "Wrath of God": {
        "type_line": "Sorcery",
        "oracle_text": "Destroy all creatures. They can't be regenerated.",
    },
    "Evacuation": {
        "type_line": "Instant",
        "oracle_text": "Return all creatures to their owners' hands.",
    },
    "Blasphemous Act": {
        "type_line": "Sorcery",
        "oracle_text": (
            "This spell costs {1} less to cast for each creature on the battlefield.\nBlasphemous "
            "Act deals 13 damage to each creature."),
    },
    "Chain Reaction": {
        "type_line": "Sorcery",
        "oracle_text": (
            "Chain Reaction deals X damage to each creature, where X is the number of creatures "
            "on the battlefield."),
    },
    "Anger of the Gods": {
        "type_line": "Sorcery",
        "oracle_text": (
            "Anger of the Gods deals 3 damage to each creature. If a creature dealt damage this "
            "way would die this turn, exile it instead."),
    },
    "Earthquake": {
        "type_line": "Sorcery",
        "oracle_text": "Earthquake deals X damage to each creature without flying and each player.",
    },
    "Fiery Cannonade": {
        "type_line": "Instant",
        "oracle_text": "Fiery Cannonade deals 2 damage to each non-Pirate creature.",
    },
    "Goblin Chainwhirler": {
        "type_line": "Creature — Goblin Warrior",
        "oracle_text": (
            "First strike\nWhen this creature enters, it deals 1 damage to each opponent and each "
            "creature and planeswalker they control."),
    },
    "Toxic Deluge": {
        "type_line": "Sorcery",
        "oracle_text": (
            "As an additional cost to cast this spell, pay X life.\nAll creatures get -X/-X until "
            "end of turn."),
    },
    "Elesh Norn, Grand Cenobite": {
        "type_line": "Legendary Creature — Phyrexian Praetor",
        "oracle_text": (
            "Vigilance\nOther creatures you control get +2/+2.\nCreatures your opponents control "
            "get -2/-2."),
    },
    "Hallowed Burial": {
        "type_line": "Sorcery",
        "oracle_text": "Put all creatures on the bottom of their owners' libraries.",
    },
    "Dual Shot": {
        "type_line": "Instant",
        "oracle_text": "Dual Shot deals 1 damage to each of up to two target creatures.",
    },
    "Battle-Scarred Goblin": {
        "type_line": "Creature — Goblin Warrior",
        "oracle_text": (
            "Whenever this creature becomes blocked, it deals 1 damage to each creature blocking "
            "it."),
    },
    "Thundering Raiju": {
        "type_line": "Creature — Spirit",
        "oracle_text": (
            "Haste\nWhenever this creature attacks, put a +1/+1 counter on target creature you "
            "control. Then this creature deals X damage to each opponent, where X is the number "
            "of modified creatures you control other than this creature. (Equipment, Auras you "
            "control, and counters are modifications.)"),
    },
    "End the Festivities": {
        "type_line": "Sorcery",
        "oracle_text": (
            "End the Festivities deals 1 damage to each opponent and each creature and "
            "planeswalker they control."),
    },
    "Pyroclasm": {
        "type_line": "Sorcery",
        "oracle_text": "Pyroclasm deals 2 damage to each creature.",
    },
    "Mizzium Mortars": {
        "type_line": "Sorcery",
        "oracle_text": (
            "Mizzium Mortars deals 4 damage to target creature you don't control.\nOverload "
            "{3}{R}{R}{R} (You may cast this spell for its overload cost. If you do, change "
            "\"target\" in its text to \"each.\")"),
    },
    "Mutilate": {
        "type_line": "Sorcery",
        "oracle_text": "All creatures get -1/-1 until end of turn for each Swamp you control.",
    },
    "Call Forth the Tempest": {
        "type_line": "Sorcery",
        "oracle_text": (
            "Cascade, cascade (When you cast this spell, exile cards from the top of your library"
            " until you exile a nonland card that costs less. You may cast it without paying its "
            "mana cost. Put the exiled cards on the bottom of your library in a random order. "
            "Then do it again.)\nCall Forth the Tempest deals damage to each creature your "
            "opponents control equal to the total mana value of other spells you've cast this "
            "turn."),
    },
    "Let the Galaxy Burn": {
        "type_line": "Sorcery",
        "oracle_text": (
            "Cascade (When you cast this spell, exile cards from the top of your library until "
            "you exile a nonland card that costs less. You may cast it without paying its mana "
            "cost. Put the exiled cards on the bottom in a random order.)\nLet the Galaxy Burn "
            "deals X plus 2 damage to each creature that didn't enter this turn."),
    },
    "Crux of Fate": {
        "type_line": "Sorcery",
        "oracle_text": (
            "Choose one —\n• Destroy all Dragon creatures.\n• Destroy all non-Dragon creatures."),
    },
    "Massacre Wurm": {
        "type_line": "Creature — Phyrexian Wurm",
        "oracle_text": (
            "When this creature enters, creatures your opponents control get -2/-2 until end of "
            "turn.\nWhenever a creature an opponent controls dies, that player loses 2 life."),
    },
    "Golgari Charm": {
        "type_line": "Instant",
        "oracle_text": (
            "Choose one —\n• All creatures get -1/-1 until end of turn.\n• Destroy target "
            "enchantment.\n• Regenerate each creature you control."),
    },
    "Fiery Confluence": {
        "type_line": "Sorcery",
        "oracle_text": (
            "Choose three. You may choose the same mode more than once.\n• Fiery Confluence deals "
            "1 damage to each creature.\n• Fiery Confluence deals 2 damage to each opponent.\n• "
            "Destroy target artifact."),
    },
    "Blight Grenade": {
        "type_line": "Sorcery",
        "oracle_text": "Destroy target creature.\nAll creatures get -3/-3 until end of turn.",
    },
    "Megaton's Fate": {
        "type_line": "Sorcery",
        "oracle_text": (
            "Choose one —\n• Disarm — Destroy target artifact. Create four Treasure tokens.\n• "
            "Detonate — Megaton's Fate deals 8 damage to each creature. Each player gets four rad"
            " counters."),
    },
    "Winds of Abandon": {
        "type_line": "Sorcery",
        "oracle_text": (
            "Exile target creature you don't control. For each creature exiled this way, its "
            "controller searches their library for a basic land card. Those players put those "
            "cards onto the battlefield tapped, then shuffle.\nOverload {4}{W}{W} (You may cast "
            "this spell for its overload cost. If you do, change \"target\" in its text to \"each.\")"),
    },
    "Heartless Summoning": {
        "type_line": "Enchantment",
        "oracle_text": (
            "Creature spells you cast cost {2} less to cast.\nCreatures you control get -1/-1."),
    },
    "Ruthless Disposal": {
        "type_line": "Sorcery",
        "oracle_text": (
            "As an additional cost to cast this spell, discard a card and sacrifice a creature.\n"
            "Two target creatures each get -13/-13 until end of turn."),
    },
    "Swords to Plowshares": {
        "type_line": "Instant",
        "oracle_text": "Exile target creature. Its controller gains life equal to its power.",
    },
    "Counterspell": {
        "type_line": "Instant",
        "oracle_text": "Counter target spell.",
    },
    "Beast Within": {
        "type_line": "Instant",
        "oracle_text": (
            "Destroy target permanent. Its controller creates a 3/3 green Beast creature token."),
    },
    "Chaos Warp": {
        "type_line": "Instant",
        "oracle_text": (
            "The owner of target permanent shuffles it into their library, then reveals the top "
            "card of their library. If it's a permanent card, they put it onto the battlefield."),
    },
    "Deglamer": {
        "type_line": "Instant",
        "oracle_text": (
            "Choose target artifact or enchantment. Its owner shuffles it into their library."),
    },
    "Condemn": {
        "type_line": "Instant",
        "oracle_text": (
            "Put target attacking creature on the bottom of its owner's library. Its controller "
            "gains life equal to its toughness."),
    },
    "Unexpectedly Absent": {
        "type_line": "Instant",
        "oracle_text": (
            "Put target nonland permanent into its owner's library just beneath the top X cards "
            "of that library."),
    },
    "Run Behind": {
        "type_line": "Instant",
        "oracle_text": (
            "This spell costs {1} less to cast if it targets an attacking creature.\nTarget "
            "creature's owner puts it on their choice of the top or bottom of their library."),
    },
    "Noxious Revival": {
        "type_line": "Instant",
        "oracle_text": (
            "({G/P} can be paid with either {G} or 2 life.)\nPut target card from a graveyard on "
            "top of its owner's library."),
    },
    "Sibsig Muckdraggers": {
        "type_line": "Creature — Zombie",
        "oracle_text": (
            "Delve (Each card you exile from your graveyard while casting this spell pays for "
            "{1}.)\nWhen this creature enters, return target creature card from your graveyard to "
            "your hand."),
    },
    "Heroic Intervention": {
        "type_line": "Instant",
        "oracle_text": "Permanents you control gain hexproof and indestructible until end of turn.",
    },
    "Ghostly Prison": {
        "type_line": "Enchantment",
        "oracle_text": (
            "Creatures can't attack you unless their controller pays {2} for each creature they "
            "control that's attacking you."),
    },
    "Clever Concealment": {
        "type_line": "Instant",
        "oracle_text": (
            "Convoke (Your creatures can help cast this spell. Each creature you tap while "
            "casting this spell pays for {1} or one mana of that creature's color.)\nAny number of"
            " target nonland permanents you control phase out. (Treat them and anything attached "
            "to them as though they don't exist until your next turn.)"),
    },
    "Slip Out the Back": {
        "type_line": "Instant",
        "oracle_text": (
            "Put a +1/+1 counter on target creature. It phases out. (Treat it and anything "
            "attached to it as though they don't exist until its controller's next turn.)"),
    },
    "Robe of Stars": {
        "type_line": "Artifact — Equipment",
        "oracle_text": (
            "Equipped creature gets +0/+3.\nAstral Projection — {1}{W}: Equipped creature phases "
            "out. (Treat it and anything attached to it as though they don't exist until its "
            "controller's next turn.)\nEquip {1}"),
    },
    "Sapphire Charm": {
        "type_line": "Instant",
        "oracle_text": (
            "Choose one —\n• Target player draws a card at the beginning of the next turn's "
            "upkeep.\n• Target creature gains flying until end of turn.\n• Target creature an "
            "opponent controls phases out. (While it's phased out, it's treated as though it "
            "doesn't exist. It phases in before its controller untaps during their next untap "
            "step.)"),
    },
    "Rest in Peace": {
        "type_line": "Enchantment",
        "oracle_text": (
            "When this enchantment enters, exile all graveyards.\nIf a card or token would be put "
            "into a graveyard from anywhere, exile it instead."),
    },
    "Tormod's Crypt": {
        "type_line": "Artifact",
        "oracle_text": "{T}, Sacrifice this artifact: Exile target player's graveyard.",
    },
    "Scavenging Ooze": {
        "type_line": "Creature — Ooze",
        "oracle_text": (
            "{G}: Exile target card from a graveyard. If it was a creature card, put a +1/+1 "
            "counter on this creature and you gain 1 life."),
    },
    "Deathrite Shaman": {
        "type_line": "Creature — Elf Shaman",
        "oracle_text": (
            "{T}: Exile target land card from a graveyard. Add one mana of any color. (Activate "
            "only as an instant.)\n{B}, {T}: Exile target instant or sorcery card from a "
            "graveyard. Each opponent loses 2 life.\n{G}, {T}: Exile target creature card from a "
            "graveyard. You gain 2 life."),
    },
    "Kroxa, Titan of Death's Hunger": {
        "type_line": "Legendary Creature — Elder Giant",
        "oracle_text": (
            "When Kroxa enters, sacrifice it unless it escaped.\nWhenever Kroxa enters or attacks,"
            " each opponent discards a card, then each opponent who didn't discard a nonland card"
            " this way loses 3 life.\nEscape—{B}{B}{R}{R}, Exile five other cards from your "
            "graveyard. (You may cast this card from your graveyard for its escape cost.)"),
    },
    "Angel of Sanctions": {
        "type_line": "Creature — Angel",
        "oracle_text": (
            "Flying\nWhen this creature enters, you may exile target nonland permanent an opponent"
            " controls until this creature leaves the battlefield.\nEmbalm {5}{W} ({5}{W}, Exile "
            "this card from your graveyard: Create a token that's a copy of it, except it's a "
            "white Zombie Angel with no mana cost. Embalm only as a sorcery.)"),
    },
    "Grim Lavamancer": {
        "type_line": "Creature — Human Wizard",
        "oracle_text": (
            "{R}, {T}, Exile two cards from your graveyard: This creature deals 2 damage to any "
            "target."),
    },
    "Kazuul's Fury // Kazuul's Cliffs": {
        "layout": "modal_dfc",
        "type_line": "Instant // Land",
        "card_faces": [
            {
                "name": "Kazuul's Fury",
                "type_line": "Instant",
                "oracle_text": (
                    "As an additional cost to cast this spell, sacrifice a creature.\nKazuul's "
                    "Fury deals damage equal to the sacrificed creature's power to any target."),
            },
            {
                "name": "Kazuul's Cliffs",
                "type_line": "Land",
                "oracle_text": "This land enters tapped.\n{T}: Add {R}.",
            },
        ],
    },
    "Silundi Vision // Silundi Isle": {
        "layout": "modal_dfc",
        "type_line": "Instant // Land",
        "card_faces": [
            {
                "name": "Silundi Vision",
                "type_line": "Instant",
                "oracle_text": (
                    "Look at the top six cards of your library. You may reveal an instant or "
                    "sorcery card from among them and put it into your hand. Put the rest on the "
                    "bottom of your library in a random order."),
            },
            {
                "name": "Silundi Isle",
                "type_line": "Land",
                "oracle_text": "This land enters tapped.\n{T}: Add {U}.",
            },
        ],
    },
    "Tangled Florahedron // Tangled Vale": {
        "layout": "modal_dfc",
        "type_line": "Creature — Elemental // Land",
        "card_faces": [
            {
                "name": "Tangled Florahedron",
                "type_line": "Creature — Elemental",
                "oracle_text": "{T}: Add {G}.",
            },
            {
                "name": "Tangled Vale",
                "type_line": "Land",
                "oracle_text": "This land enters tapped.\n{T}: Add {G}.",
            },
        ],
    },
    "Treasure Map // Treasure Cove": {
        "layout": "transform",
        "type_line": "Artifact // Land",
        "card_faces": [
            {
                "name": "Treasure Map",
                "type_line": "Artifact",
                "oracle_text": (
                    "{1}, {T}: Scry 1. Put a landmark counter on this artifact. Then if there are"
                    " three or more landmark counters on it, remove those counters, transform "
                    "this artifact, and create three Treasure tokens. (They're artifacts with "
                    "\"{T}, Sacrifice this token: Add one mana of any color.\")"),
            },
            {
                "name": "Treasure Cove",
                "type_line": "Land",
                "oracle_text": (
                    "(Transforms from Treasure Map.)\n{T}: Add {C}.\n{T}, Sacrifice a Treasure: "
                    "Draw a card."),
            },
        ],
    },
    "Thought Vessel": {
        "type_line": "Artifact",
        "oracle_text": "You have no maximum hand size.\n{T}: Add {C}.",
    },
    "Command Tower": {
        "type_line": "Land",
        "oracle_text": "{T}: Add one mana of any color in your commander's color identity.",
    },
    "Boseiju, Who Endures": {
        "type_line": "Legendary Land",
        "oracle_text": (
            "{T}: Add {G}.\nChannel — {1}{G}, Discard this card: Destroy target artifact, "
            "enchantment, or nonbasic land an opponent controls. That player may search their "
            "library for a land card with a basic land type, put it onto the battlefield, then "
            "shuffle. This ability costs {1} less to activate for each legendary creature you "
            "control."),
    },
}

# Card -> the slots it counts toward (creatures and flying creatures left out: those are card types).
SLOTS = {
    "Sol Ring": ["ramp"],
    "Cultivate": ["ramp"],
    "Growth Spiral": ["ramp", "card draw"],
    "Smothering Tithe": ["ramp", "card draw"],
    "Generous Plunderer": ["ramp"],
    "Tempting Contract": ["ramp"],
    "Curse of Opulence": ["ramp"],
    "Prismari Command": ["ramp", "card draw", "targeted interaction"],
    "An Offer You Can't Refuse": ["targeted interaction"],
    "Excavation Technique": ["targeted interaction"],
    "Brainstorm": ["card draw"],
    "Mulldrifter": ["card draw"],
    "Tireless Tracker": ["card draw"],
    "Treasure Cruise": ["card draw"],
    "Wrath of God": ["board wipes"],
    "Evacuation": ["board wipes"],
    "Blasphemous Act": ["board wipes"],
    "Chain Reaction": ["board wipes"],
    "Anger of the Gods": ["board wipes"],
    "Earthquake": ["board wipes"],
    "Fiery Cannonade": [],
    "Goblin Chainwhirler": [],
    "Toxic Deluge": ["board wipes"],
    "Elesh Norn, Grand Cenobite": [],
    "Hallowed Burial": ["board wipes"],
    "Dual Shot": [],
    "Battle-Scarred Goblin": [],
    "Thundering Raiju": [],
    "End the Festivities": [],
    "Pyroclasm": [],
    "Mizzium Mortars": [],
    "Mutilate": ["board wipes"],
    "Call Forth the Tempest": ["board wipes"],
    "Let the Galaxy Burn": ["board wipes"],
    "Crux of Fate": ["board wipes"],
    "Massacre Wurm": [],
    "Golgari Charm": ["targeted interaction"],
    "Fiery Confluence": ["targeted interaction"],
    "Blight Grenade": ["targeted interaction", "board wipes"],
    "Megaton's Fate": ["ramp", "targeted interaction", "board wipes"],
    "Winds of Abandon": ["targeted interaction", "board wipes"],
    "Heartless Summoning": [],
    "Ruthless Disposal": [],
    "Swords to Plowshares": ["targeted interaction"],
    "Counterspell": ["targeted interaction"],
    "Beast Within": ["targeted interaction"],
    "Chaos Warp": ["targeted interaction"],
    "Deglamer": ["targeted interaction"],
    "Condemn": ["targeted interaction"],
    "Unexpectedly Absent": ["targeted interaction"],
    "Run Behind": ["targeted interaction"],
    "Noxious Revival": [],
    "Sibsig Muckdraggers": [],
    "Heroic Intervention": ["protection / defense"],
    "Ghostly Prison": ["protection / defense"],
    "Clever Concealment": ["protection / defense"],
    "Slip Out the Back": ["protection / defense"],
    "Robe of Stars": ["protection / defense"],
    "Sapphire Charm": ["card draw"],
    "Rest in Peace": ["graveyard hate"],
    "Tormod's Crypt": ["graveyard hate"],
    "Scavenging Ooze": ["graveyard hate"],
    "Deathrite Shaman": ["ramp", "graveyard hate"],
    "Kroxa, Titan of Death's Hunger": [],
    "Angel of Sanctions": ["targeted interaction"],
    "Grim Lavamancer": [],
    "Kazuul's Fury // Kazuul's Cliffs": [],
    "Silundi Vision // Silundi Isle": [],
    "Tangled Florahedron // Tangled Vale": ["ramp"],
    "Treasure Map // Treasure Cove": ["ramp", "card draw"],
    "Thought Vessel": ["ramp", "no max hand size"],
    "Command Tower": [],
    "Boseiju, Who Endures": [],
}


@pytest.fixture
def report(monkeypatch):
    def fetch(idents):
        return [{"name": i["name"], "color_identity": [], "cmc": 1, **CARDS[i["name"]]} for i in idents]
    monkeypatch.setattr(check_list.scryfall, "fetch_collection", fetch)
    return lambda *names: check_list.report(collections.Counter(names), {n: n for n in names}, None)


@pytest.mark.parametrize("name", SLOTS)
def test_slots(report, name):
    slots = report(name)["slots"]
    found = [slot for slot, info in slots.items() if name in info["cards"] and "creatures" not in slot]
    assert found == SLOTS[name]


def test_a_treasure_the_opponent_gets_is_no_ramp_tag(report):
    """tags.py --from-check uses the same slots."""
    data = report("An Offer You Can't Refuse", "Smothering Tithe", "Treasure Cruise")
    assert check_list.slot_tags(data) == {
        "An Offer You Can't Refuse": ["targeted disruption"], "Smothering Tithe": ["card advantage", "ramp"],
        "Treasure Cruise": ["card advantage"]}


def test_a_card_can_be_a_wipe_and_targeted_interaction(report, monkeypatch):
    """Counted in both slots, and tags.py --from-check gives it both tags beside the deck's own."""
    names = ("Blight Grenade", "Golgari Charm", "Wrath of God")
    data = report(*names)
    slots = data["slots"]
    assert (slots["board wipes"]["count"], slots["targeted interaction"]["count"]) == (2, 2)
    both = ["mass disruption", "targeted disruption"]
    assert check_list.slot_tags(data) == {
        "Blight Grenade": both, "Golgari Charm": ["targeted disruption"], "Wrath of God": ["mass disruption"]}

    listed = "Deck\n" + "".join(f"1 {name}\n" for name in names)
    monkeypatch.setattr(tags._api, "get", lambda path: {"text": listed})
    monkeypatch.setattr(check_list.scryfall, "fetch_collection", lambda idents: [
        {"name": n, "color_identity": [], "cmc": 1, **CARDS[n]} for n in names])
    deck = {"cards": [{"name": "Blight Grenade", "tags": ["engine", "targeted disruption"]},
                      {"name": "Golgari Charm", "tags": ["targeted disruption"]},
                      {"name": "Wrath of God", "tags": []}], "wants": []}
    assert tags.from_check(1, deck) == [{"name": "Blight Grenade", "tags": ["engine", *both]},
                                        {"name": "Wrath of God", "tags": ["mass disruption"]}]


def test_spell_lands_are_counted_beside_the_lands(report):
    data = report("Command Tower", "Kazuul's Fury // Kazuul's Cliffs", "Silundi Vision // Silundi Isle",
                  "Treasure Map // Treasure Cove")
    lands = data["slots"]["lands"]
    assert lands["count"] == 1
    # Not Treasure Map: it only turns into a land, you can't play it as one.
    assert lands["spell_lands"] == ["Kazuul's Fury // Kazuul's Cliffs", "Silundi Vision // Silundi Isle"]
    assert data["nonland"] == 3  # still spells in the curve
    text = check_list.render(data)
    assert "\nlands: 1 + 2 spell-lands   (typical 35-38" in text
    assert "\n  Kazuul's Fury // Kazuul's Cliffs, Silundi Vision // Silundi Isle\n" in text
    assert "spell-land" not in check_list.render(report("Command Tower"))

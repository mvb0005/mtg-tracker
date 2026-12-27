"""One seat's game, read from the events a newer game server writes (its docs/CARD-STATS.md "What the
efficiency events say"): what was in hand and since when, what each spell cost, what it did, and how each
permanent left. Older games have none of this; play/efficiency.py reads those, and a replay adds the hand.

The events name every card in every hand and library. Only this seat's own deck comes out of here: another
seat's `hand`, `draw` and `drop` are used for one thing, that the card isn't ours.

What the events don't say, and what is done about it:
- a card back in hand from the graveyard, exile or the stack: it was in hand when it is next cast or dropped,
  but not since when, so that stay says nothing about waiting. A bounce is a `leave` to the hand, so it does.
- whose card one is that was never in a hand, when someone else casts it from exile: its owner is the seat
  with that name in its deck.
- a player who is out takes their cards along without a `leave`: `out_of_game`, at their last own turn.
- a creature that died of -X/-X has no cause: it left by "other", and a spell aimed at it is `unclear`.
  So is a commander that a bounce sent to the command zone: that `leave` doesn't name the card that did it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from typing import NamedTuple

from mtgtracker import efficiency
from mtgtracker.decktags import card_key

LOST = ("graveyard", "exile", "command")  # as card_stats counts kills: a bounced creature isn't lost


class Kind(NamedTuple):
    """What a card is, from the site's card data. None: not known."""

    land: bool | None = None  # its front face
    any_land: bool | None = None  # any face
    cost: str | None = None  # the front face's
    mana_value: float | None = None


def blank() -> dict:
    return {"played": False, "first_turn": None, "casts": 0, "stays": [],
            **dict.fromkeys(efficiency.IMPACT, 0)}


def blank_record() -> dict:
    return {**dict.fromkeys(efficiency.RECORDED, 0), "removed": {}}


def played(cards: dict[str, dict], key: str, turn: int | None) -> dict:
    card = cards.setdefault(key, blank())
    if not card["played"]:
        card |= {"played": True, "first_turn": turn}
    elif turn is not None and card["first_turn"] is not None:
        card["first_turn"] = min(card["first_turn"], turn)
    return card


def moved_by(own: bool, to: str) -> str:
    """How a permanent left when a card moved it."""
    return ("own_" if own else "opponent_") + ("card" if to in LOST else "bounce")


def is_full(events: list[dict], seat: int) -> bool:
    """Whether the log has the new events from the game's start. One that starts at a saved board doesn't say
    what was in play."""
    first = next((e.get("turn") for e in events if e.get("t") == "turn"), None)
    return first == 1 and any(e.get("t") == "hand" and e.get("seat") == seat for e in events)


def walk(events: list[dict], seat: int, names: dict[str, str], kind_of: Callable[[str], Kind]) -> dict:
    """The facts of one game that `is_full` and ended. `names` is the seat's deck, by card key."""
    game = _Walk(seat, names, kind_of)
    read = {"deck": game.deck, "hand": game.opening, "turn": game.turn, "draw": game.draw, "drawn": game.drawn,
            "drop": game.drop, "cast": game.cast, "counter": game.counter, "fizzle": game.fizzle,
            "enter": game.enter,
            "leave": game.leave, "damage": game.damage, "drain": game.drain}
    for event in events:
        if handler := read.get(event.get("t")):
            handler(event)
    end = next(e for e in reversed(events) if e.get("t") == "end")
    return game.facts(end.get("battlefield") or [])


def _dict(thing) -> dict:
    return thing if isinstance(thing, dict) else {}


def _key(thing: dict) -> str | None:
    return card_key(thing["card"]) if isinstance(thing.get("card"), str) else None


class _Walk:
    def __init__(self, seat: int, names: dict[str, str], kind_of: Callable[[str], Kind]):
        self.seat, self.names, self.kind_of = seat, names, kind_of
        self.table_turn, self.my_turn, self.own_turns = 0, False, 0
        self.mulligans = 0
        self.cards: dict[str, dict] = {}
        self.records: dict[str, dict] = {}
        self.decks: dict[int, set[str]] = {}
        self.owner: dict[int, int] = {}  # card id -> the seat whose card it is
        self.name_of: dict[int, str] = {}  # card id -> the key last used for it: a token's is its maker's
        self.tokens: set[int] = set()
        self.on_stack: set[int] = set()

        self.hand: dict[int, dict] = {}  # card id -> its open stay (efficiency.hand_cards)
        self.stays: list[dict] = []
        self.lands_in_hand: list[int] | None = []
        self.in_play: set[str] = set()

        self.lands: set[int] = set()  # lands in play under my control
        self.lands_known = True
        self.drops: Counter = Counter()
        self.mana_turns: list[list[int]] = []  # efficiency.py's, for each turn of mine another followed
        self.lands_then: set[int] | None = None  # in play as my last turn ended; None: not known
        self.tapped: set[str] = set()  # ids of what paid for my spells since my turn began
        self.spent: int | None = 0

        self.standing: dict[int, tuple[str, int]] = {}  # my permanents: id -> (key, own turn it entered)
        self.hurt_by: dict[int, tuple] = {}  # permanent -> (turn, cards of mine that dealt it damage)
        self.last_hit: dict[int, tuple] = {}  # permanent -> (turn, seat, key) of the last opponent's card to
        self.exiled: dict[int, tuple] = {}  # id -> (what exiled it, turn, my stay in play, what to take back)
        self.aims: list[dict] = []  # my spells aimed at an opponent's permanent or spell
        self.fetched_by: dict[int, str] = {}  # card put into my hand -> the card of mine that did it

    def mine(self, event: dict) -> bool:
        return event.get("seat") == self.seat

    def record(self, key: str) -> dict:
        return self.records.setdefault(key, blank_record())

    def by_me(self, cause: dict) -> str | None:
        """The key of the card of my deck that did it."""
        key = _key(cause) if cause.get("seat") == self.seat else None
        return key if key in self.names else None

    def kind(self, event: dict) -> Kind:
        return self.kind_of(event["card"]) if isinstance(event.get("card"), str) else Kind()

    def deck(self, event: dict) -> None:
        self.decks.setdefault(event.get("seat"), set()).update(map(card_key, event.get("cards") or []))

    def owned_by(self, event: dict) -> int:
        """The seat whose card this is. The event has the controller's, who may have taken it from a library."""
        card, seat, key = event.get("id"), event.get("seat"), _key(event)
        if card not in self.owner:
            others = [s for s, deck in self.decks.items() if key in deck]
            self.owner[card] = seat if key in self.decks.get(seat, ()) or len(others) != 1 else others[0]
        return self.owner[card]

    # --- turns

    def turn(self, event: dict) -> None:
        if self.my_turn:
            self.end_my_turn()
        self.table_turn, self.my_turn = event.get("turn"), self.mine(event)
        self.on_stack.clear()
        if self.my_turn:
            if self.lands_then is not None and self.spent is not None:
                idle = sum(str(land) not in self.tapped for land in self.lands_then)
                self.mana_turns.append([len(self.lands_then), self.spent, idle])
            self.own_turns += 1
            self.spent, self.tapped = 0, set()

    def end_my_turn(self) -> None:
        lands = len(self.lands) if self.lands_known else None
        self.lands_then = set(self.lands) if self.lands_known else None
        held = [stay["land"] for stay in self.hand.values()]
        if None in held:
            self.lands_in_hand = None
        if self.lands_in_hand is not None:
            self.lands_in_hand.append(sum(held))
        for stay in self.hand.values():
            if stay["playable"] is None:
                continue
            if lands is None:
                stay["playable"] = None
            elif lands >= stay["lands_needed"]:
                stay["playable"] += 1
                stay["playable_since"] = stay["playable_since"] or self.own_turns

    # --- the hand

    def take(self, card: int, event: dict, *, opening: bool = False, since_known: bool = True) -> None:
        kind = self.kind(event)
        needed = None if kind.cost is None or kind.land else efficiency.mana_value(kind.cost, x=1)
        stay = {
            "key": _key(event), "land": kind.land, "mana_value": None if kind.land else kind.mana_value,
            "lands_needed": needed,
            "opening": opening, "seen_turn": self.own_turns, "playable_since": None,
            "playable": 0 if since_known and needed is not None else None, "left": None, "left_turn": None}
        self.hand[card] = stay
        self.stays.append(stay)

    def part(self, card: int, event: dict, how: str) -> None:
        """A card left my hand. One that wasn't known to be there came back to it unseen."""
        if card not in self.hand:
            self.take(card, event, since_known=False)
        self.hand.pop(card).update(left=how, left_turn=self.own_turns)

    def opening(self, event: dict) -> None:
        for card, name in zip(event.get("ids") or [], event.get("cards") or [], strict=False):
            self.owner[card], self.name_of[card] = event.get("seat"), card_key(name)
            if self.mine(event):
                self.take(card, {"card": name}, opening=True)
        if self.mine(event):
            self.mulligans = event.get("mulligans")

    def draw(self, event: dict) -> None:
        card = event.get("id")
        self.owner[card], self.name_of[card] = event.get("seat"), _key(event)
        self.fetched_by.pop(card, None)
        if not self.mine(event):
            return
        self.take(card, event)
        if source := self.by_me(_dict(event.get("cause"))):
            self.fetched_by[card] = source
            self.record(source)["cards_fetched"] += 1

    def drawn(self, event: dict) -> None:
        """The draw before was one: until now it looked like a tutor's."""
        if source := self.fetched_by.pop(event.get("id"), None):
            self.record(source)["cards_fetched"] -= 1
            self.record(source)["cards_drawn"] += 1

    def drop(self, event: dict) -> None:
        card = event.get("id")
        self.owner[card], self.name_of[card] = event.get("seat"), _key(event)
        if self.mine(event):
            used = _dict(event.get("cause")).get("id") == card  # cycled or foretold
            self.part(card, event, "used" if used else "dropped")

    # --- spells

    def cast(self, event: dict) -> None:
        card, key = event.get("id"), _key(event)
        owner = self.owned_by(event)
        self.name_of[card] = key
        self.on_stack.add(card)
        self.aims = [aim for aim in self.aims if aim["id"] != card]
        if owner == self.seat:
            self.in_play.add(key)
            if card in self.hand or (self.mine(event) and event.get("from") == "hand"):
                self.part(card, event, "played")
        if not self.mine(event):
            return
        if self.spent is not None:  # a payment the server couldn't read leaves the turn's total unknown
            self.spent = None if event.get("mana") is None else self.spent + event["mana"]
        self.tapped |= set(_dict(event.get("by")))
        for source, made in _dict(event.get("by")).items():
            if (maker := self.name_of.get(int(source))) in self.names:
                self.record(maker)["mana_made"] += made
        if key not in self.names:
            return
        played(self.cards, key, self.own_turns)["casts"] += 1
        record, cost = self.record(key), self.kind(event).cost
        record["casts"] += 1
        if event.get("mana") is not None and cost is not None:
            record["priced_casts"] += 1
            record["mana_paid"] += event["mana"]
            record["mana_printed"] += efficiency.mana_value(cost, x=event.get("x") or 0)
        targets = {t.get("id") for t in event.get("targets") or []
                   if t.get("kind") in ("card", "spell") and t.get("seat") != self.seat}
        if targets:
            record["aimed"] += 1
            self.aims.append({"id": card, "turn": self.table_turn, "targets": targets, "record": record,
                              "said": None})

    def answered(self, target: int, spells: set, what: str = "answered") -> None:
        """What became of a target of these spells of mine. Each spell counts once, whatever it aimed at."""
        for aim in self.aims:
            if aim["id"] in spells and target in aim["targets"] and aim["said"] != "answered":
                if aim["said"]:
                    aim["record"][aim["said"]] -= 1
                aim["said"] = what
                aim["record"][what] += 1

    def counter(self, event: dict) -> None:
        self.on_stack.discard(event.get("id"))
        by = _dict(event.get("by"))
        if self.mine(event):
            if (key := _key(event)) in self.names:
                self.record(key)["countered"] += 1
        elif source := self.by_me(by):
            self.record(source)["counters"] += 1
            self.answered(event.get("id"), {by.get("id")})

    def fizzle(self, event: dict) -> None:
        self.on_stack.discard(event.get("id"))
        if self.mine(event) and (key := _key(event)) in self.names:
            self.record(key)["fizzled"] += 1

    # --- the battlefield

    def enter(self, event: dict) -> None:
        card, key, cause = event.get("id"), _key(event), _dict(event.get("cause"))
        self.name_of[card] = key
        if event.get("token"):
            self.tokens.add(card)  # its name is its maker's, which didn't enter
            if self.mine(event) and key in self.names and cause.get("seat") in (None, self.seat):
                self.record(key)["tokens"] += 1
            return
        was_cast = card in self.on_stack
        self.on_stack.discard(card)
        back = self.exiled.pop(card, None)
        same_stay = None
        if back and cause.get("id") == back[0]:  # exiled and returned by one card: a blink, or it let go
            for counts, what, n in back[3]:
                counts[what] -= n
            if back[1] == self.table_turn:
                same_stay = back[2]
        owner = self.owned_by(event)
        kind = self.kind(event)
        as_land = not was_cast and not cause and kind.any_land is not False
        if card in self.hand:
            self.part(card, event, "played" if as_land and self.mine(event) else "put into play")
        if owner == self.seat:
            self.in_play.add(key)
        if not self.mine(event):
            return
        if as_land or kind.land:
            self.lands.add(card)
        elif kind.land is None and not was_cast:
            self.lands_known = False  # put into play, and it may be a land
        if as_land:
            self.drops[self.own_turns] += 1
        if key not in self.names:
            return
        if as_land:
            played(self.cards, key, self.own_turns)
        since = self.own_turns
        if same_stay:
            since = same_stay[0]
            self.cards[key]["stays"].remove(same_stay[1])
        self.standing[card] = (key, since)

    def leave(self, event: dict) -> None:
        card, to, cause, mine = event.get("id"), event.get("to"), _dict(event.get("cause")), self.mine(event)
        self.lands.discard(card)
        token = card in self.tokens
        take_back: list[tuple[dict, str, float]] = []
        source = self.by_me(cause)
        if mine:
            if source and event.get("creature") and to in LOST:
                loser = self.cards.setdefault(source, blank())
                loser["own_creatures_lost"] += 1
                take_back.append((loser, "own_creatures_lost", 1))
        else:
            take_back = self.removed(event, source, token)
        stay = self.close(card, event) if card in self.standing else None
        if to == "exile" and cause and not token:
            self.exiled[card] = (cause.get("id"), self.table_turn, stay, take_back)
        # a token whose maker isn't known has no `enter` and no name
        if to == "hand" and not token and _key(event) \
                and self.owned_by(event) == self.seat:
            self.take(card, event)

    def removed(self, event: dict, source: str | None, token: bool) -> list[tuple[dict, str, float]]:
        """An opponent's permanent left. The counts it went into, if a card of mine did it."""
        card, cause = event.get("id"), _dict(event.get("cause"))
        why, to = event.get("why"), event.get("to")
        turn, mine = self.hurt_by.get(card, (None, set()))
        if turn != self.table_turn:
            mine = set()
        if cause:
            if cause.get("seat") == self.seat:
                self.answered(card, {cause.get("id")})
            way = {"destroy": "destroyed", "sacrifice": "sacrificed"}.get(why) or \
                {"exile": "exiled", "hand": "bounced", "library": "bounced"}.get(to, "other")
        elif why == "destroy":
            self.answered(card, mine)
            hit = self.last_hit.get(card)
            source = hit[2] if hit and hit[:2] == (self.table_turn, self.seat) else None
            way = "damage"
        else:
            # no toughness left, say, and the event doesn't know whose spell did that
            self.answered(card, {aim["id"] for aim in self.aims if aim["turn"] == self.table_turn}, "unclear")
            return []
        if source not in self.names:
            return []
        record = self.record(source)
        record["removed"][way] = record["removed"].get(way, 0) + 1
        back: list[tuple[dict, str, float]] = [(record["removed"], way, 1)]
        value = 0 if token else self.kind(event).mana_value
        if value is not None:
            record["removed_priced"] += 1
            record["removed_mana_value"] += value
            back += [(record, "removed_priced", 1), (record, "removed_mana_value", value)]
        return back

    def close(self, card: int, event: dict) -> tuple[int, dict]:
        """A permanent of mine left: how, and after how many of my turns."""
        key, since = self.standing.pop(card)
        cause, why = _dict(event.get("cause")), event.get("why")
        own = cause.get("seat") == self.seat
        if why == "sacrifice" and (own or not cause):
            how = "sacrificed"
        elif cause:
            how = moved_by(own, event.get("to"))
        else:
            how = "damage" if why == "destroy" else "other"
        stay = {"left": how, "turns": self.own_turns - since}
        self.cards.setdefault(key, blank())["stays"].append(stay)
        return since, stay

    # --- what it did

    def damage(self, event: dict) -> None:
        target, key, mine = _dict(event.get("target")), _key(event), self.mine(event)
        amount, listed = event.get("amount") or 0, key in self.names
        if target.get("kind") == "card":
            hurt = target.get("id")
            if target.get("seat") != event.get("seat"):
                self.last_hit[hurt] = (self.table_turn, event.get("seat"), key)
            if mine:
                turn, by = self.hurt_by.get(hurt, (None, set()))
                before = by if turn == self.table_turn else set()
                self.hurt_by[hurt] = (self.table_turn, before | {event.get("id")})
                if listed:
                    self.cards.setdefault(key, blank())["damage_permanents"] += amount
        elif mine and listed and target.get("seat") != self.seat:
            self.cards.setdefault(key, blank())["damage_players"] += amount

    def drain(self, event: dict) -> None:
        if self.mine(event) and (key := _key(event)) in self.names:
            self.record(key)["drained"] += event.get("amount") or 0

    # --- the end

    def facts(self, battlefield: list[dict]) -> dict:
        board = {row.get("seat"): {card_key(name) for name in row.get("cards") or []} for row in battlefield}
        for key, since in self.standing.values():
            if key in board.get(self.seat, ()):
                how = "still_there"
            else:  # out of the game, with everything of mine; or taken, or the end has no board to read
                how = "out_of_game" if board and self.seat not in board else "unknown"
            turns = None if how == "unknown" else self.own_turns - since
            self.cards.setdefault(key, blank())["stays"].append({"left": how, "turns": turns})
        for key, record in self.records.items():
            record["removed"] = {way: n for way, n in record["removed"].items() if n}
            self.cards.setdefault(key, blank())["recorded"] = record
        for card in self.cards.values():
            card.setdefault("recorded", blank_record())
        hand = efficiency.hand_cards([s for s in self.stays if s["key"] in self.names],
                                     self.in_play & set(self.names))
        return {
            "own_turns": self.own_turns, "mulligans": self.mulligans, "cards": self.cards,
            "lands_played": [sum(n for turn, n in self.drops.items() if turn <= t)
                             for t in range(1, self.own_turns + 1)],
            "mana_turns": self.mana_turns,
            "hand": {"source": "events", "lands_in_hand": self.lands_in_hand or [], "cards": hand},
        }

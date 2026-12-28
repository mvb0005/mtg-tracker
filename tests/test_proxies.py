import html as html_lib
import json
import re

from mtgtracker import db
from mtgtracker.web.app import mana_symbols

from .test_borrowable import _client, _setup
from .test_card_faces import BACK, FRONT, HELIOD


def _image(name):
    return f"https://cards.scryfall.io/normal/front/a/b/{name}.jpg"


def _card(card_id, name, set_code="mom", number="1", **fields):
    return {
        "id": card_id, "name": name, "layout": "normal", "set": set_code, "collector_number": number,
        "finishes": ["nonfoil"], "color_identity": [], "type_line": "Artifact", "cmc": 2, "mana_cost": "{2}",
        "oracle_text": "", "image_uris": {"normal": _image(card_id)}, **fields,
    }


WALKER = _card(
    "walker", "Test Walker", type_line="Legendary Planeswalker — Test", mana_cost="{2}{U}", loyalty="4",
    oracle_text="+1: Draw a card.\n-2: Add {R} & {T}.",
    all_parts=[{"id": "tok-soldier", "component": "token", "name": "Soldier",
                "type_line": "Token Creature — Soldier"}],
)
BEAR = _card("bear", "Test Bear", type_line="Creature — Bear", power="2", toughness="3")
OLD_BEAR = _card("oldbear", "Test Bear", "lea", "9", type_line="Creature — Bear", power="2", toughness="3")
ADVENTURE = _card(
    "borrower", "Test Borrower // Test Theft", oracle_text=None, mana_cost=None,
    card_faces=[
        {"name": "Test Borrower", "mana_cost": "{1}{U}", "type_line": "Creature — Faerie",
         "oracle_text": "Flash", "power": "3", "toughness": "1"},
        {"name": "Test Theft", "mana_cost": "{U}", "type_line": "Instant — Adventure",
         "oracle_text": "Return target thing."},
    ],
)
SNOW = _card("snow", "Snow-Covered Island", type_line="Basic Snow Land — Island", mana_cost="", cmc=0)
CACHED = (HELIOD, WALKER, BEAR, OLD_BEAR, ADVENTURE, SNOW)


def _deck(db_path, cache_dir, wants=(), lots=()):
    """A new deck with these wants [(name, scryfall_id)] and owned lots [(name, scryfall_id)]."""
    (cache_dir / "cards").mkdir(exist_ok=True)
    for card in CACHED:
        (cache_dir / "cards" / f"{card['id']}.json").write_text(json.dumps(card))
    conn = db.connect(db_path)
    deck = conn.execute(
        "INSERT INTO decks (name, format, created_at) VALUES ('Paper Test', 'Commander', '2026-10-01')"
    ).lastrowid
    _add(conn, deck, wants, lots)
    conn.close()
    return deck


def _add(conn, deck, wants=(), lots=()):
    for name, sid in wants:
        conn.execute(
            "INSERT INTO deck_wants (deck_id, card_name, scryfall_id, created_at)"
            " VALUES (?, ?, ?, '2026-10-01')",
            (deck, name, sid),
        )
    for name, sid in lots:
        lot = conn.execute(
            "INSERT INTO lots (card_name, scryfall_id, acquired_date) VALUES (?, ?, '2026-10-01')",
            (name, sid),
        ).lastrowid
        conn.execute("INSERT INTO deck_cards (deck_id, lot_id, equipped) VALUES (?, ?, 1)", (deck, lot))
    conn.commit()


def _page(client, deck, **params):
    resp = client.get(f"/decks/{deck}/proxies", params=params)
    assert resp.status_code == 200
    return resp.text


def _images(page):
    return re.findall(r'<img class="proxy-image" src="([^"]+)"', page)


def _texts(page):
    """The text cards, each as its words with symbols as {X}."""
    blocks = re.findall(r'<div class="proxy-card proxy-text">(.*?)PROXY</div>', page, re.S)
    words = [re.sub(r"<[^>]+>", " ", re.sub(r'<img[^>]*alt="([^"]*)"[^>]*>', r"\1", b)) for b in blocks]
    return [re.sub(r"[ \n]+", " ", html_lib.unescape(w)).strip() for w in words]


def test_deck_page_links_to_the_proxies(client, db_path):
    conn = db.connect(db_path)
    keen = conn.execute("SELECT id FROM decks WHERE name = 'Keen Engineering'").fetchone()[0]
    conn.close()
    assert f'href="/decks/{keen}/proxies">Print proxies</a>' in client.get(f"/decks/{keen}").text


def test_whole_deck_prints_every_copy_nine_to_a_page_without_basics(client, db_path, cache_dir):
    deck = _deck(db_path, cache_dir, lots=[("Test Bear", "bear")] * 9 + [("Island", None)] * 3
                 + [("Snow-Covered Island", "snow")])
    page = _page(client, deck)
    assert _images(page) == [_image("bear")] * 9
    assert page.count('class="proxy-sheet"') == 1
    page = _page(client, deck, basics="1")
    assert _images(page) == [_image("bear")] * 9 + [_image("snow")]  # the Islands have no cached picture
    assert _texts(page) == ["Island Basic Land — Island"] * 3
    assert page.count('class="proxy-sheet"') == 2
    assert page.count("63 mm at 100%") == page.count("Proxies for playtesting, not for sale") == 2


def test_chosen_printing_is_the_one_printed(client, db_path, cache_dir):
    deck = _deck(db_path, cache_dir, wants=[("Test Bear", "oldbear")], lots=[("Test Bear", "bear")])
    assert sorted(_images(_page(client, deck))) == [_image("bear"), _image("oldbear")]
    assert _images(_page(client, deck, cards="missing")) == [_image("oldbear")]


def test_double_faced_card_prints_both_faces_and_an_adventure_one(client, db_path, cache_dir):
    deck = _deck(db_path, cache_dir, wants=[(HELIOD["name"], HELIOD["id"])] * 2)
    assert _images(_page(client, deck)) == [FRONT, BACK, FRONT, BACK]
    front, back = _texts(_page(client, deck, style="text"))[:2]
    assert front.startswith("Heliod, the Radiant Dawn {2}{W}{W} Legendary Enchantment Creature — God")
    assert back.startswith("Heliod, the Warped Eclipse Legendary")
    assert "as though they had flash" in back
    assert "flash" not in front

    deck = _deck(db_path, cache_dir, wants=[(ADVENTURE["name"], "borrower")])
    assert _images(_page(client, deck)) == [_image("borrower")]
    assert _texts(_page(client, deck, style="text")) == [
        "Test Borrower {1}{U} Creature — Faerie Flash 3/1"
        " Test Theft {U} Instant — Adventure Return target thing."
    ]


def test_text_style_has_the_whole_card_and_no_picture(client, db_path, cache_dir):
    deck = _deck(db_path, cache_dir, wants=[("Test Walker", "walker"), ("Test Bear", "bear")])
    page = _page(client, deck, style="text")
    assert _images(page) == []
    assert _texts(page) == [
        "Test Walker {2}{U} Legendary Planeswalker — Test +1: Draw a card. -2: Add {R} & {T}. Loyalty 4",
        "Test Bear {2} Creature — Bear 2/3",
    ]
    # Pictures print as they are: the word is only on text cards.
    assert ">PROXY<" in page
    assert ">PROXY<" not in _page(client, deck)
    # Everything has to be there when the print dialog opens.
    assert 'loading="lazy"' not in page


def test_not_owned_is_the_shopping_list_plus_what_friends_have(db_path, cache_dir):
    conn, keen, alex, _sam = _setup(db_path)
    # A free copy covers this want, so it is owned even though it isn't in the deck yet.
    conn.execute("INSERT INTO deck_wants (deck_id, card_name, created_at) VALUES (?, 'Ponder', '2026-10-01')",
                 (keen,))
    conn.execute("INSERT INTO lots (card_name, acquired_date) VALUES ('Ponder', '2026-10-01')")
    conn.commit()
    conn.close()
    page = _page(_client(db_path, 1), keen, cards="missing", style="text")
    assert sorted(_texts(page)) == ["Delver of Secrets", "Mox Opal", "Swan Song", "Swan Song"]
    assert "only the name is known: Delver of Secrets, Mox Opal, Swan Song." in page
    # Same access as the deck page: a friend sees the same sheets, and no money is on them.
    friend = _page(_client(db_path, alex.id), keen, cards="missing", style="text")
    assert sorted(_texts(friend)) == ["Delver of Secrets", "Mox Opal", "Swan Song", "Swan Song"]
    assert "$" not in re.sub(r"<script>.*?</script>", "", page + friend, flags=re.S)
    assert _client(db_path, 1).get("/decks/99999/proxies").status_code == 404


def test_left_out_cards_stay_in_the_picker(client, db_path, cache_dir):
    deck = _deck(db_path, cache_dir, wants=[("Test Walker", "walker")] + [("Test Bear", "bear")] * 2)
    page = _page(client, deck, skip=["Test Bear", "Not On The List"])
    assert _images(page) == [_image("walker")]
    assert re.search(r'name="skip" value="Test Bear" checked> 2 Test Bear<', page)
    assert re.search(r'name="skip" value="Test Walker"> 1 Test Walker<', page)
    page = _page(client, deck, skip=["Test Bear", "Test Walker"])
    assert "No cards to print" in page
    assert 'class="proxy-sheet"' not in page


def test_added_since_a_version(client, db_path, cache_dir):
    from mtgtracker import decks

    deck = _deck(db_path, cache_dir, wants=[("Test Bear", "bear")])
    assert 'value="changed"' not in _page(client, deck)  # nothing to compare with yet
    conn = db.connect(db_path)
    decks.record_version(conn, deck)
    _add(conn, deck, wants=[("Test Bear", "oldbear"), ("Test Walker", "walker")])
    decks.record_version(conn, deck)
    _add(conn, deck, wants=[(HELIOD["name"], HELIOD["id"])])
    decks.record_version(conn, deck)
    conn.close()
    assert _images(_page(client, deck, cards="changed")) == [FRONT, BACK]  # since the previous version
    assert len(_images(_page(client, deck, cards="changed", since="1"))) == 4  # one more Bear, Walker, Heliod
    assert len(_images(_page(client, deck, cards="changed", since="nope"))) == 2


def test_tokens_are_opt_in(client, db_path, cache_dir):
    deck = _deck(db_path, cache_dir, wants=[("Test Walker", "walker")] * 2)
    token = "https://cards.scryfall.io/normal/front/t/o/tok-soldier.jpg"
    assert token not in _page(client, deck)
    assert _images(_page(client, deck, tokens="1")) == [_image("walker")] * 2 + [token]
    assert _texts(_page(client, deck, tokens="1", style="text"))[-1] == "Soldier Token Creature — Soldier"


def test_unknown_options_fall_back_to_the_defaults(client, db_path, cache_dir):
    deck = _deck(db_path, cache_dir, wants=[("Test Bear", "bear")])
    assert _images(_page(client, deck, cards="x", style="y", basics="z", tokens="z")) == [_image("bear")]


def test_mana_symbols_are_lazy_unless_asked():
    assert 'loading="lazy"' in mana_symbols("{R}")
    assert "loading" not in mana_symbols("{R}", lazy=False)

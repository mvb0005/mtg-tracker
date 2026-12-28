import html as html_lib
import json
import re

import httpx
import pytest

from mtgtracker import cardinfo, db, scryfall, users
from mtgtracker.web.app import mana_symbols

from .conftest import install_transport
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


# --- tokens looked up on Scryfall -------------------------------------------------

def _token(token_id, name, oracle_id, colors, text="", type_line=None, **fields):
    return {"id": token_id, "oracle_id": oracle_id, "layout": "token", "name": name, "set": "tmom",
            "collector_number": "1", "type_line": type_line or f"Token Creature — {name}", "mana_cost": "",
            "colors": colors, "oracle_text": text, "image_uris": {"normal": _image(token_id)},
            "all_parts": [{"id": "x"}], "prices": {"usd": "9.99"}, **fields}


TOKENS = {t["id"]: t for t in (
    _token("in1", "Insect", "o-insect", ["G"], "Flying, deathtouch", power="1", toughness="1"),
    _token("in2", "Insect", "o-insect", ["G"], "Flying, deathtouch", power="1", toughness="1"),
    _token("in3", "Insect", "o-blackinsect", ["B"], power="0", toughness="1"),
    _token("ooze", "Ooze", "o-ooze", ["B", "G"], "Its size is X.", power="*", toughness="*"),
    # Named like a real card (in the fixture set).
    _token("solt", "Sol Ring", "o-solt", [], "{T}: Add {C}{C}.", type_line="Token Artifact"),
    _token("inc", "Incubator // Phyrexian", "o-inc", None, layout="double_faced_token", image_uris=None,
           card_faces=[
               {"name": "Incubator", "type_line": "Token Artifact — Incubator", "colors": [],
                "oracle_text": "{2}: Transform this artifact.", "image_uris": {"normal": _image("inc")}},
               {"name": "Phyrexian", "type_line": "Token Artifact Creature — Phyrexian", "colors": [],
                "power": "0", "toughness": "0", "image_uris": {"normal": _image("inc-back")}}]),
)}


def _maker(card_id, name, *token_ids):
    return _card(card_id, name, all_parts=[
        {"id": i, "component": "token", "name": TOKENS[i]["name"], "type_line": TOKENS[i]["type_line"]}
        for i in token_ids
    ])


MAKERS = (_maker("m1", "Maker One", "in1", "ooze", "solt"), _maker("m2", "Maker Two", "in2"),
          _maker("m3", "Maker Three", "in3", "inc"))


@pytest.fixture
def token_deck(db_path, cache_dir):
    (cache_dir / "cards").mkdir()
    for card in MAKERS:
        (cache_dir / "cards" / f"{card['id']}.json").write_text(json.dumps(card))
    return _deck(db_path, cache_dir, wants=[(c["name"], c["id"]) for c in MAKERS])


def _scryfall(monkeypatch, tokens=TOKENS, status=200):
    asked = []

    def handler(request):
        assert (request.method, request.url.path) == ("POST", "/cards/collection")
        ids = [i["id"] for i in json.loads(request.content)["identifiers"]]
        asked.append(ids)
        return httpx.Response(status, json={"data": [tokens[i] for i in ids if i in tokens], "not_found": []})

    install_transport(monkeypatch, httpx.MockTransport(handler))
    return asked


def test_token_text_is_looked_up_once_and_printed(client, token_deck, cache_dir, monkeypatch):
    asked = _scryfall(monkeypatch)
    page = _page(client, token_deck, tokens="1", style="text")
    assert asked == []  # a page load never asks Scryfall
    assert "Look up token text" in page
    # Not looked up: names and types only, and the two kinds of Insect are one.
    assert _texts(page)[3:] == [
        "Incubator // Phyrexian Token Creature — Incubator // Phyrexian", "Insect Token Creature — Insect",
        "Ooze Token Creature — Ooze", "Sol Ring Token Artifact",
    ]

    resp = client.post(f"/decks/{token_deck}/proxies/tokens", follow_redirects=False,
                       data={"tokens": "1", "style": "text", "skip": ["A", "B & C"], "junk": "1"})
    assert resp.status_code == 303
    assert resp.headers["location"] == (
        f"/decks/{token_deck}/proxies?tokens=1&style=text&skip=A&skip=B+%26+C&notice=Looked+up+6+tokens.")
    assert [sorted(ids) for ids in asked] == [sorted(TOKENS)]

    page = client.get(resp.headers["location"]).text
    assert "Looked up 6 tokens." in page
    assert "Look up token text" not in page
    assert _texts(page)[3:] == [
        "Incubator Token Artifact — Incubator {2}: Transform this artifact.",
        "Phyrexian Colorless Token Artifact Creature — Phyrexian 0/0",
        "Insect Black Token Creature — Insect 0/1",
        "Insect Green Token Creature — Insect Flying, deathtouch 1/1",  # in1 and in2 are one token
        "Ooze Black and Green Token Creature — Ooze Its size is X. */*",
        "Sol Ring Token Artifact {T}: Add {C}{C}.",
    ]
    assert len(_images(_page(client, token_deck, tokens="1"))) == 3 + 6  # both Insects, both Incubator faces
    client.post(f"/decks/{token_deck}/proxies/tokens")
    assert len(asked) == 1
    for path in (cache_dir / "tokens").iterdir():
        assert "prices" not in json.loads(path.read_text())


def test_a_looked_up_token_never_stands_in_for_a_card_of_its_name(client, token_deck, cache_dir, monkeypatch):
    before = cardinfo.default_printing("Sol Ring")["id"]
    _scryfall(monkeypatch)
    client.post(f"/decks/{token_deck}/proxies/tokens")
    scryfall.invalidate_cache()
    assert scryfall.cached_token("solt")["name"] == "Sol Ring"
    assert cardinfo.default_printing("Sol Ring")["id"] == before
    assert "solt" not in {c["id"] for c in scryfall.cached_cards()}


def test_deck_page_lists_looked_up_tokens_of_one_name_apart(client, token_deck, monkeypatch):
    assert client.get(f"/decks/{token_deck}").text.count("<strong>Insect</strong>") == 1
    _scryfall(monkeypatch)
    client.post(f"/decks/{token_deck}/proxies/tokens")
    page = client.get(f"/decks/{token_deck}").text
    assert re.findall(r"<strong>Insect</strong> (\S+)", page) == ["0/1", "1/1"]


def test_a_new_link_joins_the_looked_up_token_of_its_name(client, token_deck, monkeypatch):
    """Only in1 is known: in2 and in3 go with it as before, and can still be looked up."""
    _scryfall(monkeypatch, {"in1": TOKENS["in1"]})
    resp = client.post(f"/decks/{token_deck}/proxies/tokens", data={"tokens": "1", "style": "text"})
    assert "Looked up 1 token. Scryfall doesn&#39;t know 5 of them." in resp.text
    assert "Look up token text" in resp.text
    assert [t for t in _texts(resp.text) if t.startswith("Insect")] == [
        "Insect Green Token Creature — Insect Flying, deathtouch 1/1"]


def test_token_lookup_failure_is_shown(client, token_deck, monkeypatch):
    _scryfall(monkeypatch, status=503)
    resp = client.post(f"/decks/{token_deck}/proxies/tokens", data={"tokens": "1"})
    assert "Scryfall refused the request (503)" in resp.text
    assert "Look up token text" in resp.text


def test_only_the_owner_looks_up_tokens(db_path, token_deck, monkeypatch):
    asked = _scryfall(monkeypatch)
    conn = db.connect(db_path)
    alex = users.create(conn, "Alex", "alex@example.com")
    conn.close()
    friend = _client(db_path, alex.id)
    assert "Look up token text" not in _page(friend, token_deck, tokens="1")
    assert friend.post(f"/decks/{token_deck}/proxies/tokens").status_code == 403
    assert _client(db_path, 1).post("/decks/99999/proxies/tokens").status_code == 404
    assert asked == []
    assert "Look up token text" in _page(_client(db_path, 1), token_deck, tokens="1")
    assert "Look up token text" not in _page(_client(db_path, 1), token_deck)

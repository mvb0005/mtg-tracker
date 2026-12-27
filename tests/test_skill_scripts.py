"""The deckbuilding skill's scripts: the API client's config and header rules,
apply_list's diff, and apply_list / who_owns end to end against the app."""

import collections
import sys
from pathlib import Path

import httpx
import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / ".claude" / "skills" / "mtg-deckbuilding" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _api  # noqa: E402
import apply_list  # noqa: E402
import cards  # noqa: E402
import decks  # noqa: E402
import efficiency  # noqa: E402
import replay  # noqa: E402
import search  # noqa: E402
import suggest  # noqa: E402
import wait_game  # noqa: E402
import who_owns  # noqa: E402

from tests.test_api import (  # noqa: E402
    API,
    CLIENT_ID,
    person,
    rows,
    scryfall_api,  # noqa: F401
    system,
    two_users,  # noqa: F401
    world,  # noqa: F401
)

SECRET = "s3cr3t-value"


@pytest.fixture(autouse=True)
def _reset_client():
    yield
    _api.set_client(None, None)


# --- .env parsing and config --------------------------------------------------------

def test_env_value_follows_minikube_sh_rules():
    text = (
        "# comment\n"
        "MTG_BASE_URL=http://old\n"
        "  export MTG_BASE_URL =  'https://x.example/'  \r\n"
        'CF_ACCESS_CLIENT_ID="abc.access"\n'
        "CF_ACCESS_CLIENT_SECRET=plain secret  \n"
        "MTG_ACT_FOR2=9\n"
        "EMPTY=\n"
        "MIXED=\"not closed'\n"
    )
    assert _api.env_value("MTG_BASE_URL", text) == "https://x.example/"  # last wins, quotes stripped
    assert _api.env_value("CF_ACCESS_CLIENT_ID", text) == "abc.access"
    assert _api.env_value("CF_ACCESS_CLIENT_SECRET", text) == "plain secret"
    assert _api.env_value("MTG_ACT_FOR", text) == ""  # a longer name is not a match
    assert _api.env_value("EMPTY", text) == ""
    assert _api.env_value("MIXED", text) == "\"not closed'"
    assert _api.env_value("NOPE", text) == ""


def test_the_env_file_is_parsed_not_executed(tmp_path):
    marker = tmp_path / "ran"
    env = tmp_path / ".env"
    env.write_text(f"MTG_ACT_FOR=$(touch {marker})\nMTG_BASE_URL=https://h.example\n")
    cfg = _api.load_config(environ={}, env_file=env)
    assert cfg.base_url == "https://h.example"
    assert cfg.act_for.startswith("$(touch")
    assert not marker.exists()


def test_environment_beats_the_env_file_and_defaults_apply(tmp_path):
    env = tmp_path / ".env"
    env.write_text("MTG_ACT_FOR=3\nMTG_BASE_URL=https://file.example/\n")
    cfg = _api.load_config(environ={"MTG_ACT_FOR": "7"}, env_file=env)
    assert (cfg.act_for, cfg.base_url) == ("7", "https://file.example")
    bare = _api.load_config(environ={}, env_file=tmp_path / "missing")
    assert (bare.base_url, bare.act_for, bare.client_id, bare.dev_service) == (
        "", "1", "", "")  # no default site: MTG_BASE_URL must be set


def test_secrets_are_not_in_the_repr():
    cfg = _api.Config("https://h", "id", SECRET, "1", "")
    assert SECRET not in repr(cfg)
    assert SECRET not in str(cfg)


SERVICE_HEADERS = {"CF-Access-Client-Id", "CF-Access-Client-Secret", "X-Act-For"}


@pytest.mark.parametrize(("cfg", "expected"), [
    (_api.Config("b", "", "", "1", ""), set()),  # nothing: no identity headers at all
    (_api.Config("b", "id", "", "1", ""), set()),  # half a service token: none, and no X-Act-For
    (_api.Config("b", "", SECRET, "1", ""), set()),
    (_api.Config("https://h.example", "id", SECRET, "4", ""), SERVICE_HEADERS),
    (_api.Config("http://127.0.0.1:8733", "id", SECRET, "4", ""), set()),  # never over plain HTTP
    (_api.Config("b", "", "", "4", "dev.id"), {"X-Dev-Service", "X-Act-For"}),
])
def test_header_rules(cfg, expected):
    headers = _api.headers_for(cfg)
    assert set(headers) - {"Accept"} == expected
    if "X-Act-For" in headers:
        assert headers["X-Act-For"] == cfg.act_for


# --- errors never echo credentials ---------------------------------------------------------

def _client_answering(handler):
    return httpx.Client(base_url="https://h.example", transport=httpx.MockTransport(handler))


def test_errors_carry_the_api_code_and_never_credentials():
    cfg = _api.Config("https://h.example", "id.access", SECRET, "1", "")

    def handler(request):
        assert request.headers["CF-Access-Client-Secret"] == SECRET  # sent as a header...
        return httpx.Response(422, json={"error": {"code": "rejected", "message": "no such card"}},
                              headers={"X-Echo": SECRET})
    _api.set_client(_client_answering(handler), cfg)
    with pytest.raises(_api.ApiError) as exc:
        _api.post("/decks", {"name": "x"})
    assert (exc.value.status, exc.value.code, exc.value.message) == (422, "rejected", "no such card")
    assert SECRET not in str(exc.value)
    assert "id.access" not in str(exc.value)

    redirect = httpx.Response(302, headers={"Location": "https://login"})
    _api.set_client(_client_answering(lambda r: redirect), cfg)
    with pytest.raises(_api.ApiError) as login:
        _api.get("/me")
    assert login.value.code == "not_api"
    assert "login" not in str(login.value)

    def boom(request):
        raise httpx.ConnectError(f"refused with {SECRET}")
    _api.set_client(_client_answering(boom), cfg)
    with pytest.raises(_api.ApiError) as down:
        _api.get("/me")
    assert down.value.code == "network"
    assert SECRET not in str(down.value)


def test_a_confirm_request_is_returned_never_auto_confirmed():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(409, json={"error": {"code": "confirm_required", "message": "confirm"},
                                         "preview": {"lots": 4}, "confirm": "tok"})
    _api.set_client(_client_answering(handler), _api.Config("https://h.example", "", "", "1", ""))
    with pytest.raises(_api.ConfirmRequired) as asked:
        _api.delete("/imports/1")
    assert (asked.value.preview, asked.value.token) == ({"lots": 4}, "tok")
    assert len(calls) == 1
    assert "confirm" not in calls[0].url.params


# --- apply_list's diff -------------------------------------------------------------------------

def _counts(*names):
    counter = collections.Counter(_key(n) for n in names)
    return counter, {_key(n): n for n in names}


def _key(name):
    from _common import key
    return key(name)


def test_diff_lists_pairs_adds_and_cuts_by_front_face_name():
    current, cnames = _counts("Sol Ring", "Island", "Island", "Delver of Secrets // Insectile Aberration")
    target, tnames = _counts("Sol Ring", "Island", "Delver of Secrets", "Rhystic Study")
    plan = apply_list.diff_lists(current, cnames, target, tnames)
    assert plan == {"adds": ["Rhystic Study"], "cuts": ["Island"]}


def test_diff_lists_with_nothing_to_do_extra_adds_and_extra_cuts():
    same, names = _counts("Sol Ring", "Island")
    assert apply_list.diff_lists(same, names, same, names) == {"adds": [], "cuts": []}
    # Filling out a new deck: adds only (the API allows more adds than cuts).
    bigger, bnames = _counts("Sol Ring", "Island", "Command Tower", "Forest")
    plan = apply_list.diff_lists(same, names, bigger, bnames)
    assert plan == {"adds": ["Command Tower", "Forest"], "cuts": []}
    plan = apply_list.diff_lists(bigger, bnames, same, names)
    assert plan == {"adds": [], "cuts": ["Command Tower", "Forest"]}


def test_current_counts_include_wants_and_request_body_accepts_names_or_ids():
    deck = {"cards": [{"name": "Island"}, {"name": "Island"}], "wants": [{"name": "Rhystic Study"}]}
    counts, names = apply_list.current_counts(deck)
    assert counts[_key("Island")] == 2
    assert names[_key("Rhystic Study")] == "Rhystic Study"
    body = apply_list.request_body({"adds": ["A", {"lot_id": 5}], "cuts": [{"want_id": 2}]}, "n", 3)
    assert body == {"adds": [{"name": "A"}, {"lot_id": 5}], "cuts": [{"want_id": 2}], "note": "n",
                    "expect_version": 3}


# --- end to end against the app ---------------------------------------------------------------------

def _use(client, world_):
    _api.set_client(client, _api.Config("http://testserver", "", "", "1", CLIENT_ID))


def test_apply_list_dry_runs_then_applies_and_verifies(world, scryfall_api, tmp_path, capsys):  # noqa: F811
    keen = world["keen"]
    client = system(world)
    _use(client, world)
    text = client.get(f"{API}/decks/{keen}/export/decklist").json()["text"]
    lines = text.splitlines()
    index = next(i for i, line in enumerate(lines) if line.split(" (")[0] == "1 Counterspell")
    lines[index] = "1 Rhystic Study"
    target = tmp_path / "target.txt"
    target.write_text("\n".join(lines))

    apply_list.main([str(keen), "--target", str(target), "--plan"])
    out = capsys.readouterr().out
    assert "+ Rhystic Study   - Counterspell" in out
    assert "dry run:" in out
    assert "applied:" not in out
    assert rows(world, "SELECT version FROM decks WHERE id = ?", keen) == [(1,)]

    apply_list.main([str(keen), "--target", str(target), "--note", "swap"])
    out = capsys.readouterr().out
    assert "version 1 -> 2" in out
    assert "deck now matches the target: True" in out
    assert rows(world, "SELECT version, note FROM deck_versions WHERE deck_id = ? AND version = 2", keen) == [
        (2, "swap")]

    # Trimming the deck needs --shrink, so a cut-off file can't gut it.
    target.write_text("\n".join(line for line in lines if line != "1 Rhystic Study"))
    with pytest.raises(SystemExit, match="target has 99 cards, deck has 100: pass --shrink"):
        apply_list.main([str(keen), "--target", str(target)])
    apply_list.main([str(keen), "--target", str(target), "--shrink"])
    out = capsys.readouterr().out
    assert "  - Rhystic Study" in out
    assert "version 2 -> 3" in out
    assert "deck now matches the target: True" in out


def test_apply_list_refuses_a_deck_with_pending_changes(world, scryfall_api, tmp_path):  # noqa: F811
    person(world).post(f"/decks/{world['keen']}/changes", data={"planned_name": "Rhystic Study"})
    _use(system(world), world)
    target = tmp_path / "t.txt"
    target.write_text("1 Island")
    with pytest.raises(SystemExit, match="pending changes"):
        apply_list.main([str(world["keen"]), "--target", str(target)])


def test_who_owns_prints_one_line_per_card(world, capsys):  # noqa: F811
    _use(system(world), world)
    who_owns.main(["Counterspell", "Rhystic Study", "No Such Card"])
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("Counterspell: Alex: 1 in not in a deck; Owner: 1 in ")
    assert lines[1] == "Rhystic Study: Alex: 1 in Alex Blue"
    assert lines[2] == "No Such Card: nobody"


def test_suggest_posts_a_themed_batch_then_lists_it(world, scryfall_api, tmp_path, capsys):  # noqa: F811
    _use(system(world), world)
    batch = tmp_path / "s.json"
    batch.write_text('{"theme": "Cheap", "suggestions": [{"name": "Angel of Vitality", "replaces": "Island",'
                     ' "reason": "why", "price_cents": 25}, {"name": "Island"}]}')
    suggest.main([str(world["keen"]), str(batch), "--dry-run", "--no-prices"])
    assert rows(world, "SELECT COUNT(*) FROM deck_suggestions") == [(0,)]
    suggest.main([str(world["keen"]), str(batch), "--no-prices"])
    suggest.main([str(world["keen"]), "--list"])
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("DRY RUN: Suggested 1 card.")
    assert "  skipped Island: already on the list" in out
    assert out[-1] == "[open] Angel of Vitality for Island $0.25  (Cheap)"


@pytest.mark.parametrize(("me_answer", "sends_act_for"), [
    (httpx.Response(200, json={"principal": {"id": 1, "kind": "person"},
                               "actor": {"id": 1, "kind": "person"}}), False),  # single mode
    (httpx.Response(400, json={"error": {"code": "act_for_required", "message": "say who"}}), True),
])
def test_x_act_for_only_when_the_server_sees_a_system_user(me_answer, sends_act_for):
    """With credentials configured, a site still in single mode refuses
    X-Act-For (403), so the client asks /me once and sends it only when the
    server identified a system user."""
    cfg = _api.Config("https://h.example", "id.access", SECRET, "1", "")
    seen = []

    def handler(request):
        if request.url.path.endswith("/me") and "X-Act-For" not in request.headers:
            return me_answer
        seen.append("X-Act-For" in request.headers)
        return httpx.Response(200, json={"decks": []})
    _api.set_client(_client_answering(handler), cfg)
    _api.get("/decks")
    _api.get("/decks")
    assert seen == [sends_act_for, sends_act_for]


@pytest.mark.parametrize("blip", [httpx.ConnectError("down"), httpx.Response(502, text="<html>"),
                                  httpx.Response(503, json={"error": {"code": "busy", "message": "x"}})])
def test_a_site_that_is_down_is_not_an_answer_to_who_it_sees(blip):
    """The first /me failing must not settle X-Act-For: the next call asks again, and a person's agent
    acts for its person, not for MTG_ACT_FOR."""
    answers, acted_for = [blip], []

    def handler(request):
        if answers:
            answer = answers.pop()
            if isinstance(answer, Exception):
                raise answer
            return answer
        if request.url.path.endswith("/me"):
            return httpx.Response(200, json={"actor": {"kind": "system", "agent_of": 7}})
        acted_for.append(request.headers.get("X-Act-For"))
        return httpx.Response(200, json={"decks": []})
    _api.set_client(_client_answering(handler), _api.Config("https://h.example", "id", SECRET, "1", ""))
    with pytest.raises(_api.ApiError) as exc:
        _api.get("/decks")
    assert exc.value.code == "network" or exc.value.status >= 500
    assert acted_for == []
    _api.get("/decks")
    assert acted_for == ["7"]


# --- prices: the daily bulk file first, then a paced search -----------------------------------

def test_prices_come_from_the_bulk_index_full_names_first(monkeypatch, cache_dir):
    import gzip
    import json as _json

    import _common

    from tests.conftest import _REAL_HTTPX_CLIENT

    cards = [
        {"name": "Rampant Growth", "games": ["paper"], "layout": "normal", "prices": {"usd": "0.37"}},
        {"name": "Rampant Growth", "games": ["paper"], "layout": "normal", "prices": {"usd": "0.90"}},
        {"name": "Studious First-Year // Rampant Growth", "games": ["paper"], "layout": "modal_dfc",
         "prices": {"usd": "0.22"},
         "card_faces": [{"name": "Studious First-Year"}, {"name": "Rampant Growth"}]},
        {"name": "Sol Ring", "games": ["mtgo"], "layout": "normal", "prices": {"usd": "0.01"}},
        {"name": "Sol Ring", "games": ["paper"], "layout": "art_series", "prices": {"usd": "0.02"}},
        {"name": "Sol Ring", "games": ["paper"], "layout": "normal", "prices": {"usd": "1.21"}},
    ]
    body = gzip.compress("\n".join(_json.dumps(c) for c in cards).encode())
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/bulk-data/default-cards":
            return httpx.Response(200, json={"jsonl_download_uri": "https://data.scryfall.io/d.jsonl.gz",
                                             "compressed_size": len(body), "updated_at": "today"})
        if request.url.host == "data.scryfall.io":
            return httpx.Response(200, content=body)
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(_common, "_prices", None)
    client = _REAL_HTTPX_CLIENT(transport=httpx.MockTransport(handler))
    assert _common.cheapest_usd(client, "Rampant Growth") == 0.37  # not the double-faced card's price
    assert _common.cheapest_usd(client, "Studious First-Year") == 0.22
    assert _common.cheapest_usd(client, "Sol Ring") == 1.21  # paper, real cards only
    assert seen == ["/bulk-data/default-cards", "/d.jsonl.gz"]
    assert _common.cheapest_usd(client, "Unknown Card") is None  # falls back to one search
    assert seen[-1] == "/cards/search"
    # Saved under bulk/, never in the cache root that cached_cards() reads.
    assert (cache_dir / "bulk" / "prices.json").exists()
    assert not list((cache_dir / "bulk").glob("*.part"))


# --- decks.py, cards.py, search.py --------------------------------------------------------------

def test_decks_lists_shows_exports_and_sets_notes(world, tmp_path, capsys):  # noqa: F811
    _use(system(world), world)
    keen = world["keen"]
    decks.main([])
    listing = capsys.readouterr().out
    assert f"{keen:>4}  Keen Engineering  [Sai, Master Thopterist]  v1  (100 on list" in listing
    notes = tmp_path / "notes.txt"
    notes.write_text("PLAN\nArtifacts.\n")
    decks.main([str(keen), "--set-notes", str(notes)])
    decks.main([str(keen)])
    out = capsys.readouterr().out
    assert "Keen Engineering (deck " in out
    assert "NOTES\nPLAN\nArtifacts." in out
    decks.main([str(keen), "--export", "decklist"])
    assert capsys.readouterr().out.startswith("Commander\n")
    # A friend's deck: visible, but its notes are private.
    decks.main([str(world["friend_deck"])])
    assert "(notes are private to the deck's owner)" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        decks.main(["--export", "decklist"])  # needs a deck


def test_an_agent_credential_acts_for_its_person_whatever_mtg_act_for_says(world, capsys):  # noqa: F811
    from fastapi.testclient import TestClient

    from mtgtracker import db, users
    from mtgtracker.web.app import create_app
    from mtgtracker.web.auth import AuthConfig

    conn = db.connect(world["db_path"])
    agent = users.agent_for(conn, world["friend"])
    users.add_credential(conn, agent.id, "alex.agent", "test")
    conn.close()
    client = TestClient(create_app(world["db_path"], auth=AuthConfig(mode="dev")))
    _api.set_client(client, _api.Config("http://testserver", "", "", "1", "alex.agent"))  # act_for 1
    decks.main([])
    assert "Alex Blue" in capsys.readouterr().out
    assert _api.get("/me")["principal"]["id"] == world["friend"].id


def test_cards_prints_both_faces_and_names_what_it_cant_find(monkeypatch, capsys):
    heliod = {"name": "Heliod, the Radiant Dawn // Heliod, the Warped Eclipse", "color_identity": ["W", "U"],
              "legalities": {"commander": "legal"}, "game_changer": False, "card_faces": [
                  {"name": "Heliod, the Radiant Dawn", "mana_cost": "{2}{W}{W}", "power": "4",
                   "toughness": "4", "type_line": "Legendary Enchantment Creature — God",
                   "oracle_text": "When Heliod enters..."},
                  {"name": "Heliod, the Warped Eclipse", "mana_cost": "", "power": "4", "toughness": "6",
                   "type_line": "Legendary Enchantment Creature — Phyrexian God",
                   "oracle_text": "You may cast spells as though they had flash."}]}
    asked = []

    def fake(idents):
        asked.append(idents)
        return [heliod if i.get("name", "").startswith("Heliod") else None for i in idents]

    monkeypatch.setattr(cards.scryfall, "fetch_collection", fake)
    with pytest.raises(SystemExit, match="not found on Scryfall: Nope"):
        cards.main(["Heliod, the Radiant Dawn", "Nope"])
    out = capsys.readouterr().out
    assert asked == [[{"name": "Heliod, the Radiant Dawn"}, {"name": "Nope"}]]  # one batch
    assert out.startswith("Heliod, the Radiant Dawn  {2}{W}{W}\n  Legendary Enchantment Creature — God\n")
    assert "  //\nHeliod, the Warped Eclipse\n" in out
    assert "  4/6\n  identity WU; commander: legal\n" in out
    with pytest.raises(SystemExit):
        cards.main(["--set", "fdc"])  # --number too


def test_search_follows_pages_and_reports_bad_queries(monkeypatch, capsys):
    from tests.conftest import install_transport

    page1 = {"total_cards": 2, "has_more": True, "next_page": "https://api.scryfall.com/cards/search?page=2",
             "data": [{"name": "A", "mana_cost": "{U}", "type_line": "Instant", "oracle_text": "x" * 300,
                       "prices": {"usd": "0.25"}}]}
    page2 = {"total_cards": 2, "has_more": False, "data": [
        {"name": "B // C", "type_line": "Instant // Sorcery", "prices": {},
         "card_faces": [{"mana_cost": "{W}", "oracle_text": "one"},
                        {"mana_cost": "{U}", "oracle_text": "two"}]},
    ]}
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        if request.url.params.get("q") == "bad(":
            return httpx.Response(400, json={"details": "unbalanced"})
        return httpx.Response(200, json=page2 if request.url.params.get("page") == "2" else page1)

    install_transport(monkeypatch, httpx.MockTransport(handler))
    search.main(["o:x", "--max-usd", "5"])
    out = capsys.readouterr().out.splitlines()
    assert seen[0] == {"q": "o:x usd<=5", "order": "edhrec"}
    assert out[0].startswith("- A [{U}] Instant | $0.25 | xxx")
    assert out[0].endswith("...")
    assert out[1] == "- B // C [{W} // {U}] Instant // Sorcery | no price | one // two"
    assert out[-1] == "2 cards"
    with pytest.raises(SystemExit, match="unbalanced"):
        search.main(["bad("])


def test_every_script_has_help_and_never_calls_out_for_it(monkeypatch, capsys):
    import importlib

    def no_network(request):
        raise AssertionError("--help made a request")

    from tests.conftest import install_transport
    install_transport(monkeypatch, httpx.MockTransport(no_network))
    who_owns.main(["--help"])
    assert "Who owns each card" in capsys.readouterr().out
    for module in (decks, cards, search, apply_list, suggest, replay, efficiency, wait_game):
        with pytest.raises(SystemExit) as exc:
            module.main(["--help"])
        assert exc.value.code == 0
    assert importlib.import_module("_common")  # the shared helpers import cleanly

# ruff: noqa: F811  (pytest fixtures imported from other test modules)
"""Card tags per deck: the rules for a tag, POST /api/v1/decks/{id}/tags and
the tags on GET /decks/{id}, the deck page's grouping and filter by tag, and
the skill's scripts that go with them (tags.py, analyze.py, --json, stdin)."""

import io
import json
import re
import sys
from pathlib import Path

import pytest

from mtgtracker import db, decktags, skillpack
from mtgtracker.web import filters

SCRIPTS = Path(__file__).resolve().parent.parent / ".claude" / "skills" / "mtg-deckbuilding" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _api  # noqa: E402
import analyze  # noqa: E402
import check_list  # noqa: E402
import decks  # noqa: E402
import prices  # noqa: E402
import search  # noqa: E402
import tags  # noqa: E402
import who_owns  # noqa: E402

from tests.test_api import (  # noqa: E402
    API,
    CLIENT_ID,
    error,
    person,
    rows,
    scryfall_api,  # noqa: F401
    snapshot,
    system,
    two_users,  # noqa: F401
    world,  # noqa: F401
)


@pytest.fixture(autouse=True)
def _reset_client():
    yield
    _api.set_client(None, None)


def _use(client):
    _api.set_client(client, _api.Config("http://testserver", "", "", "1", CLIENT_ID))


def _set(client, deck_id, cards, **params):
    body = {"cards": [{"name": name, "tags": card_tags} for name, card_tags in cards.items()]}
    return client.post(f"{API}/decks/{deck_id}/tags", json=body, params=params)


def _tags_of(client, deck_id, name):
    deck = client.get(f"{API}/decks/{deck_id}").json()
    found = {tuple(e["tags"]) for e in (*deck["cards"], *deck["wants"]) if e["name"] == name}
    assert len(found) == 1, f"{name}: {found}"  # every copy of a card shares its tags
    return list(found.pop())


# --- what a tag is ---------------------------------------------------------------------

def test_tags_are_cleaned_deduplicated_and_sorted():
    assert decktags.clean_tags(["  Ramp ", "CARD   Advantage", "ramp", "", "   "]) == [
        "card advantage", "ramp"]
    assert decktags.clean_tags([]) == []
    assert decktags.clean_tags(["x" * 32]) == ["x" * 32]


@pytest.mark.parametrize(("raw", "message"), [
    (["x" * 33], "over 32 characters"),
    ([f"t{i}" for i in range(9)], "at most 8"),
    (["Untagged"], "pick another tag"),
    (["a\x07b"], "control character"),
])
def test_bad_tags_are_refused(raw, message):
    with pytest.raises(decktags.TagError, match=message):
        decktags.clean_tags(raw)


def test_a_card_is_keyed_by_its_front_face():
    assert decktags.card_key("Delver of Secrets // Insectile Aberration") == decktags.card_key(
        "delver of secrets")


# --- the API ---------------------------------------------------------------------------

def test_every_entry_has_tags_and_setting_them_is_a_light_update(world):
    client, keen = person(world), world["keen"]
    deck = client.get(f"{API}/decks/{keen}").json()
    assert deck["cards"]
    assert all(card["tags"] == [] for card in deck["cards"])
    before = rows(world, "SELECT version FROM decks WHERE id = ?", keen)

    resp = _set(client, keen, {"Sol Ring": [" Ramp ", "ramp"], "Island": ["land"],
                               "Counterspell": ["Targeted Disruption", "blue"]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["notice"] == "Tags set on 3 cards."
    assert {"name": "Counterspell", "tags": ["blue", "targeted disruption"]} in body["updated"]
    assert body["tag_counts"]["ramp"] == 1
    assert body["tag_counts"]["untagged"] > 0
    assert _tags_of(client, keen, "Sol Ring") == ["ramp"]
    assert _tags_of(client, keen, "Island") == ["land"]  # all the Islands
    # No new version, no snapshot, and nothing else about the deck moved.
    assert rows(world, "SELECT version FROM decks WHERE id = ?", keen) == before
    assert rows(world, "SELECT COUNT(*) FROM deck_versions WHERE deck_id = ?", keen) == [(1,)]
    # It is audited, and the write log has the rows.
    audit = rows(world, "SELECT action, summary_json FROM audit_log ORDER BY id DESC LIMIT 1")[0]
    assert (audit[0], json.loads(audit[1])["notice"]) == ("set_tags", "Tags set on 3 cards.")
    assert rows(world, "SELECT COUNT(*) FROM changelog WHERE tbl = 'deck_card_tags' AND op = 'I'") == [(4,)]


def test_setting_replaces_a_cards_tags_and_leaves_the_others(world):
    client, keen = person(world), world["keen"]
    _set(client, keen, {"Sol Ring": ["ramp", "fast mana"], "Counterspell": ["targeted disruption"]})
    resp = _set(client, keen, {"Sol Ring": ["mana rock"]})
    assert resp.json()["updated"] == [{"name": "Sol Ring", "tags": ["mana rock"]}]
    assert _tags_of(client, keen, "Sol Ring") == ["mana rock"]
    assert _tags_of(client, keen, "Counterspell") == ["targeted disruption"]
    assert _set(client, keen, {"Sol Ring": []}).json()["notice"] == "Tags set on 1 card."
    assert _tags_of(client, keen, "Sol Ring") == []
    assert rows(world, "SELECT COUNT(*) FROM deck_card_tags") == [(1,)]


def test_a_dry_run_shows_the_result_and_writes_nothing(world):
    client, keen = system(world), world["keen"]
    client.get(f"{API}/me")  # the credential's last_used_at
    before = snapshot(world, skip=("service_credentials",))
    resp = _set(client, keen, {"Sol Ring": ["ramp"]}, dry_run=1)
    assert resp.status_code == 200
    assert resp.json()["dry_run"] is True
    assert resp.json()["updated"] == [{"name": "Sol Ring", "tags": ["ramp"]}]
    assert snapshot(world, skip=("service_credentials",)) == before


def test_a_bad_request_changes_nothing(world):
    client, keen = person(world), world["keen"]
    _set(client, keen, {"Sol Ring": ["ramp"]})
    for cards, message in [
        ({"Counterspell": ["ok"], "Black Lotus": ["power"]}, "Not on this deck's list: Black Lotus"),
        ({"Counterspell": ["x" * 33]}, "over 32 characters"),
        ({"Counterspell": [f"t{i}" for i in range(9)]}, "at most 8"),
        ({"Counterspell": ["untagged"]}, "pick another tag"),
    ]:
        resp = _set(client, keen, cards)
        assert resp.status_code == 422, resp.text
        assert error(resp)["code"] == "rejected"
        assert message in error(resp)["message"]
    twice = client.post(f"{API}/decks/{keen}/tags", json={"cards": [
        {"name": "Counterspell", "tags": ["a"]}, {"name": "counterspell", "tags": ["b"]}]})
    assert "named twice" in error(twice)["message"]
    assert error(client.post(f"{API}/decks/{keen}/tags", json={"cards": [{"name": "Sol Ring"}]}))[
        "code"] == "validation_error"
    assert rows(world, "SELECT card_key, tag FROM deck_card_tags") == [("sol ring", "ramp")]


def test_only_the_owner_sets_tags_and_friends_can_read_them(world):
    keen, friend = world["keen"], person(world, world["friend"].id)
    _set(person(world), keen, {"Sol Ring": ["ramp"]})
    assert _set(friend, keen, {"Sol Ring": ["mine now"]}).status_code == 403
    assert _tags_of(friend, keen, "Sol Ring") == ["ramp"]
    assert _set(person(world), 99999, {"Sol Ring": ["ramp"]}).status_code == 404


def test_tags_belong_to_the_card_in_one_deck_owned_or_wanted(world, scryfall_api):
    client, keen = person(world), world["keen"]
    # A wanted card takes tags, a queue on the Modify page doesn't block them...
    version = client.get(f"{API}/decks/{keen}").json()["version"]
    applied = client.post(f"{API}/decks/{keen}/changes", json={
        "adds": [{"name": "Rhystic Study"}], "cuts": [{"name": "Counterspell"}], "expect_version": version})
    assert applied.status_code == 200, applied.text
    person(world).post(f"/decks/{keen}/changes", data={"planned_name": "Island"})
    assert client.get(f"{API}/decks/{keen}").json()["pending_changes"]
    assert _set(client, keen, {"Rhystic Study": ["card advantage"]}).status_code == 200
    deck = client.get(f"{API}/decks/{keen}").json()
    assert [w["tags"] for w in deck["wants"] if w["name"] == "Rhystic Study"] == [["card advantage"]]
    # ...and another deck's copy of the same card has its own (none).
    other = client.get(f"{API}/decks/{world['friend_deck']}").json()
    assert all(e["tags"] == [] for e in (*other["cards"], *other["wants"]))
    # A card that left the list can't be tagged.
    assert _set(client, keen, {"Counterspell": ["gone"]}).status_code == 422


def test_migration_adds_the_table_to_the_write_log(db_path):
    conn = db.connect(db_path)
    triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
    assert {"cl_deck_card_tags_i", "cl_deck_card_tags_u", "cl_deck_card_tags_d"} <= triggers


# --- filters: the tag facet and grouping --------------------------------------------------------

def test_tag_filter_values_must_be_the_decks_tags():
    f = filters.CardFilters.parse(
        tag=["ramp", "nope", "untagged", "ramp"], tags={"ramp", "draw"}, group="tag")
    assert (f.tag, f.group) == (("ramp", "untagged"), "tag")
    assert filters.CardFilters.parse(group="colour").group == "type"
    assert f.params() == {"group": ["tag"], "tag": ["ramp", "untagged"]}
    assert f.cleared() == filters.CardFilters(group="tag")
    assert f.href("/decks/4") == "/decks/4?group=tag&tag=ramp&tag=untagged"


# --- the deck page ----------------------------------------------------------------------------

def _sections(html):
    """[(label, count)] of the tile grid's sections, in page order."""
    return [(label.strip(), int(n)) for label, n in
            re.findall(r'<h3>([^<]+?) <span class="subtle">\((\d+)\)</span></h3>', html)]


def test_deck_page_groups_by_tag_with_multi_tagged_cards_under_each(world):
    client, keen = person(world), world["keen"]
    plain = client.get(f"/decks/{keen}").text
    assert '<select name="group" form="facet-form">' in plain
    assert 'name="tag"' not in plain  # no Tag filter until a card has one
    assert "No card in this deck has a tag yet." in client.get(f"/decks/{keen}?group=tag").text

    _set(client, keen, {"Sol Ring": ["ramp", "artifact synergy"], "Arcane Signet": ["ramp"],
                        "Counterspell": ["targeted disruption"], "Sai, Master Thopterist": ["engine"]})
    assert _sections(client.get(f"/decks/{keen}").text) == _sections(plain)  # by type is unchanged

    page = client.get(f"/decks/{keen}?group=tag").text
    sections = _sections(page)
    labels = [label for label, _ in sections]
    # Commander first, the tags by name, Untagged last.
    assert labels == ["Commander", "artifact synergy", "engine", "ramp", "targeted disruption", "Untagged"]
    counts = dict(sections)
    assert (counts["ramp"], counts["artifact synergy"], counts["engine"]) == (2, 1, 1)
    assert counts["Untagged"] == 100 - 4
    assert page.count('"name": "Sol Ring", "printing"') == 2  # a tile under each of its tags
    # The commander: its own section, and under its tag.
    assert page.count('<figcaption class="visually-hidden">Sai, Master Thopterist<') == 2
    assert "100 cards" in page  # the total counts each card once
    assert '"tags": ["artifact synergy", "ramp"]' in page  # the details panel
    assert '<option value="tag" selected>' in page
    # The list view groups the same way.
    listed = client.get(f"/decks/{keen}?group=tag&view=list").text
    assert re.findall(r"<h3>(ramp|Untagged)</h3>", listed) == ["ramp", "Untagged"]


def test_deck_page_filters_by_tag(world):
    client, keen = person(world), world["keen"]
    _set(client, keen, {"Sol Ring": ["ramp", "artifact synergy"], "Arcane Signet": ["ramp"],
                        "Counterspell": ["targeted disruption"]})
    page = client.get(f"/decks/{keen}?tag=ramp").text
    assert "Showing 2 of 100 cards" in page
    assert 'name="tag" value="ramp" checked' in page
    assert 'name="tag" value="untagged"' in page
    both = client.get(f"/decks/{keen}?tag=ramp&tag=targeted+disruption&group=tag").text
    assert "Showing 3 of 100 cards" in both
    # Sol Ring's other tag is still a section: grouping shows every tag of a shown card.
    assert [label for label, _ in _sections(both)] == ["artifact synergy", "ramp", "targeted disruption"]
    assert "Showing 97 of 100 cards" in client.get(f"/decks/{keen}?tag=untagged").text
    assert "Showing" not in client.get(f"/decks/{keen}?tag=no-such-tag").text  # unknown values are dropped
    # A friend sees the same grouping, read-only.
    friend = person(world, world["friend"].id).get(f"/decks/{keen}?group=tag").text
    assert "ramp" in [label for label, _ in _sections(friend)]


# --- the skill ----------------------------------------------------------------------------------

RULES = {"Sol Ring": "{T}: Add {C}{C}.", "Arcane Signet": "{T}: Add one mana of any color.",
         "Counterspell": "Counter target spell.",
         "Aetherize": "Return all attacking creatures to their owner's hand."}


@pytest.fixture
def card_texts(monkeypatch):
    """The fixture cache has no rules text, so the check gets a few cards'."""
    def fetch(idents):
        return [{"name": i["name"], "color_identity": ["U"], "cmc": 2,
                 "oracle_text": RULES.get(i["name"], ""),
                 "type_line": "Basic Land — Island" if i["name"] == "Island" else "Artifact",
                 "legalities": {"commander": "legal"}} for i in idents]
    monkeypatch.setattr(check_list.scryfall, "fetch_collection", fetch)


def _stdin(monkeypatch, text):
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))


def test_check_list_reads_stdin_and_prints_json(world, card_texts, monkeypatch, capsys):
    client, keen = system(world), world["keen"]
    _use(client)
    decks.main([str(keen), "--export", "decklist"])
    exported = capsys.readouterr().out
    _stdin(monkeypatch, exported)
    check_list.main(["-"])
    text = capsys.readouterr().out
    assert text.startswith("commander: Sai, Master Thopterist  identity: U  cards: 100")
    assert "\nramp: " in text
    _stdin(monkeypatch, exported)
    check_list.main(["-", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert (data["commander"], data["identity"], data["cards"]) == ("Sai, Master Thopterist", "U", 100)
    assert data["slots"]["ramp"] == {"count": 2, "typical": "10+", "cards": ["Arcane Signet", "Sol Ring"]}
    assert check_list.slot_tags(data) == {
        "Aetherize": ["mass disruption"], "Arcane Signet": ["ramp"], "Counterspell": ["targeted disruption"],
        "Sol Ring": ["ramp"]}
    assert data["slots"]["lands"]["cards"] == []
    assert data["problems"] == []
    # The text is the same report, rendered: check() is what the deck agent calls.
    assert check_list.render(data) + "\n" == text


def test_json_output_of_decks_who_owns_prices_and_search(world, monkeypatch, capsys, tmp_path):
    import httpx

    from tests.conftest import install_transport

    _use(system(world))
    keen = world["keen"]
    decks.main(["--json"])
    listing = json.loads(capsys.readouterr().out)
    assert keen in [d["id"] for d in listing["decks"]]
    decks.main([str(keen), "--json"])
    one = json.loads(capsys.readouterr().out)
    assert (one["id"], one["commander"], one["counts"]["list"]) == (keen, "Sai, Master Thopterist", 100)
    assert (one["notes"], one["notes_private"], one["tag_counts"]) == ("", False, {})
    assert "cards" not in one
    decks.main([str(keen), "--export", "shopping", "--json"])
    assert json.loads(capsys.readouterr().out)["kind"] == "shopping"
    decks.main([str(world["friend_deck"]), "--json"])
    assert json.loads(capsys.readouterr().out)["notes_private"] is True

    who_owns.main(["--json", "Counterspell", "No Such Card"])
    owners = json.loads(capsys.readouterr().out)["cards"]
    assert [c["name"] for c in owners] == ["Counterspell", "No Such Card"]
    assert owners[1]["copies"] == []

    monkeypatch.setattr(prices, "cheapest_usd", lambda client, name: {"Sol Ring": 1.5}.get(name))
    prices.main(["--cap", "1", "--json", "2 Sol Ring", "Island", "Nope"])
    priced = json.loads(capsys.readouterr().out)
    assert priced["cards"][0] == {"name": "Sol Ring", "qty": 2, "usd": 1.5, "over_cap": True}
    assert (priced["count"], priced["total_usd"], priced["unknown"]) == (3, 3.1, ["Nope"])
    prices.main(["--cap", "1", "2 Sol Ring"])
    assert " 2 Sol Ring" in capsys.readouterr().out  # text stays the default

    found = {"total_cards": 1, "has_more": False, "data": [
        {"name": "A", "mana_cost": "{U}", "type_line": "Instant", "oracle_text": "x" * 300, "cmc": 1,
         "color_identity": ["U"], "prices": {"usd": "0.25"}}]}
    install_transport(monkeypatch, httpx.MockTransport(lambda request: httpx.Response(200, json=found)))
    search.main(["o:x", "--json"])
    hits = json.loads(capsys.readouterr().out)
    assert hits["total"] == 1
    assert hits["cards"] == [{"name": "A", "mana_cost": "{U}", "type_line": "Instant", "mana_value": 1,
                             "color_identity": ["U"], "usd": "0.25", "oracle_text": "x" * 300}]


def test_tags_script_sets_from_a_file_and_from_the_check(world, card_texts, tmp_path, capsys):
    _use(system(world))
    keen = world["keen"]
    wanted = tmp_path / "tags.json"
    wanted.write_text(json.dumps({"Sol Ring": ["Ramp", "engine"], "Counterspell": ["win condition"]}))
    tags.main([str(keen), str(wanted), "--plan"])
    out = capsys.readouterr().out
    assert "  Sol Ring: engine, ramp" in out
    assert "dry run: Tags set on 2 cards." in out
    assert "applied" not in out
    assert rows(world, "SELECT COUNT(*) FROM deck_card_tags") == [(0,)]
    tags.main([str(keen), str(wanted)])
    assert "applied: Tags set on 2 cards." in capsys.readouterr().out

    # --from-check sets the slot tags and keeps the deck's own ("engine", "win condition").
    tags.main([str(keen), "--from-check", "--json", "--plan"])
    plan = {c["name"]: c["tags"] for c in json.loads(capsys.readouterr().out)["updated"]}
    # Sol Ring already has "ramp", so only the cards whose tags would change are sent.
    assert plan == {"Aetherize": ["mass disruption"], "Arcane Signet": ["ramp"],
                    "Counterspell": ["targeted disruption", "win condition"]}
    tags.main([str(keen), "--from-check"])
    capsys.readouterr()
    tags.main([str(keen), "--from-check"])
    assert capsys.readouterr().out == "nothing to change: the tags already match\n"  # it settles

    tags.main([str(keen), "--json"])
    listed = json.loads(capsys.readouterr().out)["tags"]
    assert "Counterspell" in listed["targeted disruption"]
    assert "Sol Ring" in listed["ramp"]
    assert list(listed)[-1] == "untagged"
    tags.main([str(keen)])
    assert re.search(r"^ramp \(\d+\): ", capsys.readouterr().out, re.M)
    assert rows(world, "SELECT version FROM decks WHERE id = ?", keen) == [(1,)]
    with pytest.raises(SystemExit):
        tags.main([str(keen), str(wanted), "--from-check"])


def test_analyze_is_one_report_and_reads_only(world, scryfall_api, capsys):
    client, keen = system(world), world["keen"]
    _use(client)
    version = client.get(f"{API}/decks/{keen}").json()["version"]
    client.post(f"{API}/decks/{keen}/changes", json={
        "adds": [{"name": "Saheeli, the Sun's Brilliance"}], "cuts": [{"name": "Counterspell"}],
        "expect_version": version})
    client.put(f"{API}/decks/{keen}/notes", json={"notes": "PLAN\nThopters."})
    _set(client, keen, {"Sol Ring": ["ramp"]})
    before = snapshot(world, skip=("service_credentials",))

    analyze.main([str(keen)])
    out = capsys.readouterr().out
    assert out.startswith("Keen Engineering (deck ")
    for part in ("v2, Commander)", "Tags: ramp 1", "\nNOTES\nPLAN\nThopters.\n",
                 "\nCOMMANDER\nSai, Master Thopterist", "\nCHECK\ncommander: Sai, Master Thopterist",
                 "\nSTILL TO BUY\n1 Saheeli, the Sun's Brilliance\n(1 cards"):
        assert part in out, part
    analyze.main([str(keen), "--json"])
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"deck", "commander_text", "check", "shopping", "shopping_text"}
    assert (data["deck"]["version"], data["deck"]["notes"]) == (2, "PLAN\nThopters.")
    assert data["shopping"] == [{"qty": 1, "name": "Saheeli, the Sun's Brilliance"}]
    assert data["check"]["cards"] == 100
    assert snapshot(world, skip=("service_credentials",)) == before

    # The owner's cost basis and recorded prices.
    assert "owned cards; no prices recorded" in out
    client.patch(f"{API}/lots/{world['my_lot']}", json={
        "cost_cents": 100, "price_cents": 90, "price_as_of": "2026-01-02"})
    analyze.main([str(keen)])
    line = "recorded price $0.90 on 1 (Card Kingdom, as of 2026-01-02, 1 old);" \
        " gain/loss -$0.10 on the 1 with both"
    assert line in capsys.readouterr().out

    # A friend's deck: the report still comes, without the notes or money.
    analyze.main([str(world["friend_deck"])])
    out = capsys.readouterr().out
    assert "(notes are private to the deck's owner)" in out
    assert "Cost basis" not in out


def test_new_scripts_have_help_and_the_download_has_its_requirements(capsys):
    for module in (tags, analyze, check_list, prices):
        with pytest.raises(SystemExit) as exc:
            module.main(["--help"])
        assert exc.value.code == 0
    capsys.readouterr()
    packed = dict(skillpack.files())
    assert b"httpx" in packed["mtg-deckbuilding/requirements.txt"]
    for name in ("tags.py", "analyze.py"):
        assert f"mtg-deckbuilding/scripts/{name}" in packed
    skill = packed["mtg-deckbuilding/SKILL.md"].decode()
    for needle in ("analyze.py DECK_ID", "pip install -r requirements.txt", "check_list.py -",
                   "tags.py DECK_ID"):
        assert needle in skill, needle

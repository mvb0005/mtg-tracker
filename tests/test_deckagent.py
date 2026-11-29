"""Asking Claude for deck changes: every arm runs on the request and posts
suggestions through the skill's helpers, never touching the deck. The Anthropic client is faked;
no test spends money or reaches the network."""

import json
from types import SimpleNamespace

import pytest
from anthropic.lib.tools import ToolError

from mtgtracker import db, deckagent
from tests.test_api import person
from tests.test_api import scryfall_api as _scryfall_api
from tests.test_api import world as _world
from tests.test_multiuser import two_users  # noqa: F401

world, scryfall_api = _world, _scryfall_api
# Colorless, in the fixture cache, not on Keen Engineering's (mono-blue) list.
ANGEL, LYRA = "Endless Atlas", "Herald's Horn"
WHITE = "Angel of Vitality"  # outside Keen's colors


@pytest.fixture(autouse=True)
def configured(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("AGENT_ARMS", "claude-sonnet-5-5:medium")  # one arm unless a test fans out
    monkeypatch.delenv("AGENT_MONTHLY_CAP_CENTS", raising=False)
    monkeypatch.delenv("AGENT_DAILY_RUNS", raising=False)
    # Prices never download the bulk file in tests.
    common = deckagent.skill("_common")
    monkeypatch.setattr(common, "_prices", {"names": {"endless atlas": 0.27, "heralds horn": 3.5},
                                            "faces": {}})


def _usage(i=1000, o=200, read=0, write=0):
    return SimpleNamespace(input_tokens=i, output_tokens=o, cache_read_input_tokens=read,
                           cache_creation_input_tokens=write)


def _message(text="", stop="end_turn", model="claude-opus-5-5", usage=None):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)] if text else [],
                           stop_reason=stop, model=model, usage=usage or _usage())


class FakeClient:
    """`script` is a list of turns: a list of (tool, input) calls, or the
    closing text; or {model: script} for several arms. Tool results (or
    ToolError text) land in `results`, each arm's arguments in `calls`."""

    def __init__(self, script):
        self.script, self.results, self.kwargs, self.calls = script, [], None, {}
        self.beta = SimpleNamespace(messages=SimpleNamespace(tool_runner=self._runner))

    def _runner(self, **kwargs):
        self.kwargs = self.calls[kwargs["model"]] = kwargs
        tools = {t.name: t for t in kwargs["tools"]}
        script = self.script[kwargs["model"]] if isinstance(self.script, dict) else self.script

        def run():
            for turn in script:
                if isinstance(turn, str):
                    yield _message(turn, model=kwargs["model"])
                    return
                yield _message(stop="tool_use", model=kwargs["model"])
                for name, args in turn:
                    try:
                        self.results.append((name, tools[name].call(args)))
                    except ToolError as exc:
                        self.results.append((name, f"ERROR {exc.content}"))
        return run()


def _queue(world, request="More lifegain please.", user=1, deck=None):
    conn = db.connect(world["db_path"])
    request_id = deckagent.start(conn, deck or world["keen"], user, request)
    conn.close()
    return request_id


def _first_run(world, request_id):
    conn = db.connect(world["db_path"])
    run = deckagent.get(conn, request_id)["runs"][0]
    conn.close()
    return {**run, "suggested": run["proposed"]}


def _run(world, script, **kw):
    request_id = _queue(world, **kw)
    client = FakeClient(script)
    deckagent.run_request(world["db_path"], request_id, client=client)
    return _first_run(world, request_id), client


def _deck_rows(world, deck_id):
    conn = db.connect(world["db_path"])
    out = (
        [tuple(r) for r in conn.execute(
            "SELECT lot_id, equipped FROM deck_cards WHERE deck_id = ? ORDER BY 1", (deck_id,))],
        [tuple(r) for r in conn.execute("SELECT card_name FROM deck_wants WHERE deck_id = ? ORDER BY 1",
                                        (deck_id,))],
        conn.execute("SELECT version FROM decks WHERE id = ?", (deck_id,)).fetchone()[0],
    )
    conn.close()
    return out


def test_a_run_posts_suggestions_and_leaves_the_deck_alone(world, scryfall_api):
    keen = world["keen"]
    before = _deck_rows(world, keen)
    row, client = _run(world, [
        [("card_text", {"names": [ANGEL]}), ("check_list", {"adds": [ANGEL], "cuts": ["Counterspell"]})],
        [("post_suggestions", {"theme": "Lifegain", "items": [
            {"name": ANGEL, "replaces": "counterspell", "reason": "Lifegain payoff.",
             "replaces_reason": None},
            {"name": LYRA, "replaces": None, "reason": "Big lifelink flier.", "replaces_reason": None},
        ]})],
        "Suggested two lifegain cards.",
    ])
    assert row["status"] == "done", row
    assert row["suggested"] == 2
    assert row["summary"] == "Suggested two lifegain cards."
    assert row["turns"] == 3
    assert row["tool_calls"] == 3
    assert row["cost_microusd"] == 3 * deckagent.cost_microusd(row["model"], _usage())
    text = dict(client.results)
    assert ANGEL in text["card_text"]
    assert "commander:" in text["card_text"]
    assert "ramp:" in text["check_list"]
    assert text["post_suggestions"] == "Posted 2."
    assert _deck_rows(world, keen) == before

    conn = db.connect(world["db_path"])
    posted = conn.execute("SELECT card_name, cut_card_name, theme, price_cents, agent_run_id"
                          " FROM deck_suggestions WHERE agent_run_id = ? ORDER BY id",
                          (row["id"],)).fetchall()
    conn.close()
    assert [tuple(r) for r in posted] == [
        (ANGEL, "Counterspell", "Lifegain", 27, row["id"]), (LYRA, None, "Lifegain", 350, row["id"]),
    ]


def test_the_request_carries_the_deck_the_arm_and_the_guards(world, scryfall_api):
    row, client = _run(world, ["Nothing to add."])
    kw = client.kwargs
    assert (kw["model"], kw["output_config"]["effort"]) == (row["model"], row["effort"])
    assert kw["output_config"]["task_budget"]["total"] == deckagent.TASK_BUDGET
    assert kw["max_iterations"] == deckagent.MAX_ITERATIONS
    deck_block, ask_block = kw["messages"][0]["content"]
    assert "Keen" in deck_block["text"]
    assert "Counterspell" in deck_block["text"]
    for word in ("owned", "not owned", "in this deck"):  # ownership stays out of the prompt
        assert word not in deck_block["text"]
    assert "who_owns" not in [t.name for t in kw["tools"]]
    assert ask_block["text"].endswith("More lifegain please.")
    assert "Fundamentals checklist" in kw["system"][0]["text"]  # SKILL.md section 2
    if row["model"] in deckagent.FALLBACK_MODELS:
        assert kw["fallbacks"] == "default"
        assert deckagent.FALLBACK_BETA in kw["betas"]
    else:
        assert "fallbacks" not in kw
    assert row["status"] == "done"
    assert row["suggested"] == 0


def test_tool_schemas_are_strict(world, scryfall_api):
    conn = db.connect(world["db_path"])
    deck = {"identity": "U", "counts": {}, "commander": None}
    tools, http = deckagent.make_tools(conn, 0, world["keen"], 1, deck,
                                       {"tool_calls": 0})
    http.close()
    conn.close()

    def closed(schema):
        if schema.get("type") == "object":
            assert schema.get("additionalProperties") is False, schema
        for value in schema.values():
            for sub in value if isinstance(value, list) else [value]:
                if isinstance(sub, dict):
                    closed(sub)

    for tool in tools:
        spec = tool.to_dict()
        assert spec["strict"] is True
        closed(spec["input_schema"])


def test_a_bad_batch_posts_nothing_and_says_why(world, scryfall_api):
    row, client = _run(world, [
        [("post_suggestions", {"theme": "T", "items": [
            {"name": ANGEL, "replaces": None, "reason": "x", "replaces_reason": None},
            {"name": "Not A Real Card", "replaces": None, "reason": "x", "replaces_reason": None},
        ]})],
        [("post_suggestions", {"theme": "T", "items": [
            {"name": ANGEL, "replaces": "Llanowar Elves", "reason": "x", "replaces_reason": None}]})],
        "Gave up.",
    ])
    first, second = (r for _, r in client.results)
    assert first.startswith("ERROR")
    assert "Not A Real Card" in first
    assert second.startswith("ERROR")
    assert "isn't on this deck's list" in second
    assert row["suggested"] == 0
    assert row["status"] == "done"


def test_failures_land_in_the_row(world, scryfall_api):
    request_id = _queue(world)

    class Broken:
        beta = SimpleNamespace(messages=SimpleNamespace(
            tool_runner=lambda **kw: iter([_message(stop="refusal")])))

    deckagent.run_request(world["db_path"], request_id, client=Broken())
    row = _first_run(world, request_id)
    assert (row["status"], row["error"]) == ("failed", "Claude declined this request.")

    request_id = _queue(world, request="again")

    def boom(**kw):
        raise RuntimeError("network down")

    deckagent.run_request(world["db_path"], request_id, client=SimpleNamespace(
        beta=SimpleNamespace(messages=SimpleNamespace(tool_runner=boom))))
    row = _first_run(world, request_id)
    assert row["status"] == "failed"
    assert "network down" in row["error"]


def test_start_guards(world, monkeypatch):
    conn = db.connect(world["db_path"])
    keen = world["keen"]
    with pytest.raises(deckagent.AgentError, match="Say what"):
        deckagent.start(conn, keen, 1, "  ")
    request_id = deckagent.start(conn, keen, 1, "first")
    with pytest.raises(deckagent.AgentLimit, match="already working"):
        deckagent.start(conn, keen, 1, "second")
    conn.execute("UPDATE agent_runs SET status = 'done', cost_microusd = 25000000 WHERE request_id = ?",
                 (request_id,))
    conn.commit()
    with pytest.raises(deckagent.AgentLimit, match="budget"):
        deckagent.start(conn, keen, 1, "over the cap")
    monkeypatch.setenv("AGENT_MONTHLY_CAP_CENTS", "5000")
    monkeypatch.setenv("AGENT_DAILY_RUNS", "1")
    with pytest.raises(deckagent.AgentLimit, match="last day"):
        deckagent.start(conn, keen, 1, "too many")
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(deckagent.AgentError, match="isn't set up"):
        deckagent.start(conn, keen, 1, "off")
    conn.close()


def test_arms_and_costs(monkeypatch):
    monkeypatch.setenv("AGENT_ARMS", "claude-haiku-5-5:low, claude-sonnet-5-5")
    assert deckagent.arms() == [("claude-haiku-5-5", "low"), ("claude-sonnet-5-5", "medium")]
    monkeypatch.setenv("AGENT_ARMS", "gpt-5:high")
    with pytest.raises(ValueError, match="unknown arm"):
        deckagent.arms()
    # Sonnet 5.5: $2 in, $10 out, $0.10 cache reads, writes at 1.25x input.
    assert deckagent.cost_microusd("claude-sonnet-5-5", _usage(1000, 100, read=10000, write=2000)) == (
        2000 + 1000 + 1000 + 5000)
    # Haiku's long-prompt rate past 100K tokens.
    assert deckagent.cost_microusd("claude-haiku-5-5", _usage(120_000, 0)) == 60_000


def test_arm_stats_score_runs_by_the_owners_votes(world, scryfall_api):
    row, _ = _run(world, [
        [("post_suggestions", {"theme": "T", "items": [
            {"name": ANGEL, "replaces": None, "reason": "x", "replaces_reason": None},
            {"name": LYRA, "replaces": None, "reason": "y", "replaces_reason": None}]})],
        "Done.",
    ])
    owner = person(world)
    ids = [s["id"] for s in owner.get(f"/api/v1/decks/{world['keen']}/suggestions").json()["suggestions"]
           if s["card_name"] in (ANGEL, LYRA)]
    for sid, vote in zip(ids, ("up", "down"), strict=True):
        resp = owner.post(f"/api/v1/decks/{world['keen']}/suggestions/{sid}/vote", json={"vote": vote})
        assert resp.status_code == 200
    conn = db.connect(world["db_path"])
    stats = {s["arm"]: s for s in deckagent.arm_stats(conn)}
    conn.close()
    arm = stats[row["arm"]]
    assert (arm["runs"], arm["suggested"], arm["good"], arm["bad"], arm["hit_rate"]) == (1, 2, 1, 1, 0.5)


# -- the web -------------------------------------------------------------------

def _owner(world, user_id=1):
    client = person(world, user_id)
    spawned = []
    client.app.state.agent_spawn = lambda path, request_id: spawned.append(request_id)
    return client, spawned


def test_the_owner_asks_and_the_page_follows_the_run(world, scryfall_api):
    keen = world["keen"]
    client, spawned = _owner(world)
    page = client.get(f"/decks/{keen}/suggestions")
    assert f'action="/decks/{keen}/ask"' in page.text
    assert "Ask Claude" in client.get(f"/decks/{keen}").text

    resp = client.post(f"/decks/{keen}/ask", data={"request": "More lifegain"}, follow_redirects=False)
    assert resp.status_code == 303
    assert "notice=" in resp.headers["location"]
    assert len(spawned) == 1
    run_id = spawned[0]
    page = client.get(f"/decks/{keen}/suggestions").text
    assert f'data-poll="/decks/{keen}/ask/{run_id}"' in page
    assert "ask-form" not in page
    assert client.get(f"/decks/{keen}/ask/{run_id}").json()["status"] == "running"

    again = client.post(f"/decks/{keen}/ask", data={"request": "More"}, follow_redirects=False)
    assert "already+working" in again.headers["location"]
    assert len(spawned) == 1

    deckagent.run_request(world["db_path"], run_id, client=FakeClient(["Nothing needed."]))
    assert client.get(f"/decks/{keen}/ask/{run_id}").json()["status"] == "done"
    page = client.get(f"/decks/{keen}/suggestions").text
    assert "Nothing needed." in page
    assert "ask-form" in page

    conn = db.connect(world["db_path"])
    audit = conn.execute(
        "SELECT summary_json FROM audit_log WHERE action = 'ask' ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    assert "Asked Claude: More lifegain" in audit[0]


def test_friends_cant_ask_or_peek(world, scryfall_api):
    keen = world["keen"]
    owner, _ = _owner(world)
    owner.post(f"/decks/{keen}/ask", data={"request": "x"}, follow_redirects=False)
    friend, spawned = _owner(world, world["friend"].id)
    assert friend.post(f"/decks/{keen}/ask", data={"request": "x"}, follow_redirects=False).status_code == 403
    assert friend.get(f"/decks/{keen}/ask/1").status_code == 403
    assert friend.get("/agent/runs").status_code == 403
    assert spawned == []
    report = owner.get("/agent/runs")
    assert report.status_code == 200
    assert "Keen" in report.text


def test_off_without_a_key(world, scryfall_api, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    keen = world["keen"]
    client, spawned = _owner(world)
    assert "ask-form" not in client.get(f"/decks/{keen}/suggestions").text
    assert "Ask Claude</a>" not in client.get(f"/decks/{keen}").text
    resp = client.post(f"/decks/{keen}/ask", data={"request": "x"}, follow_redirects=False)
    assert "error=" in resp.headers["location"]
    assert spawned == []


def _cached_prefix(kw):
    """What the prompt cache keys on, up to each breakpoint, as bytes."""
    tools = json.dumps([t.to_dict() for t in kw["tools"]], sort_keys=True)
    system = json.dumps(kw["system"], sort_keys=True)
    deck = kw["messages"][0]["content"][0]
    return tools, system, deck["text"]


def test_runs_share_the_cached_prefix_byte_for_byte(world, scryfall_api, monkeypatch):
    monkeypatch.setenv("AGENT_ARMS", "claude-sonnet-5-5:medium")
    _, one = _run(world, [[("post_suggestions", {"theme": "T", "items": [
        {"name": ANGEL, "replaces": None, "reason": "x", "replaces_reason": None}]})], "Done."])
    _, two = _run(world, ["Done."], request="Something else entirely.")
    kw1, kw2 = one.kwargs, two.kwargs
    # Breakpoints: after the system prompt (covers tools too), after the deck
    # block, and the automatic one on the growing tail. All 5-minute.
    assert kw1["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert kw1["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in kw1["messages"][0]["content"][1]
    assert kw1["cache_control"] == {"type": "ephemeral"}
    # Same deck, different request, and the first run's suggestion now in
    # flight: tools, system and the deck block are identical; only the tail moved.
    assert _cached_prefix(kw1) == _cached_prefix(kw2)
    assert kw1["messages"][0]["content"][1] != kw2["messages"][0]["content"][1]
    assert ANGEL in kw2["messages"][0]["content"][1]["text"]
    for key in ("model", "output_config", "betas", "max_tokens", "fallbacks"):
        assert kw1.get(key) == kw2.get(key)
    # A different deck still shares tools and system.
    conn = db.connect(world["db_path"])
    friend = conn.execute("SELECT id FROM decks WHERE id != ? AND owner_id = 1 LIMIT 1",
                          (world["keen"],)).fetchone()
    conn.close()
    if friend:
        _, three = _run(world, ["Done."], deck=friend[0])
        assert _cached_prefix(three.kwargs)[:2] == _cached_prefix(kw1)[:2]
        assert _cached_prefix(three.kwargs)[2] != _cached_prefix(kw1)[2]


def test_claudes_suggestions_say_so_and_accepts_follow_the_live_change(world, scryfall_api):
    from mtgtracker import deckmods
    keen = world["keen"]
    row, _ = _run(world, [[("post_suggestions", {"theme": "T", "items": [
        {"name": ANGEL, "replaces": "Counterspell", "reason": "x", "replaces_reason": None}]})], "Done."])
    owner = person(world)
    assert "from Claude" in owner.get(f"/decks/{keen}/suggestions").text
    sid = next(s["id"] for s in owner.get(f"/api/v1/decks/{keen}/suggestions").json()["suggestions"]
               if s["card_name"] == ANGEL)
    assert owner.post(f"/api/v1/decks/{keen}/suggestions/{sid}/accept").status_code == 200
    conn = db.connect(world["db_path"])
    stats = {s["arm"]: s for s in deckagent.arm_stats(conn)}[row["arm"]]
    assert (stats["accepted"], stats["good"]) == (1, 1)
    change_id = conn.execute("SELECT change_id FROM deck_suggestions WHERE id = ?", (sid,)).fetchone()[0]
    deckmods.remove_change(conn, keen, change_id)  # undone on the Modify page: open again
    stats = {s["arm"]: s for s in deckagent.arm_stats(conn)}[row["arm"]]
    conn.close()
    assert (stats["accepted"], stats["good"], stats["decided"]) == (0, 0, 0)


def test_every_arm_answers_the_same_request_and_shared_picks_score_each(world, scryfall_api, monkeypatch):
    monkeypatch.setenv("AGENT_ARMS", "claude-opus-5-5:medium,claude-sonnet-5-5:medium,claude-haiku-5-5:low")
    keen = world["keen"]
    angel = {"name": ANGEL, "replaces": "Counterspell", "reason": "Lifegain payoff.", "replaces_reason": None}
    client = FakeClient({
        "claude-opus-5-5": [[("post_suggestions", {"theme": "Opus", "items": [
            angel, {"name": LYRA, "replaces": None, "reason": "Flier.",
             "replaces_reason": None}]})], "Two picks."],
        "claude-sonnet-5-5": [[("post_suggestions", {"theme": "Sonnet", "items": [
            {**angel, "replaces": "counterspell", "reason": "Gains life.",
             "replaces_reason": None}]})], "One pick."],
        "claude-haiku-5-5": ["Nothing to change."],
    })
    request_id = _queue(world)
    deckagent.run_request(world["db_path"], request_id, client=client)

    # Each arm saw the same snapshot, though some posted before others started.
    sent = [client.calls[m]["messages"] for m in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")]
    assert sent[0] == sent[1] == sent[2]
    assert client.calls["claude-haiku-5-5"]["output_config"]["effort"] == "low"
    # Whichever arm posted Angel second still hears "Posted", not "already suggested".
    assert sorted(r for name, r in client.results if name == "post_suggestions") == ["Posted 1.", "Posted 2."]

    conn = db.connect(world["db_path"])
    req = deckagent.get(conn, request_id)
    assert req["status"] == "done"
    assert req["suggested"] == 2  # Angel once, though two arms picked it
    by_model = {r["model"]: r for r in req["runs"]}
    assert {m: r["proposed"] for m, r in by_model.items()} == {
        "claude-opus-5-5": 2, "claude-sonnet-5-5": 1, "claude-haiku-5-5": 0}
    assert [p["reason"] for p in by_model["claude-sonnet-5-5"]["picks"]] == ["Gains life."]
    assert req["cost_microusd"] == sum(r["cost_microusd"] for r in req["runs"])
    names = [r[0] for r in conn.execute("SELECT card_name FROM deck_suggestions WHERE deck_id = ?"
                                        " AND agent_run_id IS NOT NULL ORDER BY id", (keen,))]
    conn.close()
    assert sorted(names) == sorted([ANGEL, LYRA])

    owner = person(world)
    page = owner.get(f"/decks/{keen}/suggestions").text
    for text in ("opus-5-5", "haiku-5-5</strong> (low)", "Gains life."):
        assert text in page
    sid = next(s["id"] for s in owner.get(f"/api/v1/decks/{keen}/suggestions").json()["suggestions"]
               if s["card_name"] == ANGEL)
    assert owner.post(f"/api/v1/decks/{keen}/suggestions/{sid}/vote", json={"vote": "up"}).status_code == 200
    conn = db.connect(world["db_path"])
    stats = {s["arm"]: s for s in deckagent.arm_stats(conn)}
    conn.close()
    assert (stats["claude-opus-5-5:medium"]["good"], stats["claude-opus-5-5:medium"]["decided"]) == (1, 1)
    assert (stats["claude-sonnet-5-5:medium"]["good"], stats["claude-sonnet-5-5:medium"]["shared"]) == (1, 1)
    assert stats["claude-haiku-5-5:low"]["suggested"] == 0


def test_off_color_cards_are_refused(world, scryfall_api):
    row, client = _run(world, [
        [("post_suggestions", {"theme": "T", "items": [
            {"name": WHITE, "replaces": None, "reason": "x", "replaces_reason": None},
            {"name": ANGEL, "replaces": None, "reason": "y", "replaces_reason": None}]})],
        "Done.",
    ])
    (_, result), = client.results
    assert result.startswith("ERROR")
    assert f"{WHITE} is outside the deck's colors (W)" in result
    assert row["suggested"] == 0


def test_a_failed_haiku_run_falls_back_to_sonnet(world, scryfall_api, monkeypatch):
    monkeypatch.setenv("AGENT_ARMS", "claude-haiku-5-5:medium")
    monkeypatch.setenv("AGENT_FALLBACK", "claude-sonnet-5-5:medium")
    calls = []

    def runner(**kw):
        calls.append(kw["model"])
        if kw["model"] == "claude-haiku-5-5":
            return iter([_message(stop="refusal", model=kw["model"])])
        return FakeClient([[("post_suggestions", {"theme": "T", "items": [
            {"name": ANGEL, "replaces": None, "reason": "x",
             "replaces_reason": None}]})], "Sonnet did it."])._runner(**kw)

    request_id = _queue(world)
    deckagent.run_request(world["db_path"], request_id, client=SimpleNamespace(
        beta=SimpleNamespace(messages=SimpleNamespace(tool_runner=runner))))
    conn = db.connect(world["db_path"])
    req = deckagent.get(conn, request_id)
    conn.close()
    assert calls == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    haiku, sonnet = req["runs"]
    assert (haiku["status"], haiku["error"]) == ("failed", "Claude declined this request.")
    assert (sonnet["status"], sonnet["fallback_for"], sonnet["proposed"]) == ("done", haiku["id"], 1)
    assert req["status"] == "done"
    assert req["suggested"] == 1
    page = person(world).get(f"/decks/{world['keen']}/suggestions").text
    assert "(fallback)" in page


def test_no_fallback_when_haiku_succeeds_or_none_is_set(world, scryfall_api, monkeypatch):
    monkeypatch.setenv("AGENT_ARMS", "claude-haiku-5-5:medium")
    _, client = _run(world, ["Nothing to change."])
    assert list(client.calls) == ["claude-haiku-5-5"]
    monkeypatch.setenv("AGENT_FALLBACK", "")
    assert deckagent.fallback() is None

    class Broken:
        beta = SimpleNamespace(messages=SimpleNamespace(
            tool_runner=lambda **kw: iter([_message(stop="refusal")])))

    request_id = _queue(world, request="again")
    deckagent.run_request(world["db_path"], request_id, client=Broken())
    conn = db.connect(world["db_path"])
    assert len(deckagent.get(conn, request_id)["runs"]) == 1
    conn.close()


def test_generate_more_reruns_the_request_for_different_cards(world, scryfall_api):
    keen = world["keen"]
    owner, spawned = _owner(world)
    owner.post(f"/decks/{keen}/ask", data={"request": "More card draw"}, follow_redirects=False)
    first = spawned[0]
    one = FakeClient([[("post_suggestions", {"theme": "Draw", "items": [
        {"name": ANGEL, "replaces": None, "reason": "x", "replaces_reason": None}]})], "One card."])
    deckagent.run_request(world["db_path"], first, client=one)
    page = owner.get(f"/decks/{keen}/suggestions").text
    assert f'action="/decks/{keen}/ask/{first}/more"' in page
    assert deckagent.MORE not in one.kwargs["messages"][0]["content"][1]["text"]

    resp = owner.post(f"/decks/{keen}/ask/{first}/more", follow_redirects=False)
    assert "notice=" in resp.headers["location"]
    second = spawned[1]
    two = FakeClient([[("post_suggestions", {"theme": "Draw", "items": [
        {"name": LYRA, "replaces": None, "reason": "y", "replaces_reason": None}]})], "Another."])
    deckagent.run_request(world["db_path"], second, client=two)
    tail = two.kwargs["messages"][0]["content"][1]["text"]
    assert tail.endswith("More card draw\n\n" + deckagent.MORE)
    assert ANGEL in tail  # the earlier pick is listed, so it can avoid it
    # The cached prefix (tools, system, deck block) is the same as the first round's.
    assert _cached_prefix(one.kwargs) == _cached_prefix(two.kwargs)

    friend, _ = _owner(world, world["friend"].id)
    assert friend.post(f"/decks/{keen}/ask/{first}/more", follow_redirects=False).status_code == 403
    other = owner.post(f"/decks/{world['friend_deck']}/ask/{first}/more", follow_redirects=False)
    assert other.status_code == 403  # not their deck either


def test_a_key_with_a_carriage_return_still_works(world, scryfall_api, monkeypatch):
    import anthropic
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test\r")
    seen = {}

    class Recording:
        def __init__(self, api_key=None, **kw):
            seen["key"] = api_key
            self.beta = FakeClient(["Done."]).beta

    monkeypatch.setattr(anthropic, "Anthropic", Recording)
    request_id = _queue(world)
    deckagent.run_request(world["db_path"], request_id)
    assert seen["key"] == "sk-test"


def test_progress_shows_what_each_run_is_doing(world, scryfall_api):
    keen = world["keen"]
    owner, spawned = _owner(world)
    owner.post(f"/decks/{keen}/ask", data={"request": "More draw"}, follow_redirects=False)
    request_id = spawned[0]
    conn = db.connect(world["db_path"])
    run_id = deckagent.get(conn, request_id)["runs"][0]["id"]
    conn.close()
    deckagent.note(run_id, "Searching Scryfall: o:draw t:artifact")
    assert deckagent.describe("search_cards", {"query": "x"}) is None  # the tool notes what it sends
    deckagent.note(run_id, deckagent.describe("post_suggestions", {"theme": "Draw", "items": [{}, {}]}))
    status = owner.get(f"/decks/{keen}/ask/{request_id}").json()
    assert status["runs"][0]["steps"] == [
        "Searching Scryfall: o:draw t:artifact", "Posting 2 suggestions: Draw"]
    assert status["elapsed"] >= 0
    page = owner.get(f"/decks/{keen}/suggestions").text
    assert "Searching Scryfall: o:draw t:artifact" in page
    assert 'data-busy="Asking Claude…"' not in page  # no form while it runs

    client = FakeClient([[("card_text", {"names": [ANGEL, LYRA, "Sol Ring", "Island"]})], "Done."])
    deckagent.run_request(world["db_path"], request_id, client=client)
    assert deckagent.steps(run_id) == []  # cleared once the run is over
    assert deckagent.describe("card_text", {"names": ["A", "B", "C", "D", "E"]}) == (
        "Reading card text: A · B · C · D · E")  # every card, not "and 2 more"
    assert deckagent.describe("check_list", {"adds": ["A"], "cuts": ["B"]}) == "Checking the list with 1 swap"
    assert 'data-busy="Asking Claude…"' in owner.get(f"/decks/{keen}/suggestions").text


def test_usage_details_and_steps_outlive_the_run(world, scryfall_api):
    keen = world["keen"]
    _row, _ = _run(world, [
        [("search_cards", {"query": "o:draw", "order": "edhrec", "limit": 5})],
        [("post_suggestions", {"theme": "T", "items": [{"name": ANGEL, "replaces": None, "reason": "x",
         "replaces_reason": None}]})],
        "All done here.",
    ])
    conn = db.connect(world["db_path"])
    req = deckagent.latest_for(conn, keen)
    conn.close()
    run = req["runs"][0]
    assert run["steps"][0] == "Reading the deck and your notes"
    assert any(s.startswith("Searching Scryfall: o:draw") for s in run["steps"])
    assert run["steps"][-1].startswith("Posting 1 suggestion")
    page = person(world).get(f"/decks/{keen}/suggestions").text
    for text in ("Usage and steps", "What it did", "Tool calls", "All done here.", "From Claude:",
                 'Searching Scryfall: <a href="https://scryfall.com/search?q=o%3Adraw'):
        assert text in page
    # A second request puts the first under "Earlier requests", details and all.
    _run(world, ["Nothing else."], request="Another thing")
    page = person(world).get(f"/decks/{keen}/suggestions").text
    assert "Earlier requests (1)" in page
    assert "More lifegain please." in page.split("Earlier requests", 1)[1]


def test_small_costs_read_in_tenths_of_a_cent():
    from mtgtracker.web.app import usd_micro
    assert usd_micro(4_133) == "$0.004"
    assert usd_micro(244_193) == "$0.244"
    assert usd_micro(0) == "$0.000"
    assert usd_micro(25_000_000) == "$25.00"


def test_summaries_render_bold_and_nothing_else():
    from mtgtracker.web.app import bold_only
    assert str(bold_only("**Mana Leak** for <b>Sol Ring</b> & more")) == (
        "<strong>Mana Leak</strong> for &lt;b&gt;Sol Ring&lt;/b&gt; &amp; more")


def test_steps_link_to_scryfall():
    from mtgtracker.web.app import step_links
    assert str(step_links("Searching Scryfall: o:draw <x>")) == (
        'Searching Scryfall: <a href="https://scryfall.com/search?q=o%3Adraw%20%3Cx%3E" target="_blank"'
        ' rel="noopener">o:draw &lt;x&gt;</a>')
    linked = str(step_links("Reading card text: Sol Ring, Mana Leak and 3 more"))
    assert linked.startswith('Reading card text: <a href="https://scryfall.com/search?q=%21%22Sol%20Ring%22"')
    assert linked.endswith(">Mana Leak</a> and 3 more")
    assert str(step_links("Checking the list")) == "Checking the list"


def test_a_restart_settles_runs_it_cut_off(world, scryfall_api):
    from mtgtracker.web.app import create_app
    keen = world["keen"]
    request_id = _queue(world)
    conn = db.connect(world["db_path"])
    run_id = deckagent.get(conn, request_id)["runs"][0]["id"]
    conn.execute("UPDATE agent_runs SET status = 'running' WHERE id = ?", (run_id,))
    conn.commit()
    with pytest.raises(deckagent.AgentLimit, match="already working"):
        deckagent.start(conn, keen, 1, "again")
    conn.close()
    create_app(world["db_path"])  # what a deploy's new pod does on start
    conn = db.connect(world["db_path"])
    run = deckagent.get(conn, request_id)["runs"][0]
    assert (run["status"], run["error"]) == ("failed", "Interrupted by a restart; ask again.")
    assert deckagent.start(conn, keen, 1, "again")  # the deck isn't locked any more
    conn.close()


def test_step_cards_keep_commas_and_show_on_hover(world, scryfall_api):
    from mtgtracker.web.app import step_parts
    part = step_parts(deckagent.describe("card_text", {"names": ["Kozilek, Butcher of Truth", ANGEL]}))
    assert [c["card_name"] for c in part["cards"]] == ["Kozilek, Butcher of Truth", ANGEL]
    assert part["cards"][0]["url"].startswith("https://scryfall.com/search?q=%21%22Kozilek%2C")
    old = step_parts("Reading card text: Sol Ring, Mana Leak and 3 more")  # a step saved before
    assert [c["card_name"] for c in old["cards"]] == ["Sol Ring", "Mana Leak"]
    assert old["more"] == " and 3 more"
    assert step_parts("Searching Scryfall: o:draw")["url"].endswith("q=o%3Adraw")
    assert step_parts("Checking the list") == {"kind": "text", "text": "Checking the list"}

    keen = world["keen"]
    _run(world, [
        [("card_text", {"names": [ANGEL, LYRA]})],
        [("post_suggestions", {"theme": "T", "items": [
            {"name": ANGEL, "replaces": "Counterspell", "reason": "Lifegain.",
             "replaces_reason": "Counterspell's UU is hard to cast early here."}]})],
        "Done.",
    ])
    page = person(world).get(f"/decks/{keen}/suggestions").text
    assert 'class="step-card"' in page
    assert "data-card=" in page.split("What it did", 1)[1]
    assert "Why cut Counterspell:" in page
    assert "UU is hard to cast early here." in page


SAHEELI, RED = "Saheeli, the Sun's Brilliance", "Abrade"


def _propose(replaces="Misleading Signpost"):
    return ("propose_commander", {"name": SAHEELI, "replaces": replaces, "theme": "Saheeli rebuild",
                                  "reason": "Copies the deck's artifacts.", "replaces_reason": "Slow."})


def _red():
    return ("post_suggestions", {"theme": "Saheeli rebuild", "items": [
        {"name": RED, "replaces": "Pull from Tomorrow", "reason": "Removal.", "replaces_reason": None}]})


def test_a_new_commander_is_a_suggestion_and_opens_its_colors(world, scryfall_api):
    keen = world["keen"]
    before = _deck_rows(world, keen)
    row, client = _run(world, [[_red()], [_propose()], [_red(), ("check_list", {"adds": [], "cuts": []}),
                                                         ("check_list", {"adds": [SAHEELI],
                                                                         "cuts": ["Misleading Signpost"]})],
                               "Rebuilt for Saheeli."])
    refused, proposed, posted, checked, counted_in = (r for _, r in client.results)
    assert f"{RED} is outside the deck's colors (R)" in refused
    assert proposed.startswith("Posted 1.")
    assert "(colors UR)" in proposed
    assert posted == "Posted 1."
    assert checked.startswith(f"Counted with the proposed commander {SAHEELI} in for Misleading Signpost.")
    assert "outside the commander's colors" not in checked
    assert "Not on the list" not in checked
    assert "101 cards" not in checked
    assert counted_in.split("\n\n", 1)[1] == checked.split("\n\n", 1)[1]  # same list either way
    assert _deck_rows(world, keen) == before  # suggestions only
    assert row["suggested"] == 2

    owner = person(world)
    page = owner.get(f"/decks/{keen}/suggestions").text
    assert "new commander" in page
    assert "the commander instead of Sai, Master Thopterist" in page
    rows = owner.get(f"/api/v1/decks/{keen}/suggestions").json()["suggestions"]
    sah = next(s for s in rows if s["card_name"] == SAHEELI)
    assert sah["as_commander"]
    assert sah["cut_card_name"] == "Misleading Signpost"
    assert not next(s for s in rows if s["card_name"] == RED)["as_commander"]

    from mtgtracker import deckmods
    assert owner.post(f"/api/v1/decks/{keen}/suggestions/{sah['id']}/accept").status_code == 200
    assert "new commander" in owner.get(f"/decks/{keen}/modify").text
    conn = db.connect(world["db_path"])
    deckmods.apply_changes(conn, keen)
    commander = conn.execute("SELECT commander FROM decks WHERE id = ?", (keen,)).fetchone()[0]
    wants = [r[0] for r in conn.execute("SELECT card_name FROM deck_wants WHERE deck_id = ?", (keen,))]
    conn.close()
    assert commander == SAHEELI
    assert SAHEELI in wants


def test_a_commander_must_be_a_legendary_creature_and_not_dismissed(world, scryfall_api):
    _, client = _run(world, [[("propose_commander", {
        "name": ANGEL, "replaces": None, "theme": "T", "reason": "x", "replaces_reason": None})], "No."])
    (_, result), = client.results
    assert result.startswith("ERROR")
    assert "isn't a legendary creature" in result

    _, client = _run(world, [[_propose(replaces="Sai, Master Thopterist")], "No."], request="Swap Sai")
    (_, result), = client.results
    assert result.startswith("ERROR")
    assert "Keep Sai, Master Thopterist in the 99" in result

    keen = world["keen"]
    _run(world, [[_propose()], "Posted."], request="Saheeli please")
    owner = person(world)
    sid = next(s["id"] for s in owner.get(f"/api/v1/decks/{keen}/suggestions").json()["suggestions"]
               if s["card_name"] == SAHEELI)
    assert owner.post(f"/api/v1/decks/{keen}/suggestions/{sid}/dismiss").status_code == 200
    _, client = _run(world, [[_propose(), _red()], "Again."], request="Saheeli again")
    (_, again), (_, red) = client.results
    assert again.startswith("ERROR")
    assert "dismissed" in again
    assert "outside the deck's colors" in red  # still building for Sai


def test_two_new_commanders_cant_apply_together(world, scryfall_api):
    from mtgtracker import deckmods, suggestions
    keen = world["keen"]
    conn = db.connect(world["db_path"])
    with pytest.raises(suggestions.SuggestionError, match="one new commander"):
        suggestions.create(conn, keen, [{"name": SAHEELI, "as_commander": True},
                                        {"name": "Rhystic Study", "as_commander": True}], suggested_by=1)
    with pytest.raises(suggestions.SuggestionError, match="legendary creature"):
        suggestions.create(conn, keen, [{"name": "Rhystic Study", "as_commander": True}], suggested_by=1)
    sid, = suggestions.create(conn, keen, [{"name": SAHEELI, "as_commander": True}],
                              suggested_by=1)["created"]
    suggestions.accept(conn, keen, sid)
    change = deckmods.add_planned_card(conn, keen, "Rhystic Study", None)
    conn.execute("UPDATE deck_changes SET as_commander = 1 WHERE id = ?", (change,))
    conn.commit()
    with pytest.raises(deckmods.ChangeError, match="more than one"):
        deckmods.apply_changes(conn, keen)
    conn.close()


def test_deck_history_lists_versions_and_their_swaps(world, scryfall_api):
    owner = person(world)
    keen = world["keen"]
    resp = owner.post(f"/api/v1/decks/{keen}/changes", json={
        "adds": [{"name": "Rhystic Study"}], "cuts": [{"name": "Pull from Tomorrow"}], "note": "More draw",
        "expect_version": 1})
    assert resp.status_code == 200, resp.text
    _, client = _run(world, [[("deck_history", {"limit": 5})], "Read it."])
    (_, history), = client.results
    newest, *older = history.split("\nv")
    assert newest.startswith("v2 (")
    assert ": More draw" in newest
    assert "+1 Rhystic Study; -1 Pull from Tomorrow" in newest
    assert older
    assert older[-1].startswith("1 (")

import json

from mtgtracker.web import milestones


def test_milestones_page_lists_every_release_newest_first(client):
    data = json.loads(milestones.PATH.read_text(encoding="utf-8"))
    html = client.get("/milestones").text
    assert 'href="/milestones" aria-current="page"' in html
    positions = [html.index(r["name"].replace("'", "&#39;")) for r in data["releases"]]
    assert positions == sorted(positions), "newest first, as in the file"
    assert f"{data['total']['commits']}</div>" in html


def test_milestones_json_adds_up():
    data = json.loads(milestones.PATH.read_text(encoding="utf-8"))
    releases = data["releases"]
    assert sum(r["commits"] for r in releases) == data["total"]["commits"]
    for r in releases:
        assert r["highlights"]
        assert r["tagline"]
        assert r["ai"]["claudeCommits"] <= r["commits"]
        assert sum(r["byRepo"].values()) == r["commits"]
        assert r["from"] <= r["to"]


def test_short_numbers():
    assert milestones.short(999) == "999"
    assert milestones.short(666_853) == "667k"
    assert milestones.short(1_527_651) == "1.5M"
    assert milestones.short(1_761_000_494) == "1.8B"

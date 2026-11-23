"""A person's own agent: a system user scoped to them (agent_of), credentials
they mint on /profile (Cloudflare service tokens, shown once), and the
deckbuilding skill download."""

import io
import json
import os
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from mtgtracker import cloudflare, db, skillpack, users
from mtgtracker.services import agents
from mtgtracker.web.app import create_app
from mtgtracker.web.auth import DEV_COOKIE, AuthConfig
from tests.conftest import install_transport
from tests.test_multiuser import two_users  # noqa: F401

CLAUDE_ID = "claude.access"
SECRET = "s3cr3t-value-never-stored-0123456789"


@pytest.fixture
def world(db_path, cache_dir, two_users):  # noqa: F811
    conn = db.connect(db_path)
    claude = users.create_system(conn, "Claude")
    users.add_credential(conn, claude.id, CLAUDE_ID, "Claude's token")
    conn.close()
    return {**two_users, "claude": claude, "db_path": db_path}


def _person(world, user_id, issuer="env", mode="dev"):
    kwargs = {} if issuer == "env" else {"agent_issuer": issuer}
    client = TestClient(create_app(world["db_path"], auth=AuthConfig(mode=mode), **kwargs))
    client.cookies.set(DEV_COOKIE, str(user_id))
    return client


def _service(world, client_id, act_for=None):
    client = TestClient(create_app(world["db_path"], auth=AuthConfig(mode="dev")))
    client.headers["X-Dev-Service"] = client_id
    if act_for is not None:
        client.headers["X-Act-For"] = str(act_for)
    return client


def _env_value(text, name):
    return next(line.split("=", 1)[1] for line in text.splitlines() if line.startswith(name + "="))


def _created_env(resp):
    assert resp.status_code == 200, resp.text
    start = resp.text.index('id="agent-env"')
    body = resp.text[resp.text.index(">", start) + 1: resp.text.index("</textarea>", start)]
    return body.replace("&#34;", '"').replace("&#39;", "'").replace("&amp;", "&")


# --- schema and scoping ----------------------------------------------------------

def test_only_a_system_user_can_be_an_agent_and_only_of_a_person(world):
    conn = db.connect(world["db_path"])
    assert world["claude"].agent_of is None
    with pytest.raises(sqlite3.IntegrityError):  # a person can't be an agent
        conn.execute("UPDATE users SET agent_of = 1 WHERE id = ?", (world["friend"].id,))
    with pytest.raises(sqlite3.IntegrityError):  # an agent of a system user
        conn.execute(
            "INSERT INTO users (display_name, created_at, kind, agent_of) VALUES ('x', 't', 'system', ?)",
            (world["claude"].id,),
        )
    with pytest.raises(users.UserError):
        users.create_system(conn, "x", agent_of=world["claude"].id)
    agent = users.agent_for(conn, world["friend"])
    assert (agent.kind, agent.agent_of, agent.display_name) == ("system", world["friend"].id, "Alex's agent")
    assert users.agent_for(conn, world["friend"]).id == agent.id  # one per person
    conn.close()


@pytest.fixture
def friend_agent(world):
    conn = db.connect(world["db_path"])
    agent = users.agent_for(conn, world["friend"])
    users.add_credential(conn, agent.id, "alex-agent.access", "test")
    conn.close()
    return "alex-agent.access"


def test_an_agent_acts_for_its_person_only(world, friend_agent):
    friend = world["friend"].id
    me = _service(world, friend_agent).get("/api/v1/me").json()  # no X-Act-For: its person
    assert me["principal"]["id"] == friend
    assert (me["actor"]["kind"], me["actor"]["agent_of"]) == ("system", friend)
    assert _service(world, friend_agent, friend).get("/api/v1/decks").status_code == 200
    other = _service(world, friend_agent, 1).get("/api/v1/decks")
    assert other.status_code == 403
    assert other.json()["error"]["message"] == "this agent acts only for Alex"
    # Not into anyone else's collection either (may_act_for).
    upload = _service(world, friend_agent, friend).post(
        "/api/v1/people/1/imports", json={"csv": "Name\nSol Ring\n", "filename": "a.csv"}
    )
    assert upload.status_code == 403
    # Claude keeps carte blanche.
    assert _service(world, CLAUDE_ID, 1).get("/api/v1/decks").status_code == 200
    assert _service(world, CLAUDE_ID, friend).get("/api/v1/decks").status_code == 200
    assert _service(world, CLAUDE_ID, 1).get("/api/v1/me").json()["actor"]["agent_of"] is None
    # ...and must still say who it acts for (the client's probe relies on this).
    assert _service(world, CLAUDE_ID).get("/api/v1/me").json()["error"]["code"] == "act_for_required"


def test_a_disabled_person_disables_their_agent(world, friend_agent):
    conn = db.connect(world["db_path"])
    users.set_disabled(conn, world["friend"].id, True)
    conn.close()
    assert _service(world, friend_agent).get("/api/v1/me").status_code == 403


# --- minting on the profile page --------------------------------------------------

def test_create_use_and_revoke_with_the_dev_issuer(world):
    friend = _person(world, world["friend"].id)
    page = friend.get("/profile").text
    assert "Create token" in page
    assert "/profile/skill.zip" in page
    resp = friend.post("/profile/agents")
    assert resp.headers["cache-control"] == "no-store"
    env = _created_env(resp)
    client_id = _env_value(env, "MTG_DEV_SERVICE")
    assert _env_value(env, "MTG_ACT_FOR") == str(world["friend"].id)
    assert _env_value(env, "MTG_BASE_URL") == "http://testserver"
    agent = _service(world, client_id)
    assert agent.get("/api/v1/me").json()["principal"]["id"] == world["friend"].id

    conn = db.connect(world["db_path"])
    cred = users.list_credentials(conn)[-1]
    row = conn.execute(
        "SELECT summary_json FROM audit_log WHERE action = 'agent_credential_create'"
    ).fetchone()
    conn.close()
    assert "Created Token #1" in row["summary_json"]
    assert "Token #1" in friend.get("/profile").text
    done = friend.post(f"/profile/agents/{cred.id}/revoke", follow_redirects=False)
    assert "notice=Revoked" in done.headers["location"]
    assert agent.get("/api/v1/me").status_code == 401
    assert "revoked" in friend.get("/profile").text


def test_the_one_time_page_offers_the_skill_with_the_token_inside(world, monkeypatch):
    import base64
    import re

    fake = FakeCloudflare()
    install_transport(monkeypatch, httpx.MockTransport(fake))
    friend = _person(world, world["friend"].id, issuer=cloudflare.CloudflareIssuer("t", "a"))
    resp = friend.post("/profile/agents")
    env = _created_env(resp)
    assert "CF-Access-Client-Id" in resp.text  # how to use it to get past Cloudflare
    assert "/api/v1/me" in resp.text
    href = re.search(r'href="data:application/zip;base64,([^"]+)" download="([^"]+)"', resp.text)
    assert href.group(2) == skillpack.FILENAME
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(href.group(1)))) as zf:
        assert zf.read("mtg-deckbuilding/.env").decode() == env
        assert zf.getinfo("mtg-deckbuilding/.env").external_attr >> 16 == 0o600
        assert "mtg-deckbuilding/scripts/_api.py" in zf.namelist()
    # Nothing kept: the plain download still has no token, and the profile doesn't show it.
    plain = friend.get("/profile/skill.zip").content
    assert SECRET.encode() not in plain
    with zipfile.ZipFile(io.BytesIO(plain)) as zf:
        assert not any(n.endswith(".env") for n in zf.namelist())
    profile = friend.get("/profile").text
    assert SECRET not in profile
    assert "Your tokens" in profile
    assert "CF-Access-Client-Secret: $CF_ACCESS_CLIENT_SECRET" in profile


def test_at_most_three_active_credentials(world):
    friend = _person(world, world["friend"].id)
    for _ in range(agents.MAX_ACTIVE):
        assert friend.post("/profile/agents").status_code == 200
    fourth = friend.post("/profile/agents", follow_redirects=False)
    assert "error=" in fourth.headers["location"]
    conn = db.connect(world["db_path"])
    first = agents.list_for(conn, world["friend"])[-1]
    conn.close()
    friend.post(f"/profile/agents/{first.id}/revoke")
    assert friend.post("/profile/agents").status_code == 200  # a revoked one frees a slot


class FakeCloudflare:
    def __init__(self, fail_create=False):
        self.calls, self.fail_create, self.n = [], fail_create, 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path, request.headers.get("authorization")))
        assert request.url.host == "api.cloudflare.com"
        if request.method == "POST":
            if self.fail_create:
                errors = [{"code": 10000, "message": "nope"}]
                return httpx.Response(403, json={"success": False, "errors": errors})
            self.n += 1
            body = json.loads(request.content)
            assert body["duration"] == "8760h"
            return httpx.Response(200, json={"success": True, "result": {
                "id": f"tok-{self.n}", "client_id": f"cf-client-{self.n}.access", "client_secret": SECRET,
                "name": body["name"], "expires_at": "2027-11-22T00:00:00Z"}})
        token_id = request.url.path.rsplit("/", 1)[1]
        return httpx.Response(200, json={"success": True, "result": {"id": token_id}})


def _db_text(db_path) -> str:
    conn = sqlite3.connect(db_path)
    text = "\n".join(conn.iterdump())
    conn.close()
    return text


def test_cloudflare_issuer_shows_the_secret_once_and_never_stores_it(world, monkeypatch):
    fake = FakeCloudflare()
    install_transport(monkeypatch, httpx.MockTransport(fake))
    issuer = cloudflare.CloudflareIssuer("api-token-xyz", "acct-1")
    assert "api-token-xyz" not in repr(issuer)
    friend = _person(world, world["friend"].id, issuer=issuer)
    env = _created_env(friend.post("/profile/agents"))
    assert _env_value(env, "CF_ACCESS_CLIENT_ID") == "cf-client-1.access"
    assert _env_value(env, "CF_ACCESS_CLIENT_SECRET") == SECRET
    assert "MTG_DEV_SERVICE" not in env
    tokens = "/client/v4/accounts/acct-1/access/service_tokens"
    assert fake.calls[0] == ("POST", tokens, "Bearer api-token-xyz")
    dump = _db_text(world["db_path"])
    assert "cf-client-1.access" in dump
    assert SECRET not in dump  # not in the rows, the changelog or the audit log
    assert "api-token-xyz" not in dump
    assert SECRET not in friend.get("/profile").text  # only on the one-time page

    conn = db.connect(world["db_path"])
    cred = users.list_credentials(conn)[-1]
    conn.close()
    assert cred.cf_token_id == "tok-1"
    friend.post(f"/profile/agents/{cred.id}/revoke")
    assert fake.calls[-1][:2] == ("DELETE", "/client/v4/accounts/acct-1/access/service_tokens/tok-1")


def test_a_cloudflare_refusal_leaves_nothing(world, monkeypatch):
    install_transport(monkeypatch, httpx.MockTransport(FakeCloudflare(fail_create=True)))
    friend = _person(world, world["friend"].id, issuer=cloudflare.CloudflareIssuer("t", "a"))
    resp = friend.post("/profile/agents", follow_redirects=False)
    assert "Cloudflare+refused" in resp.headers["location"]
    conn = db.connect(world["db_path"])
    assert agents.list_for(conn, world["friend"]) == []
    conn.close()


def test_a_failed_save_deletes_the_new_token(world, monkeypatch):
    fake = FakeCloudflare()
    install_transport(monkeypatch, httpx.MockTransport(fake))

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(users, "add_credential", broken)
    conn = db.connect(world["db_path"])
    with pytest.raises(sqlite3.OperationalError):
        agents.create_credential(conn, cloudflare.CloudflareIssuer("t", "a"), world["friend"])
    assert [c[0] for c in fake.calls] == ["POST", "DELETE"]
    assert conn.execute("SELECT COUNT(*) FROM users WHERE agent_of IS NOT NULL").fetchone()[0] == 0
    conn.close()


def test_a_failed_cloudflare_delete_still_revokes_here(world, monkeypatch):
    fake = FakeCloudflare()
    install_transport(monkeypatch, httpx.MockTransport(fake))
    friend = _person(world, world["friend"].id, issuer=cloudflare.CloudflareIssuer("t", "a"))
    client_id = _env_value(_created_env(friend.post("/profile/agents")), "CF_ACCESS_CLIENT_ID")
    down = httpx.MockTransport(lambda r: httpx.Response(500, json={"success": False}))
    install_transport(monkeypatch, down)
    conn = db.connect(world["db_path"])
    cred = users.list_credentials(conn)[-1]
    conn.close()
    done = friend.post(f"/profile/agents/{cred.id}/revoke", follow_redirects=False)
    assert "deleting+it+at+Cloudflare+failed" in done.headers["location"]
    conn = db.connect(world["db_path"])
    assert users.credential_user(conn, client_id) is None
    conn.close()


# --- guards -------------------------------------------------------------------------

def test_agents_cannot_mint_or_revoke(world, friend_agent):
    for client in (_service(world, CLAUDE_ID, world["friend"].id), _service(world, friend_agent)):
        assert client.post("/profile/agents").status_code == 403
    conn = db.connect(world["db_path"])
    cred = users.list_credentials(conn)[-1]
    conn.close()
    assert _service(world, friend_agent).post(f"/profile/agents/{cred.id}/revoke").status_code == 403


def test_nobody_revokes_someone_elses_credential(world):
    owner = _person(world, 1)
    owner.post("/profile/agents")
    conn = db.connect(world["db_path"])
    mine = agents.list_for(conn, users.get(conn, 1))[0]
    conn.close()
    friend = _person(world, world["friend"].id)
    assert friend.post(f"/profile/agents/{mine.id}/revoke").status_code == 404
    claude_cred = 1  # Claude's hand-registered credential, not anyone's agent
    assert friend.post(f"/profile/agents/{claude_cred}/revoke").status_code == 404
    conn = db.connect(world["db_path"])
    assert all(c.revoked_at is None for c in users.list_credentials(conn))
    conn.close()


def test_cross_origin_mint_is_refused(world):
    friend = _person(world, world["friend"].id)
    resp = friend.post("/profile/agents", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403


def test_single_mode_has_no_agents(world):
    single = TestClient(create_app(world["db_path"]))
    assert "Your tokens" not in single.get("/profile").text
    assert single.post("/profile/agents").status_code == 403


def test_without_an_issuer_the_profile_says_so(world):
    friend = _person(world, world["friend"].id, issuer=None)
    page = friend.get("/profile").text
    assert "aren't set up" in page
    assert "Create token" not in page
    assert "error=" in friend.post("/profile/agents", follow_redirects=False).headers["location"]


def test_issuer_from_env():
    assert cloudflare.issuer_from_env("single", {}) is None
    assert cloudflare.issuer_from_env("cloudflare", {}) is None
    assert cloudflare.issuer_from_env("cloudflare", {"CF_API_TOKEN": "t"}) is None
    both = {"CF_API_TOKEN": "t", "CF_ACCOUNT_ID": "a"}
    assert cloudflare.issuer_from_env("cloudflare", both).kind == "cloudflare"
    assert cloudflare.issuer_from_env("dev", {}).kind == "dev"


# --- the skill download ---------------------------------------------------------------

def test_skill_zip_downloads_and_runs_outside_the_repo(world, tmp_path):
    resp = _person(world, world["friend"].id).get("/profile/skill.zip")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    assert skillpack.FILENAME in resp.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        names = zf.namelist()
        zf.extractall(tmp_path)
    assert "mtg-deckbuilding/SKILL.md" in names
    assert "mtg-deckbuilding/scripts/_api.py" in names
    assert "mtg-deckbuilding/scripts/mtgtracker/scryfall.py" in names
    assert not any(".env" in n or "__pycache__" in n or n.endswith(".pyc") for n in names)
    assert skillpack.build() == resp.content  # deterministic

    skill = tmp_path / "mtg-deckbuilding"
    (skill / ".env").write_text("MTG_BASE_URL=https://mtg.example\nMTG_ACT_FOR=2\n")
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)}
    probe = (
        "import _api, _common, mtgtracker; "
        "cfg = _api.load_config(); "
        "print(mtgtracker.__file__); print(cfg.base_url, cfg.act_for)"
    )
    out = subprocess.run([sys.executable, "-c", probe], cwd=skill / "scripts", env=env,
                         capture_output=True, text=True, check=True).stdout.splitlines()
    assert Path(out[0]).is_relative_to(skill)  # the vendored copy, not the installed one
    assert out[1] == "https://mtg.example 2"
    help_text = subprocess.run([sys.executable, "scripts/check_list.py", "--help"], cwd=skill, env=env,
                               capture_output=True, text=True, check=True).stdout
    assert "LIST" in help_text or "list" in help_text


def test_the_image_keeps_the_skill_and_nothing_else_from_dot_claude():
    lines = [ln.strip() for ln in (Path(__file__).parent.parent / ".dockerignore").read_text().splitlines()]
    assert ".claude/" in lines
    assert "!.claude/skills/mtg-deckbuilding/" in lines
    assert lines.index("!.claude/skills/mtg-deckbuilding/") > lines.index(".claude/")
    assert lines.index("**/__pycache__/") > lines.index("!.claude/skills/mtg-deckbuilding/")

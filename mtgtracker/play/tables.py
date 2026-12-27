"""Where games run: a game server per game, or one shared game server.

Pods (FORGE_TABLES=kube, how the cluster runs it): every game gets its own Forge game server, a pod in
namespace FORGE_TABLES_NAMESPACE (default forge) made from the forge-table template that forge-gui-web's
deploy writes. Pod forge-table-<id> has hostname <id>, so its control API is
http://<id>.tables.<namespace>.svc.cluster.local:7790 and players reach it at /play/table/<id>/ through
the forge router; the match takes the same id. SPARES spares are kept warm so games start at once, at most
CAPACITY games run (FORGE_TABLES_SPARES, FORGE_TABLES_CAPACITY). A pod ends itself after its game, once this
tracker has taken its result and replay, and is deleted here when it has: until then it may hold the only
copy. A table is about 1.1 GiB (forge-gui-web docs/SCALING.md): 30 leaves the node room to spare. A deploy only
changes the template: the spare is swapped for one on the new build, running games keep theirs.

One server (FORGE_CONTROL_URL, local development and tests): a single game server hosting one game at a time.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from mtgtracker.play.forge import Busy, GameServer
from mtgtracker.services import ServiceError, UpstreamError

CAPACITY = 30
SPARES = 2
SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
API = "https://kubernetes.default.svc"
STATE = "forge/state"  # spare | playing | done (over, the pod closes itself soon)
# When End was first asked, in epoch seconds. On the pod, so it outlives a tracker restart.
END_ASKED = "forge/end-asked"
# How long a table has to end its game. The game server closes a stuck one itself after about 30 s.
END_GRACE = 60.0
# When a table asked to end first didn't answer, in epoch seconds; gone again once it answers.
QUIET_SINCE = "forge/quiet-since"
# A second miss counts this long after the first: a page load settles too, seconds after the sweeper.
QUIET_APART = 15.0
READY_WAIT = 60.0
SWEEP_EVERY = 30.0
# How often the sweeper looks at the table template between sweeps: a deploy (a new image there) is
# swept at once, so the spare moves to the new build within seconds, not up to SWEEP_EVERY.
TEMPLATE_EVERY = 3.0


def from_env() -> OneServer | Pods | None:
    if os.environ.get("FORGE_TABLES", "").strip() == "kube":
        return Pods.from_env()
    server = GameServer.from_env()
    return OneServer(server) if server else None


def control_secret() -> str | None:
    return os.environ.get("FORGE_CONTROL_SECRET") or None


def _table_url() -> str:
    return (os.environ.get("FORGE_TABLE_URL", "").strip() or "/play/table").rstrip("/") + "/"


@dataclass
class OneServer:
    """One game server, one game at a time."""

    server: GameServer
    capacity: int = 1

    def table_link(self, match_id: str, ticket: str) -> str:
        return self.server.table_link(match_id, ticket)

    def lobby(self) -> GameServer:
        return self.server

    def start(self, spec: dict) -> dict:
        return self.server.start(spec)

    def end(self, match_id: str) -> bool:
        """True if that match was running and is ending now."""
        return self.server.end(match_id)

    def ending(self) -> set[str]:
        return set()

    def close_stuck(self) -> set[str]:
        return set()  # there is no pod to delete: this server is run by hand

    def status(self, match_id: str) -> dict | None:
        """That game's status, or None when the server no longer knows it."""
        table = self.server.status()
        return table if table.get("matchId") == match_id else None

    def running(self) -> list[dict]:
        table = self.server.status()
        return [table] if table.get("state") == "playing" else []

    def sweep(self) -> None:
        pass


class Kube:
    """The Kubernetes API, as this pod's service account (the token is re-read: it rotates)."""

    def __init__(self, namespace: str, base: str = API, sa_dir: Path | None = None):
        self.namespace = namespace
        self.base = base
        self.sa_dir = sa_dir or SA_DIR

    def call(
        self, method: str, path: str, body: dict | None = None, *, patch: bool = False
    ) -> tuple[int, dict]:
        token = (self.sa_dir / "token").read_text().strip()
        headers = {"Authorization": f"Bearer {token}"}
        if patch:
            headers["Content-Type"] = "application/merge-patch+json"
        ca = self.sa_dir / "ca.crt"
        try:
            with httpx.Client(timeout=15.0, verify=str(ca) if ca.exists() else True) as client:
                res = client.request(
                    method,
                    f"{self.base}/api/v1/namespaces/{self.namespace}{path}",
                    content=json.dumps(body) if body is not None else None,
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            raise UpstreamError("The cluster isn't answering") from exc
        if res.status_code >= 500 or res.status_code in (401, 403):
            raise UpstreamError(f"The cluster refused ({res.status_code})")
        return res.status_code, res.json() if res.content else {}


def _ready(pod: dict) -> bool:
    return any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in pod.get("status", {}).get("conditions", [])
    )


def _image(pod: dict) -> str:
    return pod["spec"]["containers"][0]["image"]


@dataclass
class Pods:
    kube: Kube
    capacity: int = CAPACITY
    spares: int = SPARES
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @classmethod
    def from_env(cls) -> Pods:
        return cls(
            Kube(os.environ.get("FORGE_TABLES_NAMESPACE", "").strip() or "forge"),
            capacity=int(os.environ.get("FORGE_TABLES_CAPACITY", "").strip() or CAPACITY),
            spares=int(os.environ.get("FORGE_TABLES_SPARES", "").strip() or SPARES),
        )

    def server_at(self, table_id: str) -> GameServer:
        host = f"{table_id}.tables.{self.kube.namespace}.svc.cluster.local"
        return GameServer(f"http://{host}:7790", control_secret(), _table_url())

    def table_link(self, match_id: str, ticket: str) -> str:
        return f"{_table_url()}{match_id}/?ticket={ticket}"

    def _pods(self) -> list[dict]:
        _, body = self.kube.call("GET", "/pods?labelSelector=app%3Dforge-table")
        return [p for p in body.get("items", []) if not p["metadata"].get("deletionTimestamp")]

    def _template(self) -> dict:
        status, body = self.kube.call("GET", "/configmaps/forge-table")
        if status != 200:
            raise ServiceError("No table template: deploy the game server first")
        return json.loads(body["data"]["pod.json"])

    def _delete(self, pod: dict) -> None:
        self.kube.call("DELETE", f"/pods/{pod['metadata']['name']}")

    def _create_spare(self, template: dict) -> dict:
        table_id = secrets.token_hex(8)
        pod = json.loads(json.dumps(template))
        meta = pod.setdefault("metadata", {})
        meta["name"] = f"forge-table-{table_id}"
        meta.setdefault("labels", {}).update({STATE: "spare", "forge/table": table_id})
        pod["spec"]["hostname"] = table_id
        status, body = self.kube.call("POST", "/pods", pod)
        if status not in (200, 201):
            raise ServiceError(body.get("message", f"Couldn't make a table ({status})"))
        return body

    def _over(self, pod: dict) -> bool:
        """Whether a playing table's game has ended (it lingers a while for results and a last look)."""
        try:
            table = self.server_at(pod["metadata"]["labels"]["forge/table"]).status()
        except UpstreamError:
            return False
        return table.get("state") == "finished"

    def _taken(self, pod: dict) -> bool:
        """Whether a table labelled spare has a game after all: started since the pods were listed, or its
        label never changed (the tracker stopped, or the cluster refused, right after the start)."""
        if not _ready(pod):
            return False
        try:
            table = self.server_at(pod["metadata"]["labels"]["forge/table"]).status()
        except UpstreamError:
            return False
        return table.get("state") in ("playing", "finished")

    def _label(self, pod: dict, value: str | None, label: str = STATE) -> int:
        """Sets a label on the pod, or with None takes it off."""
        status, _ = self.kube.call(
            "PATCH", f"/pods/{pod['metadata']['name']}", {"metadata": {"labels": {label: value}}}, patch=True
        )
        pod["metadata"]["labels"][label] = value
        return status

    def sweep(self) -> list[dict]:
        """Put the tables right: delete the closed ones and spares on an old build, mark games that are over,
        and keep `spares` spares while there is room. Returns the pods left."""
        with self._lock:
            template = self._template()
            image = _image(template)
            live = []
            for pod in self._pods():
                labels = pod["metadata"].get("labels", {})
                done = pod.get("status", {}).get("phase") in ("Succeeded", "Failed")
                stale = labels.get(STATE) == "spare" and _image(pod) != image
                if stale and not done and self._taken(pod):
                    self._label(pod, "playing")
                    stale = False
                if done or stale:
                    self._delete(pod)
                else:
                    live.append(pod)
            for pod in live:
                if pod["metadata"]["labels"].get(STATE) == "playing" and _ready(pod) and self._over(pod):
                    self._label(pod, "done")
            spares = [p for p in live if p["metadata"]["labels"].get(STATE) == "spare"]
            playing = [p for p in live if p["metadata"]["labels"].get(STATE) == "playing"]
            spares.sort(key=lambda p: not _ready(p))
            for extra in spares[self.spares:]:
                if self._taken(extra):
                    self._label(extra, "playing")
                    continue
                self._delete(extra)
                live.remove(extra)
            # Spares count toward the cap only as games: a full house keeps none.
            for _ in range(max(0, min(self.spares - len(spares), self.capacity - len(playing)))):
                live.append(self._create_spare(template))
            return live

    def _spares(self, live: list[dict]) -> list[dict]:
        return [p for p in live if p["metadata"]["labels"].get(STATE) == "spare" and _ready(p)]

    def lobby(self) -> GameServer:
        """A table to ask for the roster and deck checks: the spare, or any running one."""
        live = self.sweep()
        ready = [p for p in live if _ready(p)]
        ready.sort(key=lambda p: p["metadata"]["labels"].get(STATE) != "spare")
        if not ready:
            raise ServiceError("The game server is warming up. Try again in a moment.")
        return self.server_at(ready[0]["metadata"]["labels"]["forge/table"])

    def start(self, spec: dict) -> dict:
        """Starts the game on the spare (waiting for one to be ready) and marks it playing."""
        deadline = time.monotonic() + READY_WAIT
        while True:
            live = self.sweep()
            if sum(p["metadata"]["labels"].get(STATE) == "playing" for p in live) >= self.capacity:
                raise Busy(f"All {self.capacity} tables are in use")
            for pod in self._spares(live):
                table_id = pod["metadata"]["labels"]["forge/table"]
                try:
                    started = self.server_at(table_id).start({**spec, "matchId": table_id})
                except Busy:
                    continue  # someone else's start took this spare first
                self._label(pod, "playing")
                self.sweep()  # the next spare
                return started
            if time.monotonic() > deadline:
                raise ServiceError("No table came up in time. Try again in a moment.")
            time.sleep(2)

    def _pod(self, table_id: str) -> dict | None:
        """The table's pod, None when there is none. Any other answer (429, say) doesn't mean it is gone."""
        status, body = self.kube.call("GET", f"/pods/forge-table-{table_id}")
        if status == 404:
            return None
        if status != 200:
            raise UpstreamError(f"The cluster refused ({status})")
        return None if body["metadata"].get("deletionTimestamp") else body

    def end(self, match_id: str) -> bool:
        """True if that match was running and is ending now. The time of the first ask is kept on the pod
        before the table hears of it: one that doesn't answer, or says yes and plays on, is closed by
        close_stuck after END_GRACE."""
        pod = self._pod(match_id)
        if pod is None or pod.get("status", {}).get("phase") in ("Succeeded", "Failed"):
            return False
        labels = pod["metadata"]["labels"]
        # Never on a spare: the game it gets later would be closed for it.
        asked = labels.get(STATE) == "playing"
        if asked and END_ASKED not in labels:
            status = self._label(pod, str(int(time.time())), END_ASKED)
            if status not in (200, 404):
                raise UpstreamError(f"The cluster refused ({status})")
        try:
            return self.server_at(match_id).end(match_id)
        except UpstreamError:
            if not asked:
                raise
            return True

    def _asked_to_end(self) -> list[dict]:
        return [
            p for p in self._pods()
            if p["metadata"]["labels"].get(STATE) == "playing" and END_ASKED in p["metadata"]["labels"]
        ]

    def ending(self) -> set[str]:
        """The matches asked to end whose tables aren't known to be over."""
        return {p["metadata"]["labels"]["forge/table"] for p in self._asked_to_end()}

    def close_stuck(self) -> set[str]:
        """Deletes the tables that were asked to end more than END_GRACE ago and still say they are playing,
        or didn't answer twice in a row, QUIET_APART or more apart: one that is only out of reach for a moment
        may be over and hold the only copy of its replay. Returns their matches. One that couldn't be deleted
        is tried again next time."""
        closed = set()
        for pod in self._asked_to_end():
            labels = pod["metadata"]["labels"]
            if time.time() - int(labels[END_ASKED]) < END_GRACE:
                continue
            if pod.get("status", {}).get("phase") in ("Succeeded", "Failed"):
                continue  # it ended by itself: the sweep clears it
            match_id = labels["forge/table"]
            try:
                state = self.server_at(match_id).status().get("state")
            except UpstreamError:
                state = None
            quiet = labels.get(QUIET_SINCE)
            try:
                if state is None and quiet is None:
                    self._label(pod, str(int(time.time())), QUIET_SINCE)
                elif state is not None and quiet is not None:
                    self._label(pod, None, QUIET_SINCE)
                if state is None and (quiet is None or time.time() - int(quiet) < QUIET_APART):
                    continue
                if state not in (None, "playing"):
                    continue
                status, _ = self.kube.call("DELETE", f"/pods/{pod['metadata']['name']}")
            except UpstreamError:
                continue
            if status in (200, 202, 404):
                print(f"play: closed table {match_id}: it didn't end its game", flush=True)
                closed.add(match_id)
        return closed

    def status(self, match_id: str) -> dict | None:
        """That game's status, None once its pod is gone. Raises UpstreamError when the pod is there but
        doesn't answer: that's no reason to give up on the game."""
        pod = self._pod(match_id)
        if pod is None or pod.get("status", {}).get("phase") in ("Succeeded", "Failed"):
            return None
        return self.server_at(match_id).status()

    def running(self) -> list[dict]:
        out = []
        for pod in self._pods():
            if pod["metadata"].get("labels", {}).get(STATE) not in ("playing", "done"):
                continue
            try:
                table = self.server_at(pod["metadata"]["labels"]["forge/table"]).status()
            except UpstreamError:
                continue
            if table.get("state") == "playing":
                out.append(table)
        return out


_sweeper: threading.Thread | None = None


def sweep_tick(tables: Pods, state: dict, now: float) -> bool:
    """One sweeper step: sweep when the template's image changed (a deploy) or SWEEP_EVERY has passed.
    `state` carries the last image and sweep time between steps. Returns whether it swept."""
    image = _image(tables._template())
    if image == state.get("image") and now - state.get("swept_at", -SWEEP_EVERY) < SWEEP_EVERY:
        return False
    tables.sweep()
    state["image"], state["swept_at"] = image, now
    return True


def settle_tick(tables: Pods, state: dict, now: float, settle: Callable[[Pods], None]) -> bool:
    """Settle the games every SWEEP_EVERY, on its own clock: a sweep that fails doesn't hold it up."""
    if now - state.get("settled_at", -SWEEP_EVERY) < SWEEP_EVERY:
        return False
    state["settled_at"] = now
    settle(tables)
    return True


def sweeper_step(tables: Pods, state: dict, now: float, settle: Callable[[Pods], None]) -> None:
    """Both ticks. An error is printed and tried again: it must not end the thread, and settling can fail on
    whatever a table's kept result holds."""
    try:
        settle_tick(tables, state, now, settle)
    except Exception as exc:
        print(f"play: settling games failed: {exc!r}", flush=True)
    try:
        sweep_tick(tables, state, now)
    except ServiceError as exc:
        state.pop("swept_at", None)
        print(f"play: table sweep failed: {exc}", flush=True)


def start_sweeper(settle: Callable[[Pods], None]) -> None:
    """Keeps the spare warm, clears finished tables and settles games (`settle`, routes.settle_games) between
    page loads (pods mode only)."""
    global _sweeper
    tables = from_env()
    if not isinstance(tables, Pods) or _sweeper is not None:
        return

    def run() -> None:
        state: dict = {}
        while True:
            sweeper_step(tables, state, time.monotonic(), settle)
            time.sleep(TEMPLATE_EVERY)

    _sweeper = threading.Thread(target=run, name="play-tables", daemon=True)
    _sweeper.start()

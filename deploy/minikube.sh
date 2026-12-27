#!/usr/bin/env bash
# Run mtgtracker on minikube. See README "Running on minikube".
#
#   deploy/minikube.sh start              bring the cluster back after a reboot (needs Docker running); no rebuild or redeploy
#   deploy/minikube.sh up                 build the image into minikube, apply manifests, wait
#   deploy/minikube.sh load-db [DB]       copy a local DB (default data/mtgtracker.db) + receipts/ into the pod
#   deploy/minikube.sh pull-db [DB]       copy the pod's DB back to a local file (old one kept as a backup)
#   deploy/minikube.sh pull-restore NAME [DEST]  copy one restore point (NAME.db.gz + .json) from the pod's /data/restore/ to DEST (default data/restore/)
#   deploy/minikube.sh restore FILE       replace the cluster DB with FILE (.db or .db.gz): pulls the live DB to data/mtgtracker.pre-restore-<ts>.db first
#   deploy/minikube.sh import FILE.order  run `mtg import-order` inside the pod against the cluster DB
#   deploy/minikube.sh forward [PORT]     port-forward the UI to http://127.0.0.1:PORT (default 8000), reconnecting across redeploys
#   deploy/minikube.sh tunnel             expose the app via Cloudflare Tunnel (token from stdin, .env, or a prompt)
#   deploy/minikube.sh tunnel-down        stop the tunnel connector and delete its token
#   deploy/minikube.sh agents-secret      store the Cloudflare API token that mints people's agent credentials (stdin, .env CF_API_TOKEN, or a prompt)
#   deploy/minikube.sh anthropic-secret   store the Anthropic API key for Ask Claude (stdin, .env ANTHROPIC_API_KEY, or a prompt)
#   deploy/minikube.sh telemetry          deploy the telemetry stores (deploy/telemetry/), write the watcher's kubeconfig, check
#   deploy/minikube.sh telemetry-kubeconfig  print the read-only account's kubeconfig (holds its token)
#   deploy/minikube.sh telemetry-down     stop the telemetry pods but keep their data and the read-only account
#   deploy/minikube.sh down               delete the app but keep the data volume
#   deploy/minikube.sh destroy            delete everything, including the data volume
set -euo pipefail

cd "$(dirname "$0")/.."

NS=mtgtracker
# The minikube profile (and kubectl context) the cluster runs as, named on every call so the current
# kubectl context never decides where this goes. Shared with the Forge repo's deploy.
PROFILE=${MTG_MINIKUBE_PROFILE:-mtg}
IMAGE=mtgtracker:dev
DATA=/data
# kubectl if installed, else minikube's bundled one (WSL often has only minikube).
if command -v kubectl >/dev/null 2>&1; then
  KUBECTL_BASE=(kubectl --context "$PROFILE")
else
  KUBECTL_BASE=(minikube -p "$PROFILE" kubectl -- --context "$PROFILE")
fi
KUBECTL=("${KUBECTL_BASE[@]}" --namespace "$NS")

# Value of KEY from the repo's .env (gitignored). The file is parsed, never
# sourced/executed: optional "export", surrounding quotes and whitespace are
# stripped. Empty if unset.
env_value() {
  [[ -f .env ]] || return 0
  local v
  v=$(sed -n "s/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}$1[[:space:]]*=[[:space:]]*//p" .env | tail -n 1 | tr -d '\r')
  v=${v%"${v##*[![:space:]]}"}
  if [[ ${#v} -ge 2 && ( $v == \"*\" || $v == \'*\' ) ]]; then
    v=${v:1:${#v}-2}
  fi
  printf '%s' "$v"
}

pod() {
  "${KUBECTL[@]}" get pod -l app=mtgtracker -o jsonpath='{.items[0].metadata.name}'
}

# Sign-in settings for the app (web/auth.py), from .env, as the
# mtgtracker-auth ConfigMap the Deployment reads. MTG_AUTH defaults to
# single (no sign-in); cloudflare also needs the Access team domain and AUD.
# Checked here so a bad value fails the deploy instead of crash-looping the
# pod. None of these are secrets (the AUD is an identifier, not a key).
apply_auth_config() {
  local mode domain aud owner current
  # No .env (a fresh checkout, another clone): keep whatever the cluster has. Rebuilding it from nothing
  # would quietly turn sign-in off (single) on a site that has it on.
  if [[ ! -f .env ]]; then
    current=$("${KUBECTL[@]}" get configmap mtgtracker-auth -o jsonpath='{.data.MTG_AUTH}' 2>/dev/null || true)
    if [[ -n $current ]]; then
      echo "auth: no .env here, keeping the cluster's ($current)"
      return
    fi
  fi
  mode=$(env_value MTG_AUTH); mode=${mode:-single}
  domain=$(env_value CF_ACCESS_TEAM_DOMAIN)
  aud=$(env_value CF_ACCESS_AUD)
  owner=$(env_value MTG_OWNER_EMAIL)
  case "$mode" in
    single) ;;
    cloudflare)
      if [[ -z $domain || -z $aud ]]; then
        echo "MTG_AUTH=cloudflare needs CF_ACCESS_TEAM_DOMAIN and CF_ACCESS_AUD in .env" >&2
        exit 1
      fi
      [[ -n $owner ]] || echo "warning: no MTG_OWNER_EMAIL in .env; nobody can sign in as the owner" >&2
      ;;
    *)
      # dev lets anyone pick who they are -- never on the cluster.
      echo "MTG_AUTH must be single or cloudflare on the cluster, not '$mode'" >&2
      exit 1
      ;;
  esac
  "${KUBECTL[@]}" create configmap mtgtracker-auth \
    --from-literal=MTG_AUTH="$mode" \
    --from-literal=CF_ACCESS_TEAM_DOMAIN="$domain" \
    --from-literal=CF_ACCESS_AUD="$aud" \
    --from-literal=MTG_OWNER_EMAIL="$owner" \
    --dry-run=client -o yaml | "${KUBECTL[@]}" apply -f -
  echo "auth: $mode"
}

cmd_up() {
  minikube -p "$PROFILE" status >/dev/null 2>&1 || minikube -p "$PROFILE" start
  # A tag per build (commit + time), so every deploy is its own rollout and
  # `kubectl rollout undo deployment/mtgtracker` puts the previous build back
  # (deploy/ship.sh --rollback). The old images stay in minikube.
  local tag
  tag="mtgtracker:$(git rev-parse --short HEAD)-$(date +%Y%m%d%H%M%S)"
  # autocrlf: a Windows checkout has CRLF files, which WSL's git would otherwise call modified.
  [[ -z $(git -c core.autocrlf=true status --porcelain -uno) ]] || tag+="-dirty"
  minikube -p "$PROFILE" image build -t "$tag" .
  "${KUBECTL_BASE[@]}" apply -f deploy/k8s/namespace.yaml >/dev/null
  apply_auth_config  # before the rollout, so the new pod starts with it
  "${KUBECTL_BASE[@]}" kustomize deploy/k8s | sed "s#image: $IMAGE#image: $tag#" | "${KUBECTL_BASE[@]}" apply -f -
  "${KUBECTL[@]}" rollout status deployment/mtgtracker --timeout=120s
  echo "Running $tag"
}

# Bring an existing cluster back after a reboot. Builds nothing, applies
# nothing, restarts nothing: the pods come back from the saved cluster state.
cmd_start() {
  if ! docker version >/dev/null 2>&1; then
    echo "Docker isn't running. Start Docker Desktop, wait until it says it's running, then retry." >&2
    echo "From WSL: cmd.exe /c start \"\" \"C:\\Program Files\\Docker\\Docker\\Docker Desktop.exe\"" >&2
    exit 1
  fi
  minikube -p "$PROFILE" start
  "${KUBECTL[@]}" wait --for=condition=Ready pod --all --timeout=180s
  "${KUBECTL[@]}" get pods
}

cmd_load_db() {
  local src=${1:-data/mtgtracker.db}
  [[ -f $src ]] || { echo "no database at $src" >&2; exit 1; }

  local tmp
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' RETURN

  # Consistent snapshot via SQLite's online backup, not a raw file copy.
  python3 - "$src" "$tmp/snapshot.db" <<'EOF'
import sqlite3, sys
src, dst = sqlite3.connect(sys.argv[1]), sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close(); src.close()
EOF

  local p
  p=$(pod)
  # Copy to a temp name, then rename: requests never see a half-written file.
  "${KUBECTL[@]}" cp "$tmp/snapshot.db" "$p:$DATA/.mtgtracker.db.incoming"
  "${KUBECTL[@]}" exec "$p" -- mv "$DATA/.mtgtracker.db.incoming" "$DATA/mtgtracker.db"

  if compgen -G "receipts/*.order" >/dev/null; then
    "${KUBECTL[@]}" exec "$p" -- mkdir -p "$DATA/receipts"
    for f in receipts/*.order; do
      "${KUBECTL[@]}" cp "$f" "$p:$DATA/receipts/$(basename "$f")"
    done
  fi
  echo "Loaded $src into $p:$DATA/mtgtracker.db"
}

cmd_pull_db() {
  local dest=${1:-data/mtgtracker.db}
  local p
  p=$(pod)

  # Consistent snapshot inside the pod, then copy it out.
  "${KUBECTL[@]}" exec "$p" -- python -c "
import sqlite3
src, dst = sqlite3.connect('$DATA/mtgtracker.db'), sqlite3.connect('/tmp/pull.db')
src.backup(dst)
dst.close(); src.close()
"
  mkdir -p "$(dirname "$dest")"
  "${KUBECTL[@]}" cp "$p:/tmp/pull.db" "$dest.incoming" >/dev/null
  "${KUBECTL[@]}" exec "$p" -- rm -f /tmp/pull.db

  if [[ -f $dest ]]; then
    local backup="${dest%.db}.backup-$(date +%Y%m%d-%H%M%S).db"
    cp "$dest" "$backup"
    echo "Previous $dest kept as $backup"
  fi
  mv "$dest.incoming" "$dest"
  echo "Pulled $p:$DATA/mtgtracker.db into $dest"
}

# Copy a restore point (the app takes them: mtgtracker/restore.py) out of the
# pod. NAME is a file name from `mtg restore-points`, with or without .db.gz.
cmd_pull_restore() {
  local name=${1:?usage: pull-restore NAME [DEST]}
  local dest=${2:-data/restore}
  name=${name%.db.gz}
  name=${name%.json}
  [[ $name =~ ^[A-Za-z0-9._-]+$ ]] || { echo "bad restore point name: $name" >&2; exit 1; }
  local p
  p=$(pod)
  "${KUBECTL[@]}" exec "$p" -- test -f "$DATA/restore/$name.db.gz" \
    || { echo "no restore point $name in the pod (see: kubectl --context $PROFILE -n $NS exec $p -- ls $DATA/restore)" >&2; exit 1; }
  mkdir -p "$dest"
  "${KUBECTL[@]}" cp "$p:$DATA/restore/$name.db.gz" "$dest/$name.db.gz" >/dev/null
  "${KUBECTL[@]}" cp "$p:$DATA/restore/$name.json" "$dest/$name.json" >/dev/null 2>&1 || true
  echo "Pulled restore point $name into $dest/"
}

# Put a database file (a restore point, or a `mtg recover` result) in place of
# the cluster's. The current cluster DB is pulled to a local file first, so
# this is undoable; the swap itself is load-db's (online backup, temp name,
# rename). A restore point from before a migration is on the old schema:
# restart the deployment afterwards so it migrates (kubectl rollout restart).
cmd_restore() {
  local src=${1:?usage: restore FILE.db[.gz]}
  [[ -f $src ]] || { echo "no file at $src" >&2; exit 1; }
  local tmp
  tmp=$(mktemp -d)
  case $src in
    *.gz) gunzip -c "$src" >"$tmp/restore.db" || { rm -rf "$tmp"; exit 1; } ;;
    *) cp "$src" "$tmp/restore.db" ;;
  esac
  python3 - "$tmp/restore.db" <<'EOF' || { rm -rf "$tmp"; echo "$src is not a healthy SQLite database" >&2; exit 1; }
import sqlite3, sys
ok = sqlite3.connect(sys.argv[1]).execute("PRAGMA integrity_check").fetchone()[0]
sys.exit(0 if ok == "ok" else 1)
EOF
  cmd_pull_db "data/mtgtracker.pre-restore-$(date +%Y%m%d-%H%M%S).db" || { rm -rf "$tmp"; exit 1; }
  cmd_load_db "$tmp/restore.db"
  rm -rf "$tmp"
  echo "Restored $src. If it predates a migration, run: ${KUBECTL[*]} rollout restart deployment/mtgtracker"
}

cmd_import() {
  local file=${1:?usage: import FILE.order}
  local p
  p=$(pod)
  "${KUBECTL[@]}" cp "$file" "$p:/tmp/import.order"
  "${KUBECTL[@]}" exec "$p" -- mtg import-order /tmp/import.order \
    --db "$DATA/mtgtracker.db" --receipts "$DATA/receipts"
  "${KUBECTL[@]}" exec "$p" -- rm -f /tmp/import.order
}

cmd_forward() {
  local port=${1:-8000}
  echo "mtgtracker at http://127.0.0.1:$port (Ctrl-C to stop)"
  # port-forward exits whenever the pod is replaced (e.g. by `up`), so
  # reconnect until interrupted.
  trap 'exit 0' INT TERM
  while true; do
    "${KUBECTL[@]}" port-forward --address 127.0.0.1 service/mtgtracker "$port:80" || true
    echo "port-forward dropped; reconnecting..." >&2
    sleep 2
  done
}

cmd_tunnel() {
  # The token is read from stdin (piped, or typed at a hidden prompt) and
  # handed to kubectl on stdin, so it never appears in argv, shell history,
  # or any file in the repo.
  local token=""
  if [[ ! -t 0 ]]; then
    read -r token || true  # piped in; no trailing newline is fine
    token=${token%$'\r'}  # Windows pipes end lines with CRLF
  fi
  if [[ -z $token ]]; then
    token=$(env_value CLOUDFLARE_TUNNEL_TOKEN)
  fi
  if [[ -z $token && -t 0 ]]; then
    read -rsp "Cloudflare tunnel token: " token
    echo
  fi
  if [[ -z $token ]]; then
    echo "no token given. Set CLOUDFLARE_TUNNEL_TOKEN in .env (see .env.example), pipe it in," >&2
    echo "or run this in a terminal to get a hidden prompt." >&2
    exit 1
  fi

  printf '%s' "$token" \
    | "${KUBECTL[@]}" create secret generic cloudflared-token --from-file=token=/dev/stdin \
      --dry-run=client -o yaml \
    | "${KUBECTL_BASE[@]}" apply -f -
  unset token
  "${KUBECTL_BASE[@]}" apply -k deploy/k8s/tunnel
  # Pick up a changed token.
  "${KUBECTL[@]}" rollout restart deployment/cloudflared
  "${KUBECTL[@]}" rollout status deployment/cloudflared --timeout=120s
  echo "Tunnel connector running. Check it with: kubectl --context $PROFILE -n $NS logs deploy/cloudflared"
}

cmd_agents_secret() {
  # The API token (Account > Access: Service Tokens > Edit, nothing else) lets the app create and
  # delete the service tokens people download for their own agents (mtgtracker/cloudflare.py).
  # Like the tunnel token: stdin, .env, or a hidden prompt; never argv or a tracked file.
  local token=""
  if [[ ! -t 0 ]]; then
    read -r token || true
    token=${token%$'\r'}  # Windows pipes end lines with CRLF
  fi
  if [[ -z $token ]]; then
    token=$(env_value CF_API_TOKEN)
  fi
  if [[ -z $token && -t 0 ]]; then
    read -rsp "Cloudflare API token (Access: Service Tokens edit): " token
    echo
  fi
  if [[ -z $token ]]; then
    echo "no token given. Set CF_API_TOKEN in .env, pipe it in, or run this in a terminal." >&2
    exit 1
  fi
  # The account id goes in the same Secret, so it reaches the pod whichever clone runs `up`
  # (apply_auth_config keeps the cluster's ConfigMap when there's no .env).
  local account
  account=$(env_value CF_ACCOUNT_ID)
  if [[ -z $account && -t 0 ]]; then
    read -rp "Cloudflare account id: " account
  fi
  if [[ -z $account ]]; then
    echo "no account id. Set CF_ACCOUNT_ID in .env, or run this in a terminal." >&2
    exit 1
  fi
  printf '%s' "$token" \
    | "${KUBECTL[@]}" create secret generic cloudflare-api --from-file=token=/dev/stdin \
      --from-literal=accountId="$account" --dry-run=client -o yaml \
    | "${KUBECTL_BASE[@]}" apply -f -
  unset token
  echo "Stored. Run 'deploy/minikube.sh up' (or a rollout restart) so the app picks it up."
}

cmd_anthropic_secret() {
  # The API key Ask Claude runs on (mtgtracker/deckagent.py). Like the tunnel token: stdin, .env,
  # or a hidden prompt; never argv or a tracked file. Without it the feature is off.
  local key=""
  if [[ ! -t 0 ]]; then
    read -r key || true
    key=${key%$'\r'}  # Windows pipes end lines with CRLF; a CR in the key breaks every API call
  fi
  if [[ -z $key ]]; then
    key=$(env_value ANTHROPIC_API_KEY)
  fi
  if [[ -z $key && -t 0 ]]; then
    read -rsp "Anthropic API key: " key
    echo
  fi
  if [[ -z $key ]]; then
    echo "no key given. Set ANTHROPIC_API_KEY in .env, pipe it in, or run this in a terminal." >&2
    exit 1
  fi
  printf '%s' "$key" \
    | "${KUBECTL[@]}" create secret generic anthropic-api --from-file=key=/dev/stdin \
      --dry-run=client -o yaml \
    | "${KUBECTL_BASE[@]}" apply -f -
  unset key
  echo "Stored. Run 'deploy/minikube.sh up' (or a rollout restart) so the app picks it up."
}

cmd_tunnel_down() {
  "${KUBECTL_BASE[@]}" delete -k deploy/k8s/tunnel --ignore-not-found
  "${KUBECTL[@]}" delete secret cloudflared-token --ignore-not-found
}

# Its own namespace and kustomization, so a site deploy never restarts the stores.
cmd_telemetry() {
  local t=("${KUBECTL_BASE[@]}" --namespace telemetry)
  "${KUBECTL_BASE[@]}" apply -k deploy/telemetry
  "${t[@]}" rollout status deployment/victoria-logs --timeout=180s
  "${t[@]}" rollout status deployment/victoria-metrics --timeout=180s
  "${t[@]}" rollout status daemonset/vlagent --timeout=180s

  # Where the watcher looks for it (deploy/telemetry/watch/).
  local state="$HOME/.local/state/mtg-watch"
  mkdir -p "$state"
  (umask 077 && cmd_telemetry_kubeconfig >"$state/kubeconfig.new")
  mv "$state/kubeconfig.new" "$state/kubeconfig"
  echo "Read-only account: $state/kubeconfig"
  check_telemetry "$state/kubeconfig"
}

# Queries both stores as the read-only account, the way the watcher does.
check_telemetry() {
  local services=/api/v1/namespaces/telemetry/services metrics logs
  local reader=("${KUBECTL_BASE[@]}" --kubeconfig "$1" get --raw)
  for _ in {1..12}; do
    metrics=$("${reader[@]}" "$services/victoria-metrics:8428/proxy/api/v1/query?query=count(up==1)by(job)" 2>&1 || true)
    logs=$("${reader[@]}" "$services/victoria-logs:9428/proxy/select/logsql/query?query=_time:5m%20%7C%20count()%20lines" 2>&1 || true)
    if [[ $metrics == *'"cadvisor"'* && $metrics == *'"cloudflared"'* && $logs =~ \"lines\":\"[1-9] ]]; then
      echo "check: the node and cloudflared are scraped, and log lines arrive (last 5 minutes: $logs): ok"
      return
    fi
    sleep 10
  done
  printf 'check: FAILED\n  metrics: %s\n  logs: %s\n' "$metrics" "$logs" >&2
  return 1
}

# As JSON, which kubectl reads as well as YAML and Python reads without a YAML library.
cmd_telemetry_kubeconfig() {
  local secret=("${KUBECTL_BASE[@]}" --namespace telemetry get secret telemetry-reader-token) server ca token
  server=$(docker port "$PROFILE" 8443/tcp | head -n 1)  # changes when the minikube container is recreated
  ca=$("${secret[@]}" -o jsonpath='{.data.ca\.crt}')
  token=$("${secret[@]}" -o jsonpath='{.data.token}' | base64 -d)
  [[ -n $server && -n $ca && -n $token ]] || { echo "no API port, or the account has no token yet" >&2; exit 1; }
  cat <<EOF
{"apiVersion": "v1", "kind": "Config", "current-context": "$PROFILE",
 "clusters": [{"name": "$PROFILE", "cluster": {"server": "https://$server", "certificate-authority-data": "$ca"}}],
 "users": [{"name": "telemetry-reader", "user": {"token": "$token"}}],
 "contexts": [{"name": "$PROFILE", "context": {"cluster": "$PROFILE", "user": "telemetry-reader", "namespace": "telemetry"}}]}
EOF
}

cmd_telemetry_down() {
  "${KUBECTL_BASE[@]}" --namespace telemetry delete --ignore-not-found \
    daemonset/vlagent deployment/victoria-logs deployment/victoria-metrics
}

cmd_down() {
  "${KUBECTL[@]}" delete deployment/mtgtracker service/mtgtracker --ignore-not-found
}

cmd_destroy() {
  "${KUBECTL_BASE[@]}" delete -k deploy/k8s --ignore-not-found
}

case ${1:-} in
  start) cmd_start ;;
  up) cmd_up ;;
  load-db) shift; cmd_load_db "$@" ;;
  pull-db) shift; cmd_pull_db "$@" ;;
  pull-restore) shift; cmd_pull_restore "$@" ;;
  restore) shift; cmd_restore "$@" ;;
  import) shift; cmd_import "$@" ;;
  forward) shift; cmd_forward "$@" ;;
  tunnel) cmd_tunnel ;;
  agents-secret) cmd_agents_secret ;;
  anthropic-secret) cmd_anthropic_secret ;;
  tunnel-down) cmd_tunnel_down ;;
  telemetry) cmd_telemetry ;;
  telemetry-kubeconfig) cmd_telemetry_kubeconfig ;;
  telemetry-down) cmd_telemetry_down ;;
  down) cmd_down ;;
  destroy) cmd_destroy ;;
  *) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac

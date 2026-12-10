#!/usr/bin/env bash
# Laundering-pattern discovery: the ONE entry point.
#
#   ./run.sh               full run: server -> per time batch: ClickHouse extract + K8s Job ->
#                          merge Job -> report.md
#   ./run.sh --dry-run     print the window, the extract SQL (key pads redacted) and the Job
#                          manifest; connects to nothing
#   ./run.sh --local CSV   run the discovery step on this machine on an already-hashed CSV
#   ./run.sh --docker CSV  run the exact Job container ($JOB_IMAGE + bundle, non-root, same CPU /
#                          memory limits, no network) in local Docker on an already-hashed CSV
#
# Live steps (each logged to runs/<customer>/<date>/<run id>/run.log, tagged agent or human):
#    1. load env/discovery.env                       (override with ENV_FILE=...)
#    2. build the code + dependency bundle locally   (no internet needed on the server)
#    3. VPN step is commented out
#    4. one ssh connection (ssh -J $SSH_JUMP, ControlMaster), read-only host checks
#    5. create $REMOTE_BASE/<run id>/ on the server and upload the bundle
#    6. ClickHouse preflight: schema, PII coverage, engine, Q1 row count, HMAC test vector, rows per
#       hour -> time batches that each fit JOB_MEMORY (BATCH_ROWS can make them smaller), disk
#    7. per batch, one at a time: extract it with HMAC-hashed id/name columns, throttled, into the
#       run folder (server only); a K8s Job (CPU/memory limits, nice, non-root) runs discovery on
#       it; then the batch's extract and cache are deleted
#    8. one more K8s Job merges the batch candidates into report.md
#    9. download report.md ONLY
#   10. cleanup (always, also on error / Ctrl-C): delete the running Job, the extracts, the
#       derived cache and the uploaded code from the server (out/ stays), close ssh
set -euo pipefail

APP="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$APP/../.." && pwd)"
ENV_FILE="${ENV_FILE:-$ROOT/env/discovery.env}"
MODE=live
LOCAL_CSV=""

usage() { sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) MODE=dry; shift ;;
    --local) MODE=local; LOCAL_CSV="${2:?--local needs a CSV path}"; shift 2 ;;
    --docker) MODE=docker; LOCAL_CSV="${2:?--docker needs a CSV path}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1"; usage; exit 2 ;;
  esac
done

# ---------------------------------------------------------------- 1. env
if [[ -f "$ENV_FILE" ]]; then set -a; source "$ENV_FILE"; set +a
elif [[ $MODE == live ]]; then echo "✗ $ENV_FILE not found (copy env/discovery.env.example)"; exit 1; fi

SSH_JUMP="${SSH_JUMP:-hack@10.10.10.1}"   # ssh -J $SSH_JUMP ${SSH_USER}@${SSH_HOST}
SSH_HOST="${SSH_HOST:-vm-1}"
SSH_USER="${SSH_USER:-ubuntu}"
REMOTE_USER="${REMOTE_USER:-$SSH_USER}"
REMOTE_BASE="${REMOTE_BASE:-/apps/discovery-report}"
CH_NAMESPACE="${CH_NAMESPACE:-clickhouse}"
CH_POD="${CH_POD:-chi-clickhouse-cluster-clickhouse-0-0-0}"
JOB_IMAGE="${JOB_IMAGE:-python:3.12-slim}"
JOB_NAMESPACE="${JOB_NAMESPACE:-default}"
JOB_CPU="${JOB_CPU:-2}"
JOB_MEMORY="${JOB_MEMORY:-8Gi}"
JOB_PRIORITY_CLASS="${JOB_PRIORITY_CLASS:-}"
JOB_TIMEOUT="${JOB_TIMEOUT:-3h}"
JOB_PENDING_TIMEOUT="${JOB_PENDING_TIMEOUT:-900}"
CUSTOMER="${DISCOVERY_CUSTOMER:-customer}"
SLUG="$(printf '%s' "$CUSTOMER" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-' '-' | sed 's/--*/-/g; s/^-//; s/-$//')"
SLUG="${SLUG:-customer}"

RUN_ID="$(date -u +%Y%m%d-%H%M%S)-$(LC_ALL=C tr -dc 'a-z0-9' < /dev/urandom | head -c4 || true)"
DAY="$(date -u +%F)"
LOCAL_RUN="$APP/runs/$SLUG/$DAY/$RUN_ID"
RUN_DIR="$REMOTE_BASE/$RUN_ID"
JOB_NAME="discovery-$RUN_ID"
export PYTHONPATH="$APP:$ROOT/apps/benchmark${PYTHONPATH:+:$PYTHONPATH}"

py() { (cd "$APP" && uv run -q --project "$APP" python "$@"); }

BUILD="$APP/.build"
LOG="$LOCAL_RUN/run.log"
STEPS="$LOCAL_RUN/steps.tsv"
STEP_NAME="" STEP_TAG="" STEP_T0=0
log() { echo "$(date -u +%FT%TZ) $*" | tee -a "$LOG"; }
step() {   # step <agent|human> <name>
  step_end
  STEP_TAG=$1 STEP_NAME=$2 STEP_T0=$(date +%s)
  log "[$STEP_TAG] ▶ $STEP_NAME"
}
step_end() {
  [[ -n "$STEP_NAME" ]] || return 0
  printf '%s\t%s\t%s\n' "$STEP_TAG" "$STEP_NAME" "$(( $(date +%s) - STEP_T0 ))" >> "$STEPS"
  STEP_NAME=""
}
die() { log "✗ $*"; exit 1; }

# The code + dependency bundle the server runs, laid out as <run dir>/code: site/ (linux py3.12
# wheels, so the server needs no internet), app/discovery + app/config.yaml (the effective,
# saved run config), benchmark/common, remote.sh. aml-etl is installed from the live
# packages/aml-etl source, not a release tag. Sets STAGE.
build_bundle() {
  mkdir -p "$BUILD"
  local lock_hash site
  lock_hash=$(cat "$APP/uv.lock" "$APP/pyproject.toml" "$ROOT/packages/aml-etl/pyproject.toml" | sha256sum | cut -c1-12)
  site="$BUILD/site-$lock_hash"
  if [[ ! -d "$site" ]]; then
    log "building linux/py3.12 dependency bundle ($lock_hash)"
    (cd "$APP" && uv export --frozen --no-dev --no-hashes --no-emit-project --no-emit-local -q) > "$BUILD/req.txt"
    rm -rf "$site.tmp"
    uv pip install -q --target "$site.tmp" --python-platform x86_64-manylinux_2_28 --python-version 3.12 --no-compile -r "$BUILD/req.txt"
    mv "$site.tmp" "$site"
  fi
  STAGE="$BUILD/$RUN_ID"
  mkdir -p "$STAGE/app" "$STAGE/benchmark"
  cp -a "$site" "$STAGE/site"
  uv pip install -q --target "$STAGE/site" --python-platform x86_64-manylinux_2_28 --python-version 3.12 --no-compile --no-deps "$ROOT/packages/aml-etl"
  cp -a "$APP/discovery" "$STAGE/app/"
  cp -a "$ROOT/apps/benchmark/common" "$STAGE/benchmark/"
  find "$STAGE/app" "$STAGE/benchmark" -name __pycache__ -prune -exec rm -rf {} +
  cp "$APP/remote/remote.sh" "$STAGE/remote.sh"
  py -c 'import sys; from discovery import settings; settings.dump(settings.load(), sys.argv[1])' "$STAGE/app/config.yaml"
  cp "$STAGE/app/config.yaml" "$LOCAL_RUN/config.yaml"
  log "bundle ready, config $(py -c 'import sys; from discovery import settings; print(settings.fingerprint(settings.load(sys.argv[1])))' "$LOCAL_RUN/config.yaml")"
}

# ---------------------------------------------------------------- dry-run / local modes
if [[ $MODE == dry ]]; then
  [[ -n "${HASH_SECRET:-}" ]] || { echo "(HASH_SECRET not set: using a placeholder for the dry run)"; export HASH_SECRET=placeholder; }
  echo "== window";  py -m discovery.sql window
  echo "== extract SQL (columns assumed present; key pads redacted; each batch adds its time range)"
  py -m discovery.sql extract --redact
  echo "== Job manifest of batch 1 (node/uid/rows/seeds filled at run time; a merge Job follows the batches)"
  py -m discovery.job --mode batch --batch 1 --seeds 1 \
     --run-id "$RUN_ID" --namespace "$JOB_NAMESPACE" --node "<node>" --uid 1000 --gid 1000 \
     --image "$JOB_IMAGE" --cpu "$JOB_CPU" --memory "$JOB_MEMORY" --timeout "$JOB_TIMEOUT" \
     --run-dir "$RUN_DIR" --customer "$CUSTOMER" --expected-rows 0 --priority-class "$JOB_PRIORITY_CLASS"
  exit 0
fi

mkdir -p "$LOCAL_RUN"
if [[ $MODE == local ]]; then
  step agent "discovery on $LOCAL_CSV (local)"
  py -c 'from discovery import settings; import sys; settings.dump(settings.load(), sys.argv[1])' "$LOCAL_RUN/config.yaml"
  py -m discovery.main --csv "$LOCAL_CSV" --out "$LOCAL_RUN/out" --work "$LOCAL_RUN/work" \
     --config "$LOCAL_RUN/config.yaml" --customer "$CUSTOMER" --run-id "$RUN_ID" --workers "${JOB_CPU%%.*}" 2>&1 | tee -a "$LOG"
  rm -rf "$LOCAL_RUN/work"
  step_end
  log "✓ report: $LOCAL_RUN/out/report.md"
  exit 0
fi

if [[ $MODE == docker ]]; then
  command -v docker >/dev/null || die "docker not found"
  trap 'rm -rf "$BUILD/$RUN_ID" "$BUILD/docker-$RUN_ID"' EXIT
  step agent "bundle for the Job container"
  build_bundle
  W="$BUILD/docker-$RUN_ID"
  mkdir -p "$W/in" "$W/out" "$W/work"
  mv "$STAGE" "$W/code"
  cp "$LOCAL_CSV" "$W/in/transactions.csv"
  ROWS=$(py -c 'import sys, polars as pl; print(pl.scan_csv(sys.argv[1], infer_schema=False).select(pl.len()).collect().item())' "$LOCAL_CSV")
  step agent "Job container ($JOB_IMAGE, --cpus $JOB_CPU, --memory $JOB_MEMORY, --network none)"
  docker run --rm --network none --user "$(id -u):$(id -g)" --cpus "$JOB_CPU" \
    --memory "$(printf '%s' "$JOB_MEMORY" | sed 's/Gi$/g/; s/Mi$/m/')" \
    --security-opt no-new-privileges --cap-drop ALL --read-only --tmpfs /tmp:size=2g \
    -v "$W:/work" \
    -e PYTHONPATH=/work/code/site:/work/code/app:/work/code/benchmark -e PYTHONDONTWRITEBYTECODE=1 -e HOME=/tmp \
    -e CUSTOMER="$CUSTOMER" -e RUN_ID="$RUN_ID" -e EXPECTED_ROWS="$ROWS" -e JOB_CPU="${JOB_CPU%%.*}" \
    -e OMP_NUM_THREADS="${JOB_CPU%%.*}" -e POLARS_MAX_THREADS="${JOB_CPU%%.*}" \
    "$JOB_IMAGE" /bin/sh -c 'exec nice -n 10 python -m discovery.main --csv /work/in/transactions.csv --out /work/out --work /work/work --config /work/code/app/config.yaml --customer "$CUSTOMER" --run-id "$RUN_ID" --expected-rows "$EXPECTED_ROWS" --workers "$JOB_CPU"' \
    2>&1 | tee -a "$LOG"
  cp "$W/out/report.md" "$LOCAL_RUN/report.md"
  step_end
  log "✓ report: $LOCAL_RUN/report.md"
  exit 0
fi

# ---------------------------------------------------------------- live run
for k in SSH_HOST SSH_JUMP SSH_JUMP_PASS SSH_PASS CLICKHOUSE_PASSWORD HASH_SECRET; do
  [[ -n "${!k:-}" ]] || die "$k is empty in $ENV_FILE"
done
for t in ssh uv tar; do command -v "$t" >/dev/null || die "missing local tool: $t"; done
[[ "$SSH_HOST" =~ ^[A-Za-z0-9.-]+$ ]] || die "bad SSH_HOST"
[[ "$SSH_JUMP" =~ ^[A-Za-z0-9._+-]+@[A-Za-z0-9.-]+$ ]] || die "bad SSH_JUMP"
[[ "$REMOTE_BASE" =~ ^/[A-Za-z0-9_./-]+$ && "$REMOTE_BASE" != *..* ]] || die "bad REMOTE_BASE"
[[ "$CH_NAMESPACE$CH_POD$REMOTE_USER" =~ ^[A-Za-z0-9._-]+$ ]] || die "bad CH_NAMESPACE / CH_POD / REMOTE_USER"

CTL_DIR="$(mktemp -d)"; chmod 700 "$CTL_DIR"
# -F is forwarded to the jump ssh that -J starts, so both hops accept a new host key
# and ask for a password (never a key). Passwords are chosen in askpass from the prompt.
cat > "$CTL_DIR/ssh_config" << 'EOF'
Host *
  StrictHostKeyChecking accept-new
  PreferredAuthentications password,keyboard-interactive
  PubkeyAuthentication no
  NumberOfPasswordPrompts 1
  ConnectTimeout 20
EOF
chmod 600 "$CTL_DIR/ssh_config"
cat > "$CTL_DIR/askpass" << 'EOF'
#!/bin/bash
prompt=${1:-}
jump_host=${SSH_JUMP#*@}
state=${ASKPASS_COUNT:-}
sent=0
[[ -n "$state" && -f "$state" ]] && sent=$(cat "$state" 2>/dev/null || echo 0)
mark() { [[ -n "$state" ]] && printf '%s' "$1" > "$state"; }
if [[ -n "$jump_host" && "$prompt" == *"$jump_host"* ]]; then
  printf '%s\n' "$SSH_JUMP_PASS"; mark 1
elif [[ -n "${SSH_HOST:-}" && "$prompt" == *"$SSH_HOST"* ]]; then
  printf '%s\n' "$SSH_PASS"; mark 1
elif [[ "$sent" != 1 ]]; then
  printf '%s\n' "$SSH_JUMP_PASS"; mark 1
else
  printf '%s\n' "$SSH_PASS"
fi
EOF
chmod 700 "$CTL_DIR/askpass"
: > "$CTL_DIR/ask.count"
SSH_OPTS=(-F "$CTL_DIR/ssh_config" -o ControlPath="$CTL_DIR/cm" -o StrictHostKeyChecking=accept-new
          -o ConnectTimeout=20 -o ServerAliveInterval=30 -o ServerAliveCountMax=6)
TARGET="$SSH_USER@$SSH_HOST"
VPN_STARTED=0 SSH_OPEN=0 REMOTE_MADE=0 CUR_JOB=""
export SSH_JUMP SSH_HOST SSH_JUMP_PASS SSH_PASS

rs() { ssh "${SSH_OPTS[@]}" -o ControlMaster=no -o BatchMode=yes "$TARGET" "$@"; }
remote() { local a; a=$(printf '%q ' "$@"); rs "bash $(printf '%q' "$RUN_DIR/code/remote.sh") $a"; }
q() { printf '%q ' "$@"; }

# ch <out|-> : run one SQL (stdin) in ClickHouse; password goes first on stdin, never in argv
ch() {
  { printf '%s\n' "$CLICKHOUSE_PASSWORD"; cat; } | remote ch "$REMOTE_USER" "$CH_NAMESPACE" "$CH_POD" "$1"
}

cleanup() {
  local rc=$?
  set +e
  trap - EXIT INT TERM
  step_end
  if [[ $SSH_OPEN == 1 && $REMOTE_MADE == 1 ]]; then
    log "[agent] cleanup on server: job, extract, cache and code (out/ stays)"
    remote cleanup "$RUN_DIR" "$REMOTE_USER" "$JOB_NAMESPACE" "$CUR_JOB" 2>&1 | tee -a "$LOG"
  fi
  if [[ $SSH_OPEN == 1 ]]; then ssh "${SSH_OPTS[@]}" -O exit "$TARGET" >/dev/null 2>&1; fi
  rm -rf "$CTL_DIR" "$BUILD/$RUN_ID" "$BUILD/$RUN_ID.tgz"
  # if [[ $VPN_STARTED == 1 ]]; then log "[agent] VPN down"; "$APP/vpn.sh" down 2>&1 | tee -a "$LOG"; fi
  if [[ $rc -eq 0 ]]; then log "✓ finished: $LOCAL_RUN/report.md"
  else log "✗ stopped (exit $rc). Server: $RUN_DIR (out/ kept for inspection). Local log: $LOG"; fi
  exit $rc
}
trap cleanup EXIT
trap 'exit 130' INT TERM

log "run $RUN_ID  customer=$CUSTOMER  server=$TARGET via $SSH_JUMP  window=$(py -m discovery.sql window)"

# ---------------------------------------------------------------- 2. bundle
step agent "build bundle"
build_bundle
tar -czf "$STAGE.tgz" -C "$STAGE" .
rm -rf "$STAGE"
log "bundle $(du -h "$STAGE.tgz" | cut -f1), config $(py -c 'import sys; from discovery import settings; print(settings.fingerprint(settings.load(sys.argv[1])))' "$LOCAL_RUN/config.yaml")"

# ---------------------------------------------------------------- 3. VPN (commented out)
# if "$APP/vpn.sh" status 2>/dev/null | grep -q running; then
#   log "VPN already up: leaving it as it is"
# else
#   step human "VPN up (sudo / VPN password if asked)"
#   "$APP/vpn.sh" up 2>&1 | tee -a "$LOG"
#   VPN_STARTED=1
# fi
log "VPN step skipped"

# ---------------------------------------------------------------- 4. ssh + host checks
# ssh -J "$SSH_JUMP" "$TARGET"
#   SSH_JUMP_PASS  password for the jump host (hack@10.10.10.1)
#   SSH_PASS       password for the server (ubuntu@vm-1)
# both come from $ENV_FILE and are handed to ssh by $CTL_DIR/askpass, never on the command line.
step agent "ssh + host checks"
env SSH_ASKPASS="$CTL_DIR/askpass" SSH_ASKPASS_REQUIRE=force ASKPASS_COUNT="$CTL_DIR/ask.count" \
  ssh "${SSH_OPTS[@]}" -o ControlMaster=auto -o ControlPersist=1800 \
  -J "$SSH_JUMP" "$TARGET" true \
  || die "ssh -J $SSH_JUMP $TARGET failed"
SSH_OPEN=1
HOST="$(rs "bash -s -- $(q host-check "$REMOTE_BASE" "$REMOTE_USER" "$CH_NAMESPACE" "$CH_POD" "$JOB_NAMESPACE" "$SSH_HOST")" < "$APP/remote/remote.sh")"
echo "$HOST" | sed 's/^/  host: /' | tee -a "$LOG"
hv() { echo "$HOST" | awk -F= -v k="$1" '$1 == k {print substr($0, length(k) + 2)}'; }
NODE="${JOB_NODE:-$(hv node)}"; RUID=$(hv uid); RGID=$(hv gid)
[[ -n "$NODE" ]] || die "cannot tell which Kubernetes node is $SSH_HOST (set JOB_NODE)"
[[ "$RUID" =~ ^[0-9]+$ && "$RUID" != 0 ]] || die "user $REMOTE_USER not found (or is root)"
[[ "$(hv pod_phase)" == Running ]] || die "ClickHouse pod $CH_NAMESPACE/$CH_POD is not Running"
[[ "$(hv can_create_jobs)" == yes ]] || die "$REMOTE_USER may not create jobs in namespace $JOB_NAMESPACE"
MEM_NEED_KB=$(py -c 'import re,sys; m=re.fullmatch(r"(\d+)(Ki|Mi|Gi|Ti)?", sys.argv[1]); print(int(m.group(1)) * {None: 1/1024, "Ki": 1, "Mi": 1024, "Gi": 1024**2, "Ti": 1024**3}[m.group(2)])' "$JOB_MEMORY" | cut -d. -f1)
(( $(hv mem_avail_kb) > MEM_NEED_KB + 2*1024*1024 )) || die "server has $(( $(hv mem_avail_kb) / 1024 )) MiB free; the Job may use up to $JOB_MEMORY plus headroom. Lower JOB_MEMORY or run later."
LOAD_PCT=$(awk -v l="$(hv load1)" -v n="$(hv nproc)" 'BEGIN {printf "%d", 100 * l / n}')
(( LOAD_PCT < 85 )) || log "⚠ server load is ${LOAD_PCT}% of its CPUs; the Job is capped at $JOB_CPU CPU and runs at low priority"

# ---------------------------------------------------------------- 5. run folder + upload
step agent "create $RUN_DIR and upload bundle"
# sudo on the server uses SSH_PASS (the ubuntu@vm-1 password). It is the first line of stdin, never an argument.
mk=$(printf 'mkdir -p %q && mkdir -m 700 %q && mkdir %q %q %q %q && chown -R %q %q' \
  "$REMOTE_BASE" "$RUN_DIR" \
  "$RUN_DIR/in" "$RUN_DIR/out" "$RUN_DIR/work" "$RUN_DIR/code" \
  "${REMOTE_USER}:" "$RUN_DIR")
printf '%s\n' "$SSH_PASS" | rs "sudo -S -p '' bash -c $(printf '%q' "$mk")"
rs "tar -xzf - -C $(q "$RUN_DIR/code")" < "$STAGE.tgz"
REMOTE_MADE=1
rm -f "$STAGE.tgz"

# ---------------------------------------------------------------- 6. ClickHouse preflight
step agent "ClickHouse preflight"
SCHEMA="$LOCAL_RUN/schema.tsv"      # column names and types only
py -m discovery.sql schema | ch - > "$SCHEMA"
[[ -s "$SCHEMA" ]] || die "could not read the table schema"
log "table has $(wc -l < "$SCHEMA") columns"
py -m discovery.sql pii-check --columns "$SCHEMA" 2>&1 | tee -a "$LOG" || die "fix HASH_COLUMNS / KEEP_COLUMNS, then rerun"
grep -q $'^txn_timestamp\t' "$SCHEMA" || die "table has no txn_timestamp column"
ENGINE=$(py -m discovery.sql engine | ch - | tail -n1)
FINAL=$(py -m discovery.sql final --engine "$ENGINE")
log "engine $ENGINE (FINAL: $FINAL)"
ROWS=$(py -m discovery.sql count --engine "$ENGINE" | ch - | tail -n1)
[[ "$ROWS" =~ ^[0-9]+$ ]] || die "row count failed: $ROWS"
(( ROWS > 0 )) || die "no transactions in the window"
log "rows in window: $ROWS"
GOT=$(py -m discovery.sql hmac-check | ch - | tail -n1)
WANT=$(py -m discovery.sql hmac)
[[ "$GOT" == "$WANT" ]] || die "HMAC test vector differs between ClickHouse and Python"
log "HMAC test vector matches"
# Measured: ~3.6 KB of Job memory per row (538k rows -> 1.9 GB peak). The window is cut into
# time batches that each fit JOB_MEMORY, so no Job is OOM-killed.
BATCH_MAX=$(( (MEM_NEED_KB - 512 * 1024) / 4 - 1 ))
if [[ -n "${BATCH_ROWS:-}" ]]; then
  [[ "$BATCH_ROWS" =~ ^[0-9]+$ ]] || die "bad BATCH_ROWS: $BATCH_ROWS"
  if (( BATCH_ROWS < BATCH_MAX )); then BATCH_MAX=$BATCH_ROWS; fi
fi
(( BATCH_MAX >= 1000 )) || die "JOB_MEMORY=$JOB_MEMORY leaves no room for a batch; raise it"
HOURLY="$LOCAL_RUN/hourly.tsv"      # row counts per hour only
py -m discovery.sql hourly --engine "$ENGINE" | ch - > "$HOURLY"
PLAN_FILE="$LOCAL_RUN/batches.tsv"  # index, start, end (UTC), rows, seeds
py -m discovery.batches plan --hourly "$HOURLY" --rows "$ROWS" --max-rows "$BATCH_MAX" > "$PLAN_FILE" 2> "$LOCAL_RUN/plan.err" \
  || die "cannot cut the window into batches: $(tail -n1 "$LOCAL_RUN/plan.err")"
mapfile -t PLAN < "$PLAN_FILE"
NB=${#PLAN[@]}
BIGGEST=$(cut -f4 "$PLAN_FILE" | sort -n | tail -n1)
log "$NB batches of up to $BIGGEST rows (at most $BATCH_MAX fit JOB_MEMORY=$JOB_MEMORY)"
NEED_KB=$(( BIGGEST * 3 + 1024 * 1024 ))         # ~2 KB/row CSV + cache of one batch, plus 1 GiB margin
(( $(hv disk_avail_kb) > NEED_KB )) || die "not enough disk under $REMOTE_BASE: need ~$(( NEED_KB / 1024 )) MiB"

# run_job <single|batch|merge> <batch> <expected rows> <seeds> <batches>: render, apply and wait for
# one Job; its log is appended to job.log, then the finished Job is deleted.
JOB_SECONDS=$(py -c 'from discovery.job import seconds; import sys; print(seconds(sys.argv[1]))' "$JOB_TIMEOUT")
mkdir -p "$LOCAL_RUN/jobs"
run_job() {
  local mode=$1 k=$2 rows=$3 seeds=$4 nb=$5 name state last="" deadline since
  case $mode in batch) name="$JOB_NAME-b$k" ;; merge) name="$JOB_NAME-merge" ;; *) name=$JOB_NAME ;; esac
  py -m discovery.job --mode "$mode" --batch "$k" --batches "$nb" --seeds "$seeds" \
     --run-id "$RUN_ID" --namespace "$JOB_NAMESPACE" --node "$NODE" --uid "$RUID" --gid "$RGID" \
     --image "$JOB_IMAGE" --cpu "$JOB_CPU" --memory "$JOB_MEMORY" --timeout "$JOB_TIMEOUT" \
     --run-dir "$RUN_DIR" --customer "$CUSTOMER" --expected-rows "$rows" --priority-class "$JOB_PRIORITY_CLASS" \
     > "$LOCAL_RUN/jobs/$name.yaml"
  rs "mkdir -p $(q "$RUN_DIR/out/jobs") && cat > $(q "$RUN_DIR/out/jobs/$name.yaml")" < "$LOCAL_RUN/jobs/$name.yaml"
  remote own-dir "$RUN_DIR" "$REMOTE_USER"
  CUR_JOB=$name
  remote kube "$REMOTE_USER" apply -f "$RUN_DIR/out/jobs/$name.yaml" | tee -a "$LOG"
  deadline=$(( $(date +%s) + JOB_SECONDS + 600 ))
  since=$(date +%s)
  while :; do
    state=$(remote job-state "$REMOTE_USER" "$JOB_NAMESPACE" "$name" || echo unknown)
    [[ "$state" != "$last" ]] && log "job $name: $state" && last=$state
    case "$state" in
      succeeded) break ;;
      failed|failed:*|missing)
                      remote kube "$REMOTE_USER" logs -n "$JOB_NAMESPACE" "job/$name" --tail=40 2>&1 | tee -a "$LOG"
                      if [[ "$state" == failed:OOMKilled && $mode == batch ]]; then
                        die "job $name ran out of memory with $rows rows (JOB_MEMORY=$JOB_MEMORY): set BATCH_ROWS=$(( rows * 3 / 4 )) or raise JOB_MEMORY"
                      fi
                      [[ "$state" == failed:OOMKilled ]] && die "job $name ran out of memory (JOB_MEMORY=$JOB_MEMORY); raise JOB_MEMORY"
                      die "job $name $state" ;;
      pending:ErrImagePull|pending:ImagePullBackOff|pending:InvalidImageName)
                      die "the node cannot pull $JOB_IMAGE; set JOB_IMAGE to an image the cluster already has (python 3.12)" ;;
      pending:*) (( $(date +%s) - since < JOB_PENDING_TIMEOUT )) || die "job $name still $state after ${JOB_PENDING_TIMEOUT}s (not enough free CPU/memory on $NODE?)" ;;
      running) since=$(date +%s) ;;
    esac
    (( $(date +%s) < deadline )) || die "job $name did not finish in time"
    sleep 20
  done
  { echo "== $name"; remote kube "$REMOTE_USER" logs -n "$JOB_NAMESPACE" "job/$name" 2>&1 || true; } >> "$LOCAL_RUN/job.log"
  tail -n 3 "$LOCAL_RUN/job.log" | tee -a "$LOG"
  remote kube "$REMOTE_USER" delete job -n "$JOB_NAMESPACE" "$name" --ignore-not-found --wait=true >/dev/null 2>&1 || true
  CUR_JOB=""
}

# ---------------------------------------------------------------- 7. batches, one at a time
for line in "${PLAN[@]}"; do
  IFS=$'\t' read -r k b_start b_end b_rows b_seeds <<< "$line"
  step agent "batch $k/$NB: extract $b_rows rows, $b_start to $b_end UTC"
  py -m discovery.sql extract --columns "$SCHEMA" --engine "$ENGINE" --start "$b_start" --end "$b_end" \
    | ch "$RUN_DIR/in/batch-$k.csv" | tee -a "$LOG"
  step agent "batch $k/$NB: K8s Job ($b_seeds seeds)"
  run_job batch "$k" "$b_rows" "$b_seeds" "$NB"
  remote batch-done "$RUN_DIR" "$REMOTE_USER" "$k"
done

# ---------------------------------------------------------------- 8. merge
step agent "merge $NB batches (K8s Job)"
run_job merge 0 "$ROWS" 0 "$NB"

# ---------------------------------------------------------------- 9. download report.md only
step agent "download report.md"
rs "cat $(q "$RUN_DIR/out/report.md")" > "$LOCAL_RUN/report.md"
[[ -s "$LOCAL_RUN/report.md" ]] || die "report.md is empty"
step_end
{
  echo
  echo "## Run log (agent share)"
  echo
  echo "| Step | Done by | Seconds |"
  echo "| --- | --- | --- |"
  awk -F'\t' '{printf "| %s | %s | %s |\n", $2, $1, $3}' "$STEPS"
  awk -F'\t' '{t += $3; if ($1 == "agent") a += $3} END {if (t > 0) printf "\nAgent share of run time: %d%% (%d of %d s). Analyst review time is added when verdicts come back.\n", 100 * a / t, a, t}' "$STEPS"
} >> "$LOCAL_RUN/report.md"

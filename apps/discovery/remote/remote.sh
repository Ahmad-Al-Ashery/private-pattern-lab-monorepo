#!/usr/bin/env bash
# Runs ON THE SERVER, called by run.sh over ssh. It only ever:
#   - reads host facts (CPU, load, memory, disk, node name)          host-check
#   - runs one read-only ClickHouse query through kubectl exec        ch
#   - creates / watches / deletes the run's Jobs (discovery-<run id>-*) kube, job-state
#   - creates and deletes files inside its own run folder             own-dir, batch-done, cleanup
# Nothing else on the server is started, stopped or changed.
#
# kubectl runs as REMOTE_USER. When that is the SSH user, it runs directly.
# A different user is reached with: sudo su - <user> -c "KUBECTL_REMOTE_COMMAND_WEBSOCKETS=false kubectl ..."
set -euo pipefail

SUDO=""
[[ $(id -u) -eq 0 ]] || SUDO="sudo -n"
q() { printf '%q ' "$@"; }
die() { echo "remote: $*" >&2; exit 1; }

# A run folder is <base>/<YYYYmmdd-HHMMSS-xxxx>; refuse anything else before rm -rf.
check_run_dir() {
  [[ "$1" =~ ^/[A-Za-z0-9_./-]+/[0-9]{8}-[0-9]{6}-[a-z0-9]{4}$ ]] || die "refusing unexpected run dir: $1"
  [[ "$1" != *..* ]] || die "refusing run dir with ..: $1"
}

as_user() {   # $1 user, $2 shell command string (already quoted)
  if [[ "$1" == "$(id -un)" ]]; then
    bash -lc "$2"
  else
    $SUDO su - "$1" -c "$2"
  fi
}

kube() {      # $1 user, rest = kubectl args
  local u=$1; shift
  as_user "$u" "KUBECTL_REMOTE_COMMAND_WEBSOCKETS=false kubectl $(q "$@")"
}

cmd=${1:-}; shift || true
case "$cmd" in

  host-check)   # REMOTE_BASE REMOTE_USER CH_NAMESPACE CH_POD JOB_NAMESPACE HOST_IP
    base=$1 ru=$2 ns=$3 pod=$4 jns=$5 ip=$6
    probe=$base; while [[ ! -d "$probe" ]]; do probe=$(dirname "$probe"); done
    echo "nproc=$(nproc)"
    echo "load1=$(cut -d' ' -f1 /proc/loadavg)"
    echo "mem_avail_kb=$(awk '/MemAvailable/ {print $2}' /proc/meminfo)"
    echo "disk_avail_kb=$(df -Pk "$probe" | awk 'NR==2 {print $4}')"
    echo "uid=$(id -u "$ru")"
    echo "gid=$(id -g "$ru")"
    echo "pod_phase=$(kube "$ru" get pod -n "$ns" "$pod" -o 'jsonpath={.status.phase}' 2>/dev/null || echo unknown)"
    echo "can_create_jobs=$(kube "$ru" auth can-i create jobs -n "$jns" 2>/dev/null || echo no)"
    node=$(kube "$ru" get nodes -o 'jsonpath={range .items[*]}{.metadata.name}{" "}{.status.addresses[?(@.type=="InternalIP")].address}{"\n"}{end}' 2>/dev/null \
      | awk -v ip="$ip" '$2 == ip {print $1; exit}' || true)
    if [[ -z "$node" ]]; then
      h=$(hostname)
      for cand in "$h" "$ip"; do
        [[ -n "$cand" ]] || continue
        kube "$ru" get node "$cand" -o name >/dev/null 2>&1 && node=$cand && break
      done
    fi
    if [[ -z "$node" ]]; then
      nodes=$(kube "$ru" get nodes -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null || true)
      [[ $(printf '%s\n' "$nodes" | grep -c .) -eq 1 ]] && node=$(printf '%s\n' "$nodes" | head -n1)
    fi
    echo "node=$node"
    ;;

  own-dir)      # RUN_DIR REMOTE_USER : hand the run folder to REMOTE_USER (the Job runs as that uid)
    check_run_dir "$1"
    if [[ "$2" == "$(id -un)" ]]; then
      chown -R "$2:" "$1"
      chmod 700 "$1"
    else
      $SUDO chown -R "$2:" "$1"
      $SUDO chmod 700 "$1"
    fi
    ;;

  ch)           # REMOTE_USER CH_NAMESPACE CH_POD OUT ; stdin = password line, then the SQL
    ru=$1 ns=$2 pod=$3 out=$4
    # The inner shell reads the password from stdin (never on a command line here),
    # then kubectl exec -i forwards the rest of stdin (the SQL) to clickhouse-client.
    inner="IFS= read -r P; KUBECTL_REMOTE_COMMAND_WEBSOCKETS=false exec kubectl exec -i -n $(q "$ns") $(q "$pod") -- clickhouse-client --password=\"\$P\""
    if [[ "$out" == "-" ]]; then
      as_user "$ru" "$inner"
    else
      check_run_dir "$(dirname "$(dirname "$out")")"
      # lowest CPU and IO priority on the host for the copy to disk
      as_user "$ru" "$inner" | nice -n 19 ionice -c3 cat > "$out"
      [[ "$(head -c1 "$out")" == '"' ]] || die "extract does not start with a CSV header"
      echo "lines=$(nice -n 19 wc -l < "$out")"
      echo "bytes=$(stat -c %s "$out")"
    fi
    ;;

  kube)         # REMOTE_USER kubectl-args...
    kube "$@"
    ;;

  job-state)    # REMOTE_USER NAMESPACE JOB -> succeeded | failed[:<reason>] | running | pending:<reason> | missing
    ru=$1 ns=$2 job=$3
    st=$(kube "$ru" get job -n "$ns" "$job" -o 'jsonpath={.status.succeeded}/{.status.failed}' 2>/dev/null) || { echo missing; exit 0; }
    [[ "${st%%/*}" == 1 ]] && { echo succeeded; exit 0; }
    if [[ -n "${st##*/}" && "${st##*/}" != 0 ]]; then
      why=$(kube "$ru" get pods -n "$ns" -l "job-name=$job" -o 'jsonpath={.items[0].status.containerStatuses[0].state.terminated.reason}' 2>/dev/null || true)
      echo "failed${why:+:$why}"; exit 0
    fi
    phase=$(kube "$ru" get pods -n "$ns" -l "job-name=$job" -o 'jsonpath={.items[0].status.phase}' 2>/dev/null || true)
    reason=$(kube "$ru" get pods -n "$ns" -l "job-name=$job" -o 'jsonpath={.items[0].status.containerStatuses[0].state.waiting.reason}' 2>/dev/null || true)
    if [[ "$phase" == Running ]]; then echo running
    else echo "pending:${reason:-${phase:-scheduling}}"; fi
    ;;

  batch-done)   # RUN_DIR REMOTE_USER BATCH : delete one batch's extract and cache (its results stay in work/batches)
    rd=$1 ru=$2 k=$3
    check_run_dir "$rd"
    [[ "$k" =~ ^[0-9]+$ ]] || die "bad batch: $k"
    if [[ "$ru" == "$(id -un)" ]]; then rm -rf -- "$rd/in/batch-$k.csv" "$rd/work/cache-$k"
    else $SUDO rm -rf -- "$rd/in/batch-$k.csv" "$rd/work/cache-$k"; fi
    ;;

  cleanup)      # RUN_DIR REMOTE_USER NAMESPACE JOB : delete our Job and the raw/derived data, keep out/
    rd=$1 ru=$2 ns=$3 job=$4
    check_run_dir "$rd"
    if [[ -n "$job" ]]; then
      kube "$ru" delete job -n "$ns" "$job" --ignore-not-found --wait=true --cascade=foreground --timeout=120s >/dev/null 2>&1 \
        || echo "remote: could not delete job $job (check: kubectl get job -n $ns $job)" >&2
    fi
    if [[ "$ru" == "$(id -un)" ]]; then rm -rf -- "$rd/in" "$rd/work" "$rd/code"
    else $SUDO rm -rf -- "$rd/in" "$rd/work" "$rd/code"; fi
    echo "kept: $(ls -1 "$rd" 2>/dev/null | tr '\n' ' ')"
    ;;

  *) die "usage: remote.sh {host-check|own-dir|ch|kube|job-state|batch-done|cleanup} ..." ;;
esac

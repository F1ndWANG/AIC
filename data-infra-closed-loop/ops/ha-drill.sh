#!/usr/bin/env bash
# Run a disposable three-broker Kafka exercise against test-only metadata and objects.
set -euo pipefail

project_root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
cd -- "$project_root"
image=${1:?Pass the service image built with INCLUDE_SCALE=1}
report=${2:-runtime/ha-benchmark.json}
: "${CLOSEDLOOP_POSTGRES_DSN:?Configure a dedicated empty PostgreSQL database}"
: "${CLOSEDLOOP_S3_BUCKET:?Configure a test S3 bucket}"
: "${CLOSEDLOOP_S3_PREFIX:?Configure a dedicated test S3 prefix}"
[[ ! -e "$report" ]]
mkdir -p -- "$(dirname -- "$report")"

project="closedloop-ha-${RANDOM}-${RANDOM}"
benchmark="${project}-benchmark"
compose=(docker compose -p "$project" -f ops/compose.kafka-ha.yaml)
marker_dir=/tmp/closedloop-ha
export CLOSEDLOOP_KAFKA_BOOTSTRAP=127.0.0.1:19091,127.0.0.1:19092,127.0.0.1:19093

cleanup() {
  local result=$?
  trap - EXIT
  if ((result != 0)); then
    docker logs --tail=120 "$benchmark" || true
    "${compose[@]}" logs --tail=55 || true
  fi
  if [[ -n "${benchmark_created:-}" ]]; then
    docker rm -f "$benchmark" >/dev/null 2>&1 || true
  fi
  "${compose[@]}" down --volumes >/dev/null 2>&1 || true
  exit "$result"
}
trap cleanup EXIT

wait_marker() {
  local marker=$1
  local deadline=$((SECONDS + 160))
  while ((SECONDS < deadline)); do
    if docker exec "$benchmark" test -f "$marker_dir/$marker"; then
      return 0
    fi
    [[ $(docker inspect --format '{{.State.Running}}' "$benchmark") == true ]] || return 1
    sleep 2
  done
  printf 'Benchmark marker did not arrive: %s\n' "$marker" >&2
  return 1
}

"${compose[@]}" up -d
docker run -d --name "$benchmark" --network host \
  -e CLOSEDLOOP_POSTGRES_DSN -e CLOSEDLOOP_S3_ENDPOINT -e CLOSEDLOOP_S3_BUCKET -e CLOSEDLOOP_S3_PREFIX \
  -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN -e AWS_DEFAULT_REGION \
  -e CLOSEDLOOP_KAFKA_BOOTSTRAP -e CLOSEDLOOP_REQUIRE_CONTRACT=1 \
  "$image" python -m closedloop.benchmark --external --records "${CLOSEDLOOP_HA_RECORDS:-600}" \
  --partitions 6 --replicas 3 --min-isr 2 --consumers 2 --workers 4 \
  --payload-bytes "${CLOSEDLOOP_HA_PAYLOAD_BYTES:-1024}" --batch-size 50 \
  --staging-workers "${CLOSEDLOOP_HA_STAGING_WORKERS:-8}" --row-sql-reference \
  --fault-dir "$marker_dir" --output "$marker_dir/report.json"
benchmark_created=1
wait_marker fault-ready.json
broker_id=$(docker exec "$benchmark" python -c 'import json; print(json.load(open("/tmp/closedloop-ha/fault-ready.json"))["broker_id"])')
case "$broker_id" in
  1|2|3) ;;
  *) printf 'Unexpected lab broker ID\n' >&2; exit 1 ;;
esac
broker_container=$("${compose[@]}" ps -q "kafka-$broker_id")
printf 'Stopping lab broker %s, leader of partition 0\n' "$broker_id"
"${compose[@]}" kill --signal SIGKILL "kafka-$broker_id"
[[ $(docker inspect --format '{{.State.Running}}' "$broker_container") == false ]]
docker exec "$benchmark" touch "$marker_dir/broker-stopped"
wait_marker restart-ready.json
printf 'Restarting lab broker %s after degraded-phase reconciliation\n' "$broker_id"
"${compose[@]}" start "kafka-$broker_id"
docker exec "$benchmark" touch "$marker_dir/broker-restarted"
[[ $(docker wait "$benchmark") == 0 ]]
docker cp "$benchmark:$marker_dir/report.json" "$report"
cat -- "$report"

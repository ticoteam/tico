#!/usr/bin/env bash
# Scratch: the arms of one remote run (scripts/remote.py), all on the image's own Python, venv and SQLite.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
R=$PWD
OUT=$(mktemp -d)
chmod 777 "$OUT"
lscpu | grep -E 'Model name|Thread|Core|^CPU\(s\)|L3|NUMA node0'
uname -r
IMAGE=ghcr.io/ticoteam/tico:v0.6.582
docker pull -q $IMAGE || exit 1
grep -hE '^(pytest|pytest-xdist|execnet|iniconfig|pluggy|httpx|httpcore)==' backend/requirements-dev.txt | sort -u > "$OUT/req.txt"
docker run --rm --entrypoint sh -v "$R:/work" -v "$OUT:/o" -w /work $IMAGE -c '/usr/local/bin/python3 -m pip install -q --target /o/extra -r /o/req.txt' 2>&1 | tail -5
first=$(lscpu -p=cpu,core | grep -v '^#' | sort -t, -k2,2n -u | cut -d, -f1 | paste -sd,)
echo "one thread of each core: $first"

# arm NAME CPUS [docker options...]: one process
arm() {
  local name=$1 cpus=$2
  shift 2
  timeout 600 docker run --rm --init --privileged --pid=host --entrypoint /opt/tico/.venv/bin/python --cpuset-cpus "$cpus" \
    -v "${TREE:-$R}:/work" -v "$OUT:/o" -v "$OUT:$OUT" -w /work -e PYTHONPATH=/work:/o/extra -e BENCH_ARM="$name" "$@" $IMAGE \
    -m pytest -n 0 -q -p no:cacheprovider -o faulthandler_timeout=0 bench_overlap/bench_stmts.py 2>&1 | grep -E '^\.?(RESULT|ARM|LRU|MEM|FAILED|E  )|passed|failed|rror' | sed 's/^\.//' | tail -70
}

arm study "$first" -e BENCH_WHAT=study | tee "$OUT/smoke"
grep -q MEM "$OUT/smoke" || { echo "the smoke arm did not run"; exit 1; }
for pass in 1 2 3; do
  echo "== pass $pass"
  for size in 128 192 256 384 512; do
    arm "cache-$size" "$first" -e BENCH_WHAT=cpu -e BENCH_STMTS=$size -e 'BENCH_LEVELS=1,4' -e BENCH_ROUNDS=3 -e BENCH_SECS=3
  done
done
exit 0

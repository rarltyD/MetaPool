#!/usr/bin/env bash
# Reference runs of unmodified Kaiju 1.10.3 for the MetaPool large-database test.
#
# Usage:
#   bash run_reference_kaiju.sh KAIJU_ENGINE_DIR DB_DIR SAMPLES_TSV OUTPUT_DIR [THREADS]
#
# KAIJU_ENGINE_DIR  1.10.3-upstream-linux-ubuntu24-v1 (from MetaPool's linux/metapool-linux-packages-v1.tar)
# DB_DIR            folder with kaiju_db_nr_euk.fmi, nodes.dmp, names.dmp
# SAMPLES_TSV       one line per sample: name<TAB>R1[<TAB>R2]  (R2 only for paired-end)
# OUTPUT_DIR        new folder; it must not exist yet
#
# Every sample runs twice, MEM and Greedy, with explicit Kaiju defaults and -v
# (column 4 = match length in MEM, score in Greedy). Inputs, database, binary and
# machine are recorded with SHA-256 so the MetaPool runs can prove they used the same.
set -euo pipefail

ENGINE=${1:?engine dir}; DB=${2:?database dir}; SAMPLES=${3:?samples tsv}; OUT=${4:?output dir}
THREADS=${5:-$(nproc)}
EXPECTED_KAIJU_SHA256=07111ce1a5140208aa0e7d9077c30c86bdd0e0b6e214c6b7e3229b0e00949fca
KAIJU="$ENGINE/bin/kaiju"
shopt -s nullglob
indexes=("$DB"/*.fmi)
[ "${#indexes[@]}" = 1 ] || { echo "DB_DIR must contain exactly one .fmi file" >&2; exit 1; }
FMI=${indexes[0]}
NODES="$DB/nodes.dmp"

[ -e "$OUT" ] && { echo "Output folder exists; choose a new one: $OUT" >&2; exit 1; }
for f in "$KAIJU" "$ENGINE/libexec/kaiju" "$FMI" "$NODES" "$SAMPLES"; do
  [ -f "$f" ] || { echo "Missing file: $f" >&2; exit 1; }
done
actual=$(sha256sum "$ENGINE/libexec/kaiju" | cut -d' ' -f1)
[ "$actual" = "$EXPECTED_KAIJU_SHA256" ] || { echo "Kaiju binary is not the pinned 1.10.3 build" >&2; exit 1; }

mkdir -p "$OUT/mem" "$OUT/greedy" "$OUT/logs"
exec > >(tee -a "$OUT/logs/run.log") 2>&1
echo "MetaPool reference Kaiju runs — started $(date -Is)"

{
  echo "date: $(date -Is)"
  echo "host: $(uname -a)"
  grep -m1 'model name' /proc/cpuinfo || true
  echo "cpus: $(nproc)  threads used: $THREADS"
  free -g
  echo "kaiju: $("$KAIJU" 2>&1 | grep -m1 -i 'kaiju' || true)"
  echo "kaiju sha256: $actual"
} > "$OUT/logs/machine.txt"

echo "Hashing inputs and database (the .fmi takes several minutes)…"
: > "$OUT/inputs.sha256"
while IFS=$'\t' read -r name r1 r2 || [ -n "${name:-}" ]; do
  [ -z "${name:-}" ] && continue
  case "$name" in \#*) continue;; esac
  [ -f "$r1" ] || { echo "Missing R1 for $name: $r1" >&2; exit 1; }
  if [ -n "${r2:-}" ]; then [ -f "$r2" ] || { echo "Missing R2 for $name: $r2" >&2; exit 1; }; fi
  sha256sum "$r1" ${r2:+"$r2"} >> "$OUT/inputs.sha256"
done < "$SAMPLES"
cp "$SAMPLES" "$OUT/samples.tsv"
ls -la "$DB" > "$OUT/database-files.txt"
database_files=("$FMI" "$NODES")
[ -f "$DB/names.dmp" ] && database_files+=("$DB/names.dmp")
sha256sum "${database_files[@]}" > "$OUT/database.sha256"

TIME=""
[ -x /usr/bin/time ] && TIME="/usr/bin/time -v"
printf 'sample\tmode\texit\tseconds\n' > "$OUT/runs.tsv"

run() {  # mode name r1 r2
  local mode=$1 name=$2 r1=$3 r2=$4 start end code=0
  local options
  if [ "$mode" = mem ]; then options=(-a mem -m 11 -x)
  else options=(-a greedy -e 3 -m 11 -s 65 -E 0.01 -x); fi
  echo "$(date -Is)  $mode  $name"
  start=$(date +%s)
  $TIME "$KAIJU" -t "$NODES" -f "$FMI" -i "$r1" ${r2:+-j "$r2"} -z "$THREADS" "${options[@]}" -v \
    -o "$OUT/$mode/$name.kaiju.out" 2> "$OUT/logs/$mode-$name.stderr.txt" || code=$?
  end=$(date +%s)
  printf '%s\t%s\t%s\t%s\n' "$name" "$mode" "$code" "$((end - start))" >> "$OUT/runs.tsv"
  [ "$code" = 0 ] || echo "  FAILED (exit $code), see logs/$mode-$name.stderr.txt"
}

for mode in mem greedy; do
  while IFS=$'\t' read -r name r1 r2 || [ -n "${name:-}" ]; do
    [ -z "${name:-}" ] && continue
    case "$name" in \#*) continue;; esac
    run "$mode" "$name" "$r1" "${r2:-}"
  done < "$SAMPLES"
done

( cd "$OUT" && find mem greedy -name '*.kaiju.out' -exec sha256sum {} + | sort -k2 > outputs.sha256 )
echo "Finished $(date -Is). Results: $OUT"
column -t "$OUT/runs.tsv" 2>/dev/null || cat "$OUT/runs.tsv"

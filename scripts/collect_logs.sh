#!/bin/bash
# MetaPool: what this PC's analyses keep in Linux, to see how they ran. Read-only: it copies small files (the
# jobs' manifests, states, command journals, logs and checkpoints) and lists the rest; it changes nothing.
# collect_logs.ps1 runs it: bash collect_logs.sh <output folder> [first day of the jobs, YYYYMMDD]
#
# Everything is gathered on Linux's own disk first, then written to the output folder (a Windows drive) as one
# file, linux.tar.gz. A file written to a Windows drive from Linux costs ~20 ms, so the logs of many analyses would
# take hours, copied there one by one. Each step's start is shown and kept in timings.txt; a listing or size count
# that runs over LIMIT seconds is cut, and timings.txt says so.
set -u
shopt -s nullglob
OUT=${1:?the output folder}
SINCE=${2:-20261210}
LIMIT=${METAPOOL_COLLECT_LIMIT:-300}
mkdir -p "$OUT" || exit 1
# On Linux's own disk unless it has under 1 GiB free (then straight into the output folder, slowly, as the first
# version did, and without linux.tar.gz)
STAGE=""
if [ "$(df --output=avail -B1M "${TMPDIR:-/tmp}" 2>/dev/null | tail -1 | tr -d ' ')" -ge 1024 ] 2>/dev/null; then
    STAGE=$(mktemp -d "${TMPDIR:-/tmp}/metapool-logs.XXXXXX" 2>/dev/null) || STAGE=""
fi
PACK=yes
if [ -z "$STAGE" ]; then
    STAGE="$OUT"
    PACK=no
else
    trap 'rm -rf "$STAGE" "$STAGE.tar.gz"' EXIT
fi
exec 2>>"$STAGE/collect-errors.log"
exec 3>&1  # the screen: collect_logs.ps1 shows these lines as they come, also from inside a pipeline

step() {  # step TEXT: shown, and kept in timings.txt with its time
    echo "$(date +%T) $*" | tee -a "$STAGE/timings.txt" >&3
}

bounded() {  # bounded COMMAND...: at most LIMIT seconds; a cut is noted in timings.txt
    timeout "$LIMIT" "$@"
    local status=$?
    if [ "$status" = 124 ]; then step "  cut after $LIMIT s: $*"; fi
    return "$status"
}

copy_small() {  # copy_small FILE DESTINATION: the whole file under 256 KiB, else its last 64 KiB (.tail)
    local size
    size=$(stat -c %s "$1") || return 0
    mkdir -p "$(dirname "$2")"
    if [ "$size" -lt 262144 ]; then
        cp --preserve=timestamps "$1" "$2"
    else
        tail -c 65536 "$1" > "$2.tail"
    fi
}

copy_tree() {  # copy_tree FROM TO [find tests]: copy_small for each file, in one tar for the small ones
    local from=$1 to=$2 file
    shift 2
    mkdir -p "$to"
    (cd "$from" && find . "$@" -type f -size -262144c -print0 | tar --null --no-recursion -T - -cf -) |
        tar -C "$to" -xf -
    while IFS= read -r -d '' file; do
        mkdir -p "$(dirname "$to/$file")"
        tail -c 65536 "$from/$file" > "$to/$file.tail"
    done < <(cd "$from" && find . "$@" -type f -size +262143c -print0)
}

step "system (12 s)"
{
    echo "collected: $(date -Is)"
    echo "uptime: $(uptime)"
    uname -a
    echo "cpus: $(nproc)"
    grep -m1 "model name" /proc/cpuinfo
    free -g
    df -h / "$HOME"
    for kind in cpu io memory; do
        echo "pressure $kind: $(tr '\n' ' ' < "/proc/pressure/$kind")"
    done
    echo
    echo "== vmstat 2 6 (cs: context switches a second; wa: time waiting for the disk)"
    vmstat 2 6
} > "$STAGE/system.txt"

step "processes (10 s)"
{
    # the names of the programs alone: what others were started with may hold a password
    ps -eo pid,ppid,nlwp,etime,time,pcpu,pmem,rss,stat,comm --sort=-pcpu | head -40
    echo
    echo "== MetaPool's engines and tools: /proc/<pid>/io and status, two samples 10 s apart"
    pids=$(pgrep -u "$(id -u)" -f 'frontier|mpgreedy|mpmem|kaiju' | tr '\n' ' ')
    for round in 1 2; do
        echo "-- sample $round at $(date +%T)"
        for pid in $pids; do
            [ -r "/proc/$pid/io" ] || continue
            echo "$pid $(tr '\0' ' ' < "/proc/$pid/cmdline" | cut -c1-200)"
            echo "    $(grep -E '^(rchar|wchar|read_bytes|write_bytes)' "/proc/$pid/io" | tr '\n' ' ')"
            echo "    $(grep -E '^(State|Threads|VmRSS|VmHWM)' "/proc/$pid/status" | tr -s ' \t' ' ' | tr '\n' ' ')"
        done
        if [ "$round" = 1 ]; then sleep 10; fi
    done
} > "$STAGE/processes.txt"

step "packages and the size of each runtime"
ls -la "$HOME/.local/share/metapool/engines" "$HOME/.local/share/metapool/tools" > "$STAGE/packages.txt"
for runtime in "$HOME"/metapool-wsl-runtime-v*; do
    echo "$runtime $(bounded du -sh "$runtime/runs" "$runtime/work" | awk '{print $1}' | tr '\n' ' ')"
done > "$STAGE/runtimes.txt"

for runtime in "$HOME"/metapool-wsl-runtime-v*; do
    [ -d "$runtime/runs" ] || continue
    for run in "$runtime"/runs/*/; do
        run=${run%/}
        id=$(basename "$run")
        [[ $id =~ ^[0-9]{8}-[0-9]{6}- ]] || continue
        [[ ${id:0:8} < $SINCE ]] && continue
        step "job $(basename "$runtime")/$id"
        dest="$STAGE/$(basename "$runtime")/$id"
        mkdir -p "$dest/run" "$dest/work"
        for name in manifest.json state.json commands.jsonl resources.json; do
            if [ -f "$run/$name" ]; then cp --preserve=timestamps "$run/$name" "$dest/run/"; fi
        done
        if [ -d "$run/logs" ]; then
            bounded find "$run/logs" -type f -printf '%T+ %12s %P\n' | sort -k3 > "$dest/run/logs.txt"
            copy_tree "$run/logs" "$dest/run/logs"
        fi
        work="$runtime/work/$id"
        [ -d "$work" ] || continue
        # the work folder to two levels (each published Greedy chunk is a folder named by its first read),
        # the passes of Greedy by levels whole
        bounded find "$work" -maxdepth 2 -printf '%T+ %14s %y %P\n' | sort -k4 > "$dest/work/files.txt"
        if [ -d "$work/greedy-levels" ]; then
            bounded find "$work/greedy-levels" -printf '%T+ %14s %y %P\n' | sort -k4 > "$dest/work/greedy-levels.txt"
        fi
        bounded du -sh "$work" > "$dest/work/du.txt"
        copy_tree "$work" "$dest/work" -maxdepth 2 -name '*.json'
        if [ -d "$work/greedy-chunks" ]; then
            chunks=$(find "$work/greedy-chunks" -mindepth 1 -maxdepth 1 -type d -name '[0-9]*' ! -name '*.partial' | sort)
            echo "$chunks" | grep -c . > "$dest/work/greedy-chunks-count.txt"
            # the checkpoints of the first 3 and the last 20 published chunks: their times and searches
            for chunk in $( (echo "$chunks" | head -3; echo "$chunks" | tail -20) | sort -u); do
                if [ -f "$chunk/checkpoint.json" ]; then
                    copy_small "$chunk/checkpoint.json" "$dest/work/greedy-chunks/$(basename "$chunk")/checkpoint.json"
                fi
            done
        fi
    done
done

echo "done $(date -Is)" > "$STAGE/collect-done.txt"
if [ "$PACK" = yes ]; then
    step "packing into linux.tar.gz"
    tar -czf "$STAGE.tar.gz" -C "$STAGE" . && cp "$STAGE.tar.gz" "$OUT/linux.tar.gz"
    cp "$STAGE/timings.txt" "$STAGE/collect-errors.log" "$STAGE/collect-done.txt" "$OUT/"
fi
step "done"
if [ "$PACK" = yes ]; then cp "$STAGE/timings.txt" "$OUT/"; fi

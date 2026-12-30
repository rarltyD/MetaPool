"""Does a database hit the Kaiju 1.10.3 last-letter error? (docs/kaiju_last_letter_bug.md)

usage (runtime Python inside the MetaPool Linux system):
  launch-python -B scripts/check_last_letter.py --database <database folder> --out <new folder>
  [--samples 300] [--length 24] [--threads 4] [--seed 1]

In some Kaiju indexes a match that ends with the last letter of the index alphabet
(Y) is not extended: MEM reports length 1 for that end and the read gets a
shorter (sometimes another) match. Whether an index is hit depends only on its
size, so every part of a database can be checked by a control query:

  from each part's own proteins (proteins/: the packed residues of the part),
  `--samples` random pieces of `--length` letters that END with Y, and as many
  that end with A (the control), are searched with plain Kaiju 1.10.3
  (`-a mem -p -X`: SEG off, it is on by default and hides low-complexity pieces) in that part's index. Each piece is in the part, so the
  right answer is its full length.

A part passes when every piece has its full length. Y pieces shorter and A
pieces full is the last-letter error. The part's index is loaded once (its memory:
see the database; one part at a time). Nothing in the database is changed; the
report goes to --out (summary.json, the queries and Kaiju's answers).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import random
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.database.catalog import DatabaseCatalog  # noqa: E402
from metapool.database.format import fmi_header, kaiju_end_of_bwt_error  # noqa: E402
from metapool.engines.kaiju.registry import EngineRegistry  # noqa: E402
from metapool.kaiju_pins import UPSTREAM_BUILD  # noqa: E402
from metapool.results.packed_reference import _Part  # noqa: E402

UPSTREAM = UPSTREAM_BUILD


def pieces(view: _Part, end: bytes, count: int, length: int, rng: random.Random) -> list[bytes]:
    """`count` random pieces of `length` letters of the part's records ending with `end`."""
    found, tries = [], 0
    while len(found) < count and tries < 200 * count:
        tries += 1
        local = rng.randrange(view.records)
        start, stop = view.off[local], view.off[local + 1]
        if stop - start < length:
            continue
        record = bytes(view.seq[start:stop])
        places = [i for i in range(length - 1, len(record)) if record[i:i + 1] == end]
        if places:
            i = rng.choice(places)
            found.append(record[i - length + 1:i + 1])
    return found


def answers(path: Path) -> dict[str, int]:
    """read name -> match length (0: unclassified) of a kaiju -v output."""
    lengths = {}
    for line in path.read_text().splitlines():
        fields = line.split("\t")
        lengths[fields[1]] = int(fields[3]) if fields[0] == "C" else 0
    return lengths


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--database", type=Path, required=True)
    cli.add_argument("--engines", type=Path, default=Path.home() / ".local/share/metapool/engines/kaiju")
    cli.add_argument("--samples", type=int, default=300)
    cli.add_argument("--length", type=int, default=24)
    cli.add_argument("--threads", type=int, default=4)
    cli.add_argument("--seed", type=int, default=1)
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    engine = EngineRegistry(args.engines).pin(UPSTREAM)
    kaiju = engine.executable("kaiju")
    # admission refuses a part in the window; this check is the one that may open such a database
    database = DatabaseCatalog.pin(args.database, engine, contents=False, allow_kaiju_end_of_bwt=True)
    proteins = args.database / "proteins"
    if not proteins.is_dir():
        raise SystemExit("This database has no packed proteins (proteins/); it was built by an early version of MetaPool")
    rng = random.Random(args.seed)
    summary = {"database": str(args.database), "samples": args.samples, "length": args.length,
               "seed": args.seed, "kaiju": UPSTREAM, "parts": []}
    for part in database.parts:
        view = _Part(proteins, part.part_id)
        header = fmi_header(part.index, engine.index_format)
        bwt_length = header["protein_residues"] + header["record_count"]
        entry = {"part": part.part_id, "records": view.records, "letters": view.off[view.records],
                 "index_bytes": Path(part.index).stat().st_size,
                 # the cause is known, so the header alone tells (docs/kaiju_last_letter_bug.md)
                 "bwt_length": bwt_length, "error_by_the_rule": kaiju_end_of_bwt_error(bwt_length)}
        queries = args.out / f"{part.part_id}.queries.faa"
        with queries.open("w", encoding="ascii") as out:
            for letter in ("Y", "A"):
                for number, piece in enumerate(pieces(view, letter.encode(), args.samples, args.length, rng)):
                    out.write(f">{letter}{number}\n{piece.decode('ascii')}\n")
        result = args.out / f"{part.part_id}.kaiju.out"
        started = time.monotonic()
        run = subprocess.run([str(kaiju), "-t", str(database.taxonomy), "-f", str(part.index), "-i", str(queries),
                              "-o", str(result), "-p", "-a", "mem", "-m", "11", "-X", "-z", str(args.threads), "-v"],
                             capture_output=True, text=True)
        entry["seconds"] = round(time.monotonic() - started, 1)
        if run.returncode:
            entry["error"] = run.stderr[-800:]
            summary["parts"].append(entry)
            print(part.part_id, "Kaiju failed:", run.stderr[-300:], flush=True)
            continue
        lengths = answers(result)
        for letter in ("Y", "A"):
            mine = {name: value for name, value in lengths.items() if name.startswith(letter)}
            short = sorted(value for value in mine.values() if value < args.length)
            entry[letter] = {"pieces": len(mine), "full_length": len(mine) - len(short), "shorter": len(short),
                             "shorter_lengths": short[:20]}
        entry["passed"] = entry["Y"]["shorter"] == 0 and entry["A"]["shorter"] == 0 and entry["Y"]["pieces"] > 0
        entry["last_letter_error"] = entry["Y"]["shorter"] > 0 and entry["A"]["shorter"] == 0
        entry["rule_agrees"] = entry["last_letter_error"] == entry["error_by_the_rule"]
        summary["parts"].append(entry)
        print(part.part_id, json.dumps({k: entry[k] for k in ("Y", "A", "passed", "last_letter_error", "bwt_length",
                                                              "error_by_the_rule", "rule_agrees")}), flush=True)
    summary["passed"] = all(entry.get("passed") for entry in summary["parts"])
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print("PASSED: no part hits the last-letter error" if summary["passed"] else
          "NOT PASSED: see summary.json (last_letter_error per part)")
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

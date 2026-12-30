# Contributing

## Reporting a problem

Open an issue and add:

- the version (at the bottom of the menu at the left) and the database;
- what you did, what you expected and what happened, with the message word for word;
- `run_log.txt` from the results folder, when an analysis had started.

Look through the log before you attach it: it names your files and folders. Please do not attach reads you may not share.

**A read that gets another answer than plain Kaiju 1.10.3 on the whole index is the most important report.** Add the read,
the database, both answers and the settings.

## Rules for the code

1. Every read is searched in **all** parts, and the result equals whole-index Kaiju: status, taxon, length or score. MEM
   and Greedy are checked separately.
2. A limit (memory, disk, size) refuses a job. It never drops a read, a match or a candidate.
3. A check that was not run is never called passed. Say what you ran, and what you did not.
4. `vendor/kaiju-1.10.3/` is never edited: its files are pinned by SHA-256 in `source-lock.json`. Changes to Kaiju are
   patches in `patches/kaiju/`.

## Tests

```powershell
$env:PYTHONPATH = "src"; python -B -m unittest discover -s tests/unit
```

They need Windows and Python 3.12 with Tk; GitHub runs them on every push. Keep the repository in a short path: Windows'
limit of 260 characters breaks some of them otherwise.

A change to the search also needs the checks against real Kaiju: a read-by-read comparison on a real database. Those run
on the author's own machines and are not part of this repository — [tests/README.md](tests/README.md) says why, and
[docs/equivalence_report.md](docs/equivalence_report.md) holds their results. Say in the pull request what you ran and
what you could not.

## Translations

The window speaks ten languages. The eight beyond English and Russian were translated by machine and wait for a native
speaker. A language is one file in `src/metapool/gui/locales/`: the English text on the left, the translation on the
right.

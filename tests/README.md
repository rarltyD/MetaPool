# Tests

## `tests/unit` — what anyone can run

```powershell
$env:PYTHONPATH = "src"; python -B -m unittest discover -s tests/unit
```

More than a thousand tests; Windows and Python 3.12 with Tk; a few minutes. GitHub runs them on every push
([unit-tests.yml](../.github/workflows/unit-tests.yml)). They cover the window, the jobs, the merging of answers, the
databases, the installers and the command line. Kaiju and the Linux side are replaced by fakes here, so no database and
no WSL are needed. Keep the repository in a short path: Windows' limit of 260 characters breaks some of them otherwise.

The tests open real windows for a moment. On Windows `python -B tests/out_of_sight.py <command>` runs a command with all its
windows on a desktop of its own, where nobody sees them.

## The checks against real Kaiju

A change to the search is not believed until it has been compared with plain Kaiju 1.10.3 **read by read** — status,
taxon, and length or score — on a real database. Those checks run on the author's own machines: inside the MetaPool
Linux system, against databases of up to hundreds of gigabytes, for hours at a time.

They are not part of this repository. Each one is bound to that hardware — which lettered drive holds the fixtures, the
name of the WSL system, the folder of test reads, where the output of a run goes — so a copy here could not be run and
would publish those paths for nothing.

What they cover, and what they do not prove, is written down:

| | |
|---|---|
| [docs/equivalence_report.md](../docs/equivalence_report.md) | the comparisons with whole-index Kaiju, and the gaps |
| [docs/greedy_runtime_validation.md](../docs/greedy_runtime_validation.md) | Greedy over parts: the matrix of settings |
| [docs/kaiju_and_metapool.md](../docs/kaiju_and_metapool.md) | the two sizes of an index at which a search over the whole of it and one over its parts can differ |

**The rule of the project: a check that was not run is never called passed.** If you change the search and cannot run
these, say so in the pull request.

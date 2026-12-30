"""Which Kaiju MetaPool runs, in one place (docs/kaiju_update.md).

An update of Kaiju edits this module, beside the new vendor folder, patches and builds that the
update guide lists. Code that checks a version, the source commit or the index format, or that
names a Kaiju build, imports these names instead of writing the strings again
(tests/unit/test_kaiju_pins.py keeps it so). Docstrings that describe semantics («as Kaiju 1.10.3
does») stay where they are: they say which code was audited.

This module imports nothing from MetaPool: the window, the Linux worker, the scripts and the
builder archive all import it.
"""

VERSION = "1.10.3"
COMMIT = "a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b"
SOURCE = "vendor/kaiju-" + VERSION  # relative to the MetaPool folder; every file pinned by source-lock.json

# Named after the Kaiju that defined them, not derived from VERSION: a newer Kaiju whose mkbwt/mkfmi
# write the same bytes keeps them, and the databases built so far stay valid (update guide, step 6).
INDEX_FORMAT = "kaiju-native-LP64-le-v1.10.3"
MEM_BUILDER_PROFILE = "kaiju-1.10.3-protein-no-revsort-v1"

# The Linux packages (scripts/build_linux_engines.py, build_linux_helpers.py, build_linux_bundle.py).
# A build ID is never reused for other bytes: a new build gets a new ID.
UPSTREAM_BUILD = "1.10.3-upstream-linux-ubuntu24-v1"  # «Whole index (Kaiju)» and the reference runs
MEM_LENGTHS_BUILD = "1.10.3-mem-lengths-v4-linux-ubuntu24-v3"  # MEM over parts: one pass per part, the index read in place, its last checkpoint
# The same machine code with another record of its build and other comments in its sources; older runtimes pin them.
MEM_LENGTHS_V4_EARLIER_BUILDS = ("1.10.3-mem-lengths-v4-linux-ubuntu24-v2", "1.10.3-mem-lengths-v4-linux-ubuntu24-v1")
MEM_LENGTHS_V3_BUILD = "1.10.3-mem-lengths-v3-linux-ubuntu24-v1"  # the index read in place; older runtimes pin it
MEM_LENGTHS_V2_BUILD = "1.10.3-mem-lengths-v2-linux-ubuntu24-v1"  # one pass per part, the index copied; older runtimes pin it
MEM_LENGTHS_V1_BUILD = "1.10.3-mem-lengths-v1-linux-ubuntu24-v1"  # its two passes; older runtimes pin it
# The patchsets of these builds (patches/kaiju/); the window and the worker tell the builds apart by them.
MEM_LENGTHS_PATCHSET = "global-search-mem-lengths-v4"
MEM_LENGTHS_V3_PATCHSET = "global-search-mem-lengths-v3"
MEM_LENGTHS_V2_PATCHSET = "global-search-mem-lengths-v2"
MEM_LENGTHS_V1_PATCHSET = "global-search-mem-lengths-v1"
GREEDY_FRONTIER_BUILD = "1.10.3-greedy-frontier-v7-linux-ubuntu24-v3"  # Greedy over parts: the index read in place, its last checkpoint
GREEDY_FRONTIER_V7_EARLIER_BUILDS = ("1.10.3-greedy-frontier-v7-linux-ubuntu24-v2",
                                     "1.10.3-greedy-frontier-v7-linux-ubuntu24-v1")  # as MEM_LENGTHS_V4_EARLIER_BUILDS
GREEDY_FRONTIER_V6_BUILD = "1.10.3-greedy-frontier-v6-linux-ubuntu24-v1"  # the index read in place; older runtimes pin it
GREEDY_FRONTIER_V5_BUILD = "1.10.3-greedy-frontier-v5-linux-ubuntu24-v1"  # B suffixes once, prefetch; older runtimes pin it
GREEDY_FRONTIER_V4_BUILD = "1.10.3-greedy-frontier-v4-linux-ubuntu24-v1"  # threads per part; older runtimes pin it
GREEDY_FRONTIER_V3_BUILD = "1.10.3-greedy-frontier-v3-linux-ubuntu24-v1"  # its one-thread worker; older runtimes pin it
# No longer used; old jobs still name them.
REMOVED_GREEDY_BUILDS = ("1.10.3-greedy-frontier-v1-linux-ubuntu24-v1",
                         "1.10.3-greedy-frontier-v2-linux-ubuntu24-v1")
HELPERS_TOOLS = "1.10.3-helpers-linux-ubuntu24-v1"  # kaiju2table, kaiju-addTaxonNames, kaiju2krona
DBTOOLS_TOOLS = "1.10.3-dbtools-linux-ubuntu24-v1"  # kaiju-convertNR and the other database tools

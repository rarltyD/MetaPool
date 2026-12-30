# A minimal protocol that keeps stock Kaiju: the design

Upstream base: `a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b`, Kaiju 1.10.3. **This was the
design of the next experiment at the time, not an implemented patchset and not a proof of equivalence.** The
reasons from the sources are listed in `kaiju_source_audit.md`; the results of the runs — in
`equivalence_report.md`. What came of it: MEM v2 ([mem_v2_design.md](mem_v2_design.md)) and Greedy frontier v3
([greedy_frontier_v3.md](greedy_frontier_v3.md)).

## Why not fix the reference classifier

Removing `i<=1`, raising the limit of 20 SI / 21 taxids or extending the seeds could make the search more
complete, but it would change the answer of the vanilla monolith. The reference must stay unchanged. What is
needed are extra observations **from each part** and one global selection process that replays the existing
steps. Running independent full classifications does not give enough information for a universal final
reducer.

## A narrow E-value repair without a patch

If a difference comes only from the database size, after every part is searched the original E threshold can be
applied again to the accepted local score, with the global sum of the prepared protein lengths and the original
`query_len`. A small part is no stricter than the global database for this filter: a larger E cannot become
smaller as the database length grows. E need not be switched off and `-E` need not change in the control run.

For this MetaPool keeps the global database length, each read's/pair's `query_len` and the locally accepted score.
Following `Config.cpp:20`, `ConsumerThread.cpp:503–507`, the formula with `pow(2, ...)` and the `>` comparison is
repeated, not an approximate raw-score bound. A Python/C++ check at the exact boundaries is mandatory; results with
a C/U status do not give a score rejected by the filter, and a missing score must stay missing.

A `--global-db-length` flag in a separate patched build would be a small change of where E-value is computed, but
an external refilter does not need it. It **does not fix** seed search, early stops and taxid limits; it should
not be presented as a solution of the whole contract or added without its own check. (An experimental build
with it was tried; it is not used.)

## The first protocol: MEM endpoint observations

The narrowest checkable next modification is an extra mode that exports MEM observations. Plain `kaiju` and its
monolithic path stay unchanged. The export gives no biological classification: it reports facts about the index,
after which **stock** result selection is replayed.

1. Reuse the original translation, split, SEG and the queue order of
   `ConsumerThread::getAllFragmentsBits/getNextFragment`. Export the input object's identifier, the fragment's
   order/bounds and query_len. A MEM queue with a lower bound of 0 gives the fragments the classifier would never
   reach too; the global replay later stops on the original length condition. The stability of the order with
   equal keys and when re-queueing after SEG must be checked.
2. For each fragment and each query endpoint, export the longest backward exact match **in the current part** and
   its local SI. Do not apply stock `i<=1` here and do not drop shorter endpoints: this is collecting
   observations, not a corrected classification.
3. After reading every part, take the maximum local length for an endpoint. In the union of records an exact
   match of a given query suffix exists if and only if it exists in at least one part. So the maximum at **one
   fixed endpoint** is compositional; the final answer of a whole `greedyExact` without these observations is not.
4. Replay `bwt.c:355–376` right to left with the original dynamic L, dropping shorter results, the `samelen`
   order and `i<=1`. Join only the SIs of the parts that reached the chosen global endpoint length.
5. Replay the fragment processing, the global length comparison and the stop of
   `classify_length/getNextFragment`, then extract taxids in the **monolithic suffix order** and apply the
   original cap before the LCA.

This mode needs a separate experimental executable/protocol with its own version and capability. Comparing all
endpoints gives no permission to change the final stock algorithm.

## The global suffix order — a mandatory block

For the taxid cap the LCA of local LCAs is not enough. `ids_from_SI` (`ConsumerThread.cpp:802–833`) walks the
suffixes by increasing rank and stops after collecting 21 different taxids. The global stream of records within
each chosen SI has to be replayed; exporting only the first 20 accessions is not a substitute.

A reasonable initial supported build profile is the stock `mkbwt` **without `-s/revsort`**, with the other
settings the same and every record kept. Following `mkbwt.c:1021–1024`, `readOrder:820–826`, the terminator rank is
then given by the order of the original records. Each part keeps a mapping of its record numbers to global
ordinals, and the prepared source stays unchanged with an index of access to its records.
`suffixArray::seqTermOrder`, stored in the `.fmi`, links a local sorted sequence number to the original order
(`mkbwt.c:716–724`, `suffixArray.c:274`).

The bounded-memory variant studied is merging local suffix iterators by suffix content and global terminator
rank, reading the prepared source on the disk. The comparator itself has to be checked on identical suffixes,
duplicates and different protein remainders, and the cost of SSD access measured. With `-s` the terminator order
is given by a separate reverse sort (`mkbwt.c:803–815`); the ordinal rule cannot be carried over there
automatically. Such a profile is refused until its ranks are implemented and checked separately.

## Then Greedy: a global state, sequential rounds

The MEM protocol does not confirm Greedy. For Greedy one endpoint pass is not enough: the next substitution
depends on the chosen **global** seed and best score. A bounded frontier protocol — active search states —
between the coordinator and the external engine is needed:

```text
request: object ordinal, candidate id, fragment text/bounds, operation,
         query position, mismatch count, score correction,
         per-shard interval handles, immutable database/build ids
reply:   shard id, candidate id, exact extension observation,
         interval/count/provenance, explicit empty/failure state
```

The global coordinator owns one queue of fragments and the best score, and the parts answer index queries. Before
a decision «continue the exact extension», «keep the seed», «create a variant» or «empty SI», answers from **every
part** are needed. An empty interval also needs an explicit answer; a missing part or a failure never means empty.
The request queue over many reads can be batched; a part loads once per round, then unloads.

Reuse and check the behaviour of `maxMatches` (`bwt.c:267–292`), `maxMatches_withStart` (`298–335`), the
`samelen/next` insertion (`224–251`), the original walk of variant-generating branches
(`ConsumerThread.cpp:465–478`), the order of substitutions and the score checks (`346–395`), `eval_match_scores`
with cap20 (`751–797`). Every existing stop is kept, including the debatable ones. After the global search
E-value is computed with the global database length, and IDs are taken with the original cap21.

This is not a minimal replacement of one `if`: a scalar SI becomes a checkable state with local intervals, while
the selection stays global. The next tiny pass can be implemented as an external patched Kaiju worker, keeping the
GUI/MetaPool adapter independent of the search protocol. Ordinary verbose output cannot be promised to be enough,
nor dozens of reloads of large indexes per read to be efficient; a prototype and measurements are needed.

A particular technical boundary: `compactfmi.c:68–89,165–169` keeps an index-specific decoder in shared static
arrays. Without changing that state, holding several FMIs in one process is dangerous. Separate sequential
processes in the first prototype avoid mutual overwriting.

## A memory alternative and the acceptance criterion

A separate research path is disk-backed loading of **one logical monolithic** FMI instead of `malloc/fread` of the
whole array. It might keep the search path with a smaller change to the core, but it changes how the database is
organised and needs a special RAM/SSD check; it is not an implemented search over independent protein indexes and
must not be presented as meeting the agreement about parts.

Accepting a future patchset: one pinned commit, clean upstream and a separate patched build, checksums and a
capability protocol in `engine.json`, an explicit ban on substituting an ordinary build, rollback, and a
differential matrix against the **vanilla** monolith. MEM and Greedy are admitted separately, only after the checks
have run, including the adversarial cases found, default SEG/E, pairs and repeated names.

# MetaCleaner: cleaning one sample with another's reads (fish and water) — choosing a method

The question (22.11.2026): two metagenomic samples, water and a fish that lived in that water — should the fish
reads be cleaned of the water reads? This document compares the methods before any code.

**Chosen: D**, comparing the profiles. It is «Compare samples…» on the Results tab (`results/compare.py`,
`results/compare_report.py`), with the control optional and a comparative Krona. B is not being built.

## 1. What we actually want to remove

There are two different goals here, and they need different methods:

| Goal | What it means | Correct tool |
|---|---|---|
| **G1. Remove water carry-over** | Fish skin and gills always pick up water microbes; we want what *lives on the fish* rather than what was simply in the water | comparing profiles (taxa) of fish and water, ideally with several samples of each |
| **G2. Remove fish DNA** | Fish DNA makes up most of the reads (up to 99% for skin swabs) | the current MetaCleaner «from a genome» mode with the fish genome — this already works |

Fish and water **share** microbes: many skin and gill taxa also occur in water. A taxon found in
water does not mean it got onto the fish by chance. So «remove everything that was in the water»
also removes part of the fish's real microbiome. That is the main risk of read-level subtraction.

## 2. Options

### A. Bowtie2 against the water reads (the same Bowtie2, the reads as a «genome»)
- How: the water reads become the index; a fish read that aligns is removed.
- Pros: no new tool; the same Bowtie2 and the same `cleaning.json`.
- Cons:
  - an index over millions of short, repeating reads is huge. A water sample of 20 M pairs is
    ~6 G letters: ~24 GB of memory to build (our estimate of 4 bytes per letter) and hours of time.
    That is only feasible on a PC with much memory.
  - Conserved regions (rRNA, conserved genes) align across species, so reads of *other* organisms
    get removed too.
  - The result depends on the depth of the water sample: deeper water means more removed.

### B. k-mer subtraction (in the style of BBDuk / aKmerBroom)
- How: build the set of 31-letter words (k-mers) from the water reads, dropping k-mers seen only
  once (sequencing errors). Remove a fish read if ≥ X% of its k-mers are in that set.
- Pros: faster than A; the parameters (k, minimum count, X%) are explicit and go into `cleaning.json`.
- Cons:
  - the same biological problem as A (shared organisms are removed);
  - it needs a **new tool**: either a C++ program of ours (like `mpmem`/`mpgreedy`), or BBTools
    (Java), which would have to be pinned like Bowtie2;
  - memory: a complex water metagenome has 10⁹–4·10⁹ distinct k-mers, i.e. 16–64 GB.

### C. Assemble the water into contigs, then Bowtie2 against the contigs
- Less redundancy than A, but a new assembler (MEGAHIT) and a long run. The same biological problem.

### D. Compare fish and water profiles in MetaPool (decontam style)
- How: both samples go through MetaPool as usual (the reads are untouched). Then the window
  compares the two profiles:
  - taxa that are **enriched in the fish** compared with water;
  - taxa that are about the same (possibly from water);
  - taxa that occur only in water.
- Krona and the tables get a «fish vs water» view.
- With several fish and water samples, a significance test with multiple-testing correction is
  used (as in fish-skin studies: keep the taxa significantly enriched in swabs compared with
  water). With a single pair, only the abundance ratio, honestly labelled as such.
- Pros:
  - the reads and the analysis stay unchanged (our contract: results equal Kaiju, and data is
    never dropped);
  - this is the accepted practice in the literature;
  - no new tools or memory;
  - it uses the results MetaPool already produces.
- Cons: it is not «cleaned reads» but a comparison of results. The reads themselves stay complete.

## 3. Recommendation

1. **D — first and as the main approach.** It answers the real question (G1) correctly and
   breaks nothing. Place: MetaPool, the Results tab, «Compare with a control sample (water)».
2. **B — only if reads truly have to be removed** (for example, to assemble the fish sample
   without water). It goes in MetaCleaner as «from reads», with a visible warning that shared
   microbes are removed too, and with the parameters in `cleaning.json`. It is a separate
   C++ tool, built and pinned like the others, and needs a PC with much memory.
3. **A and C — no:** too much memory and time for the same biological risk.
4. **Fish DNA (G2)** is already handled by the «from a genome» mode: you need the genome of the
   fish species (NCBI, as with the bee).

## 4. Sources

- Davis et al., 2018, *Microbiome* — decontam (prevalence/frequency of taxa against controls):
  https://link.springer.com/article/10.1186/s40168-018-0605-2,
  vignette: https://bioconductor.org/packages/release/bioc/vignettes/decontam/inst/doc/decontam_intro.html
- Fish skin: removing water carry-over by significant enrichment in swabs compared with water
  (16S, 2020): https://www.ncbi.nlm.nih.gov/pmc/articles/PMC6995075/
- Fish and water share a large share of skin and gill ASVs: https://pmc.ncbi.nlm.nih.gov/articles/PMC7358552
- Host DNA up to 99% in fish skin swabs, depletion methods: https://orca.cardiff.ac.uk/id/eprint/183655/1/bell-et-al-2025-assessment-of-the-effectiveness-of-host-depletion-techniques-for-profiling-fish-skin-microbiomes-and.pdf
- Subtractive assembly of differential reads between two groups of metagenomes:
  https://link.springer.com/article/10.1186/s13059-015-0804-0
- aKmerBroom (Bloom filter of k-mers from controls, reference-free): https://www.biorxiv.org/content/10.1101/831941v1.full.pdf

# Amplicon (metabarcoding) analysis — what the field does today

A literature and practice review written before any code, for a third program beside MetaPool and
MetaCleaner. MetaPool classifies **shotgun** reads against protein databases; amplicon data are a
different kind of experiment and need a different route end to end. Nothing here is a MetaPool
measurement: every number below comes from the sources, and the design document
([amplicon_design.md](amplicon_design.md)) says which of them this project must still measure itself.

Read dates: searched 23.12.2026. The same day the papers were looked up again in Europe PMC and Crossref,
and read in full where the text is open: authors, journal, and the statement taken from each. The letters of the ITS and
18S primers, UNITE's licence and two papers on the ITS (§3) were read on 30.12.2026. §9 lists what was not looked up.

Where sources disagree, both are given and the disagreement is marked **[disputed]**. Where a statement is an
inference of mine and not in a source, it is marked **[inference]**.

---

## 1 · What the three markers are

Amplicon sequencing (metabarcoding) amplifies **one short, chosen stretch of one gene** from every
organism in a sample with one pair of primers, then sequences only that stretch. The result is not
"what genes are there" but "which variants of this one marker are there, and in what proportion".
Everything downstream — the resolution, the biases, which organisms are even visible — follows from
the marker and the primer pair.

| Marker | Organisms | What it is |
|---|---|---|
| **16S rRNA** | Bacteria and archaea | The small-subunit ribosomal RNA gene, ~1,540 bp, with nine variable regions (V1–V9) separated by conserved stretches. Primers sit in the conserved stretches and amplify one or two variable regions. |
| **ITS1 / ITS2** | Fungi | Not a gene: the two *internal transcribed spacers* of the ribosomal operon, flanking the conserved 5.8S gene (SSU — ITS1 — 5.8S — ITS2 — LSU). Because they are spacers they evolve fast, and their **length varies** between species. |
| **18S rRNA** | Eukaryotes in general | The eukaryotic counterpart of 16S. One primer pair catches protists, fungi, animals and plants together — including the host of the sample. |

The ITS region is the formal barcode for fungi, and ITSx's authors describe why the spacers and not
the flanks carry the signal: "ITS1 and ITS2 are usually species specific, whereas the intercalary
5.8S gene is highly conserved"
([Bengtsson-Palme et al. 2013](https://besjournals.onlinelibrary.wiley.com/doi/10.1111/2041-210X.12073)).

### 1.1 · 16S: which region, which primers

The **V4 region with 515F/806R** is the de facto standard, because the Earth Microbiome Project
standardised on it. The current EMP pair is not the 2011 one: degeneracy was added to both primers to
remove known blind spots — the forward primer against Thaumarchaeota/Crenarchaeota, the reverse
against the SAR11 clade. The current sequences are 515F (Parada) `GTGYCAGCMGCCGCGGTAA` and 806R
(Apprill) `GGACTACNVGGGTWTCTAAT`, with an expected product of ~300–350 bp
([EMP 16S protocol](https://earthmicrobiome.ucsd.edu/protocols-and-standards/16s/);
[Shaffer et al. 2022, Nat Microbiol](https://www.nature.com/articles/s41564-022-01266-x)).
Qiita labels the two versions `515f/806rbc` (original) and `515fbc/806r` (current) — **if your
samples were prepared from an older kit, the primers in your protocol may be the 2011 pair**, and
they differ by one degenerate position each.

Other pairs in common use:

| Pair | Region | Product | Note |
|---|---|---|---|
| 515F/806R | V4 | ~300–350 bp on the gel, ~253 between the primers | EMP standard; merges easily on 2×250; on 2×300 each read runs into the other primer, which must be cut off (§3) |
| 341F/805R (also written 341F/785R) | V3–V4 | ~460 bp | The most common European/commercial choice. By arithmetic the two reads overlap by ~140 letters on 2×300 and by only ~40 on 2×250, at the worst ends of both — on 2×250 there is next to nothing to trim |
| 27F/338R | V1–V2 | ~310 bp | A modified pair agreed with qPCR better than V3–V4 did on *Akkermansia* in human stool ([Kameoka et al. 2021, BMC Genomics](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC8272389/)) |

The letters of the pairs that MetaGenus offers, 5′ to 3′ (`src/metapool/genus/primers.py`; the sources were looked up on 24.12.2026):

| Pair | Forward | Reverse | Where the letters are printed |
|---|---|---|---|
| 341F/805R | `CCTACGGGNGGCWGCAG` | `GACTACHVGGGTATCTAATCC` | [Illumina's 16S library protocol](https://genome.med.harvard.edu/documents/libraryPrep/16SMetagenomicsLibraryPrepProtocol.pdf), chosen from Klindworth et al. 2013, Nucleic Acids Res 41:e1; also in [this paper](https://pmc.ncbi.nlm.nih.gov/articles/PMC4593206) |
| 515F/806R, today's | `GTGYCAGCMGCCGCGGTAA` | `GGACTACNVGGGTWTCTAAT` | [Walters et al. 2016, table 1](https://pmc.ncbi.nlm.nih.gov/articles/PMC5069754/table/tab1); [EMP protocol](https://earthmicrobiome.ucsd.edu/?p=891) |
| 515F/806R, of 2011 | `GTGCCAGCMGCCGCGGTAA` | `GGACTACHVGGGTWTCTAAT` | the same table |
| 515F/926R | `GTGYCAGCMGCCGCGGTAA` | `CCGYCAATTYMTTTRAGTTT` | the same table |
| 27F/338R | `AGAGTTTGATCMTGGCTCAG` | `TGCTGCCTCCCGTAGGAGT` | [UT Austin's sequencing centre](https://wikis.utexas.edu/display/GSAF/rRNA+bacterial+gene+and+fungal+ITS+metagenomics+samples), [Kansas University Medical Center](https://rachelgriffard.github.io/kumc-microbiome-symposium/16s-overview.html) |
| 799F/1193R | `AACMGGATTAGATACCCKG` | `ACGTCATCCCCACCTTCC` | [a paper on plant bacteria](https://hal.sorbonne-universite.fr/hal-02404303/document), [Western Sydney's sequencing centre](https://www.westernsydney.edu.au/centralised-research-facilities/next-generation-genome-sequencing-facility/.miseq-sample-submission-form/ngs-facility-metagenomic-primer-sets-2025-v2.pdf) |

Laboratories print the same names over slightly different letters: a protocol is to be compared with this table letter by letter, and
primers that differ are typed in as the user's own.

What the choice costs: no single region resolves everything, and the region changes which taxa are
over- and under-counted. In stool of 192 Japanese volunteers V3–V4 showed much more *Akkermansia* than
qPCR found, while V1–V2 agreed with it
([Kameoka et al. 2021](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC8272389/)). In human biopsies, where
bacteria are few, on average 70 % of the ASVs of the V4 primers were human DNA, and none with a modified
V1–V2 pair; the same authors say, citing earlier work, that V4 assesses the taxa of the human body least
accurately ([Deissová et al. 2023, Sci Rep](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC10400661/)). Both
are about humans, not bees.

The practical rule in the field is that **profiles from different regions are not comparable**, so a study
fixes one pair and reports it. **[disputed]** which region is "best" — the answer depends on the community
studied, and there is no consensus beyond "V4 is the most widely comparable".

### 1.2 · ITS: which spacer, which primers

Both spacers are used; **ITS2 is the more common default** in fungal ecology, partly because ITS1 is
more variable in length and because ITS2 primers are described as more general and less prone to
taxonomic bias
([Tedersoo et al. 2015, MycoKeys](https://mycokeys.pensoft.net/article_preview.php?id=4852&skip_redirect=1)).

Common pairs: **ITS1F/ITS2** (ITS1 region), **ITS3/ITS4** and **gITS7/ITS4** (ITS2 region),
**ITS1F/ITS4** (the whole ITS, too long for 2×300 merging).

The letters of the primers that MetaGenus offers, 5′ to 3′ (forward: ITS1F, ITS5, ITS1 and BITS for ITS1, ITS3, gITS7, fITS7, ITS86F, 5.8S-Fun and ITS3-KYO2 for ITS2):

| Primer | Letters | It stands in | Where the letters are printed |
|---|---|---|---|
| ITS1F | `CTTGGTCATTTAGAGGAAGTAA` | the 18S gene | [UNITE's list of primers](https://unite.ut.ee/primers.php), [R. Vilgalys's](https://sites.duke.edu/vilgalyslab/rdna_primers_for_fungi/) |
| ITS5 | `GGAAGTAAAAGTCGTAACAAGG` | the 18S gene | both lists |
| ITS1 | `TCCGTAGGTGAACCTGCGG` | the end of the 18S gene | both lists |
| BITS | `ACCTGCGGARGGATC` | the last letters of the 18S gene | Bakker 2018, by [an analysis of its reads](https://thapbi-pict.readthedocs.io/en/stable/examples/fungal_mock/sample_data.html) |
| ITS2 (reverse) | `GCTGCGTTCTTCATCGATGC` | the 5.8S gene | both lists |
| B58S3 (reverse) | `GAGATCCRTTGYTRAAAGTT` | the first letters of the 5.8S gene | as BITS |
| ITS3 | `GCATCGATGAAGAACGCAGC` | the 5.8S gene | both lists |
| gITS7 | `GTGARTCATCGARTCTTTG` | the 5.8S gene | UNITE's list |
| fITS7 | `GTGARTCATCGAATCTTTG` | the 5.8S gene | UNITE's list |
| ITS86F | `GTGAATCATCGAATCTTTGAA` | the 5.8S gene | UNITE's list, [a comparison of ITS primers](https://pmc.ncbi.nlm.nih.gov/articles/PMC4059633/) |
| ITS4 (reverse) | `TCCTCCGCTTATTGATATGC` | the 28S gene | both lists |
| 5.8S-Fun | `AACTTTYRRCAAYGGATCWCT` | the 5.8S gene | [Taylor et al. 2016, Appl Environ Microbiol](https://pmc.ncbi.nlm.nih.gov/articles/PMC5118932), whose first reads begin with ITS4-Fun |
| ITS4-Fun (reverse) | `AGCCTCCGCTTATTGATATGCTTAART` | the 28S gene | the same paper |
| ITS3-KYO2 | `GATGAAGAACGYAGYRAA` | the 5.8S gene | as BITS |
| ITS4-KYO3 (reverse) | `CTBTTVCCKCTTCACTCG` | the 28S gene | as BITS |

The name ITS1 is that of a region and of a primer; so is ITS2, and the primer ITS2 ends the region ITS1.

**A long region costs a fungus its reads.** Between ITS1F and ITS2 baker's yeast (NRRL Y-12632) has 438 letters, between ITS3 and ITS4 379; half of the fungi of UNITE have fewer than 240 and 335. *Saccharomyces cerevisiae* and *Candida glabrata* lose
reads by the longer copy, by the quality of the reads, which falls faster there, and by a letter of ITS1F that does not fit them
([Rolling et al. 2022, JCI Insight](https://pmc.ncbi.nlm.nih.gov/articles/PMC8765055/)). Reads whose mates do not meet are thrown away by most programs; FROGS joins such pairs with a hundred N between the two
and says that these sequences are of lower quality ([Bernard et al. 2021, Brief Bioinform](https://academic.oup.com/bib/article/22/6/bbab318/6354026)). What that gave here is in the design, §3.5.

The bias runs in both directions and is well documented. An in-silico study against UNITE found two groups
of fungi: Saccharomycetes, Mucorales, Trichocomaceae and two more, of which ITS2 primers amplified over 90 % and
ITS1 primers 43–70 %; and Pucciniomycetes, *Ophiocordyceps*, Archaeorhizomycetes, Mycenaceae and
**Microsporidia**, of which ITS1 primers amplified over 90 % and ITS2 primers 20–59 %
([Mbareche et al. 2021, J Fungi](https://doi.org/10.3390/jof7020099)). A shotgun-metagenome comparison
recommended ITS2 or the whole ITS, and found ITS2 pairs produced significantly more OTUs than ITS1
pairs ([Tedersoo et al. 2015](https://mycokeys.pensoft.net/article_preview.php?id=4852&skip_redirect=1)).
A 2026 potato study got by far the most fungal reads from leaves with ITS1, but a strongly skewed community;
ITS2 gave few fungal reads there and a more even one, and plant reads dominated with every marker
([Turco et al. 2026, Plant-Environment Interactions](https://onlinelibrary.wiley.com/doi/full/10.1002/pei3.70168)).
For plants ITS2 is not bias-free either: both pairs tested on mock communities underrepresented graminoids,
ITS-S2F/ITS4 the most ([Sadyrova et al. 2025, Ecol Evol](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC12414724/)).

**[disputed]** ITS1 vs ITS2. ITS2 is the safer default for breadth and length; ITS1 is argued to give
better species-level discrimination where it amplifies. Neither side is settled, and the honest
reading is that **the primer pair is a study parameter to report, not a solved choice**.

### 1.3 · 18S: which region

Two regions dominate, and they are very different in length:

- **V4**, usually `TAReuk454FWD1` + `TAReukREV3`, product ~417 bp
  ([pr2-primers wiki](https://github.com/pr2database/pr2-primers/wiki/18S-rRNA-primer-sets), after
  Stoeck et al. 2010). Longer, better resolution, harder to merge.
- **V9**, `1391F` + `EukBr`, fragment ~128 bp
  ([MBO WP2 tables](https://github.com/MadsRJ/MBO_WP2_Tables/)). Short enough that a single read
  covers it; coarse resolution. **[disputed]** the attribution of this pair — sources credit it to
  both Amaral-Zettler et al. 2010 and Stoeck et al. 2010.

- **V8–V9**, `V8f` + `1510r`, ~330 letters between them: in mixtures of 12 algae truer to what was put in than the V4, which was
  underrepresented 1.6-fold on average and missed the haptophytes, for the reverse primer does not fit their last letter
  ([Bradley et al. 2016](https://pmc.ncbi.nlm.nih.gov/articles/PMC5038042/)).

The letters of the pairs, 5′ to 3′:

| Pair | Forward | Reverse | Where the letters are printed |
|---|---|---|---|
| TAReuk454FWD1/TAReukREV3 | `CCAGCASCYGCGGTAATTCC` | `ACTTTCGTTCTTGATYRA` | [Bradley et al. 2016, table 1](https://pmc.ncbi.nlm.nih.gov/articles/PMC5038042/) |
| 1391F/EukBr | `GTACACACCGCCCGTC` | `TGATCCTTCTGCAGGTTCACCTAC` | [EMP 18S protocol](https://earthmicrobiome.ucsd.edu/?p=863), which says that the forward one is universal, and that bacteria and archaea can be copied too |
| 1389F/1510R | `TTGTACACACCGCCC` | `CCTTCYGCAGGTTCACCTAC` | [VAMPS's list of primers](https://vamps2.mbl.edu/resources/primers), [a paper that used them](https://pmc.ncbi.nlm.nih.gov/articles/PMC4068655); from Amaral-Zettler et al. 2009 |
| V8f/1510r | `ATAACAGGTCTGTGATGCCCT` | `CCTTCYGCAGGTTCACCTAC` | Bradley et al. 2016, table 1 |
| 528F/706R | `GCGGTAATTCCAGCTCCAA` | `AATCCRAGAATTTCACCTCT` | [a paper of 2025 that used them](https://www.frontiersin.org/journals/ecology-and-evolution/articles/10.3389/fevo.2025.1670481/full), after Cheung et al. 2010 |

The two reverse primers of the V4 that go by nearly one name, TAReukREV3 and the shorter V4r (`ACTTTCGTTCTTGAT`), stand at the same place.

The PR2 project maintains a curated primer database for exactly this question
([Vaulot et al. 2022, Mol Ecol Resour](https://doi.org/10.1111/1755-0998.13465);
[pdf](https://daniel-vaulot.fr/files/papers/Vaulot_2021_PR2_primers_main.pdf)); the paper reports 285
primers and 83 unique pairs, while the earlier preprint reports different counts, so the figure
depends on version.

The practical cost of 18S is that **the host is a eukaryote too**: in a gut or tissue sample the host
18S can dominate the library unless it is blocked or filtered afterwards.

---

## 2 · The current standard route

Across QIIME 2's own documentation, DADA2's tutorials and the community pipeline nf-core/ampliseq,
the route is the same six steps. nf-core/ampliseq is the clearest single statement of current
practice, because it is a versioned, community-reviewed pipeline rather than one lab's habit: it runs
**FastQC → Cutadapt primer trimming → DADA2 ASV inference → (optional VSEARCH post-clustering) →
taxonomy → QIIME 2 for downstream analysis**
([nf-core/ampliseq docs](https://nf-co.re/ampliseq/dev/docs/usage)).

| # | Step | Tool in practice | Why |
|---|---|---|---|
| 1 | **Remove the primers** | cutadapt | The primer is synthetic DNA, not the organism's. Leaving it in creates false variants and biases taxonomy. It must come off **before** denoising. |
| 2 | **Quality truncation / filtering** | DADA2 `filterAndTrim`, or `vsearch --fastq_filter` | Illumina quality falls at the 3′ end; denoisers assume the error model fits. Expected-error filtering (maxEE) is the standard criterion. |
| 3 | **Denoise into ASVs** | DADA2, Deblur, or UNOISE3 | Separates real biological sequences from sequencing error, down to one nucleotide. |
| 4 | **Merge the pairs** | DADA2 `mergePairs`, `vsearch --fastq_mergepairs` | Recovers the full amplicon. Order differs by tool: DADA2 denoises then merges; VSEARCH merges then denoises. |
| 5 | **Remove chimeras** | DADA2 `removeBimeraDenovo`, `vsearch --uchime3_denovo` | PCR joins two templates into a hybrid; these are common and look like novel taxa. |
| 6 | **Assign taxonomy** | naive Bayes, SINTAX, IDTAXA, VSEARCH consensus | Turns sequences into names. See §4. |

Cutadapt's defaults as ampliseq uses them: minimum overlap `-O 3`, maximum error rate `-e 0.1`. DADA2
filtering defaults there: `maxEE 2`, `truncQ 2`
([ampliseq parameters](https://nf-co.re/ampliseq/dev/parameters/)). Note that as of ampliseq 2.0.0
**ASV generation moved out of QIIME 2 into DADA2 in R**, and QIIME 2 is used only for the downstream
tables, taxonomy and plots — a useful signal about what the field actually relies on for denoising.

### 2.1 · Why ASVs largely won

The old route clustered reads into **OTUs** at 97 % identity. The new route calls **ASVs** (amplicon
sequence variants): exact sequences, resolved to a single nucleotide. ASVs have largely replaced the
97 % threshold for most current applications
([Technology Networks 2024 review](https://www.technologynetworks.com/genomics/articles/16s-rrna-sequencing-principles-design-and-limitations-416582)).
The arguments:

- **Resolution.** Denoising distinguishes sequences differing by as little as one nucleotide; 97 %
  clustering absorbs genuine single-nucleotide differences between related species along with the
  noise it was meant to remove.
- **The threshold was never principled.** 97 % is "a rather arbitrary and unstable default choice"
  ([Fasolo et al. 2024, PLOS ONE](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0309065)).
- **Comparability across studies.** OTUs are clustered de novo per dataset, so OTU #42 in one paper is
  not OTU #42 in another. Two studies sharing an identical ASV share an identical biological
  sequence — the units are reusable, and a new study can be compared against an old one without
  re-running both.

The last point is what lets **sequencing runs of different years be merged into one table**.

**[disputed]**, and worth stating honestly:

- OTU-vs-ASV is not a free choice. One study found the choice "has stronger effects on diversity
  measures than rarefaction and OTU identity threshold"
  ([Chiarello et al. 2022](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC8870492/)), and a 2024 paper
  found measurable effects on alpha, beta and gamma diversity
  ([Fasolo et al. 2024, PLOS ONE](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0309065)).
- Denoisers differ. In one mock-community comparison, USEARCH's UNOISE3 and QIIME 2's Deblur were the only
  pipelines with perfect specificity (no spurious ASVs at all), while DADA2 had the best sensitivity but
  produced some spurious ASVs
  ([Prodan et al. 2020, PLOS ONE](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0227434)).
  VSEARCH's own implementation of UNOISE3 was not among the pipelines compared.
- The conclusions often do not change. An independent CRC-cohort evaluation found DADA2, Deblur and
  de novo OTU clustering "display similar power levels in taxa assignment and can produce similar
  conclusions"
  ([Liu et al. 2023, Front Microbiol](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC10408458/)).
- ASVs break some classic statistics. Chao1 and ACE **must not** be used with ASV data
  ([Deng et al. 2024](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC11208923/)) — the estimators assume
  singletons are real rarity, and denoising removes singletons by construction.
- Many groups still cluster ASVs at 97 % afterwards, purely for comparability with older datasets.

**Practical conclusion:** ASVs by default; keep the option to cluster them at 97 % afterwards; never
report Chao1/ACE on ASVs.

---

## 3 · What is different for ITS

ITS cannot be run through the 16S recipe. Three differences, all consequences of §1:

1. **No fixed truncation.** The official DADA2 ITS tutorial does not trim reads to a set length,
   because ITS length varies from roughly 200 to 600 bp and a hard cut would discard real variants
   ([DADA2 ITS workflow](https://benjjneb.github.io/dada2/ITS_workflow.html)). Quality filtering is
   done by expected error with a **minimum-length floor** instead (RAPID, for example, uses 50 bp
   ([Kapoor et al. 2026, Bioinformatics](https://academic.oup.com/bioinformatics/article/42/9/btag688/8800066))).
   Running a 16S-style `truncLen` on ITS silently deletes the short and the long fungi.
2. **Read-through, in both directions.** Because many ITS amplicons are *shorter* than the read, the
   read runs off the end of the amplicon and into the opposite primer. (So does 16S V4 on 2×300.) The DADA2 ITS tutorial removes
   primers in a way that accounts for this read-through, using cutadapt with the forward, reverse and
   reverse-complement primer sequences, `-n 2` so multiple primer hits are removed, and a minimum
   length ([DADA2 ITS workflow](https://benjjneb.github.io/dada2/ITS_workflow.html);
   [Nemabiome guide](https://www.nemabiome.ca/dada2_workflow)). A recent write-up adds that trimming
   primers on fixed-length reads creates 3′ length variants that DADA2 then cannot merge, and that
   truncation is not a substitute, because it discards the shorter reads
   ([dada2-rs #247](https://github.com/HPCBio/dada2-rs/pull/247)).
3. **Flanks must come off before anything compares sequences.** ITSx extracts ITS1, 5.8S and ITS2 by
   HMM models built from 20 groups of eukaryotes, and its authors warn that including parts of the
   neighbouring, very conserved SSU/5.8S/LSU in identification "can lead to severely misleading
   results"
   ([Bengtsson-Palme et al. 2013](https://besjournals.onlinelibrary.wiley.com/doi/10.1111/2041-210X.12073)).
   In practice studies extract the sub-region with ITSx before clustering and assignment. ITSx is Perl
   and needs HMMER. The guide of the field asks for it before clustering too: the ends of the genes show no species, errors in them
   disturb the clusters, and chimeras joined inside such short pieces are nearly impossible to recognise
   ([Tedersoo et al. 2022, Mol Ecol](https://onlinelibrary.wiley.com/doi/full/10.1111/mec.16460), §5.1). **[disputed]** what it changes in
   numbers: joined reads cut to the region against forward reads left as they are had a sensitivity 12.7 % higher in communities made in a
   computer, and 6.6 % lower in a real mixture of 189 strains; and only the reads left as they are overestimated the richness in OTUs, the more
   so the more reads there were ([Tosadori & Bosch 2026, Web Ecol](https://we.copernicus.org/articles/26/47/2026/)).

**Single reads vs merged pairs for ITS.** A widespread practice is to use **R1 only** for ITS, because
long ITS amplicons do not overlap on 2×300 and merging silently throws away exactly the long
(often Basidiomycota) variants, biasing the community. The cost is lower resolution and no
error-correction from the overlap. This choice should be a visible setting with an honest warning, not
a default hidden in the code. **[disputed]** — Tedersoo et al. 2022 advise joining the pairs unless the amplicon is longer than both
reads together, and leaving unpaired reads out; the comparison above found more of a real mixture with the forward reads alone. UNITE's own reference
sets are offered for ITS1, ITS2 and full ITS, which reflects that all three are in use.

---

## 4 · Assigning taxonomy

Four approaches are in current use:

| Method | Where | Idea |
|---|---|---|
| **Naive Bayes** (RDP Classifier; QIIME 2 `q2-feature-classifier`) | QIIME 2, DADA2 `assignTaxonomy` | k-mer frequency model trained on a reference; bootstrap confidence per rank. The most-cited route. |
| **SINTAX** | VSEARCH `--sintax`, USEARCH | Non-Bayesian: repeatedly subsamples k-mers, votes, reports a bootstrap. Needs no training step — the reference FASTA is used directly. |
| **IDTAXA** | R package DECIPHER | Learns a tree-structured classifier; designed to refuse over-classification. |
| **Consensus of best hits** | VSEARCH `--usearch_global`, BLAST + LCA | Align to the reference, take the consensus of the top hits. Simple, and what MetaPool's own Kaiju+LCA logic resembles. |

What the benchmarks say — and they disagree, largely along authorship lines:

- SINTAX's own paper reports accuracy comparable to or better than the RDP naive Bayesian classifier,
  with substantially lower error on **full-length** 16S and ITS due to lower over-classification, and
  only *comparable* performance on **V4** reads
  ([Edgar 2016, preprint](https://www.biorxiv.org/content/10.1101/074161.full.pdf)).
- IDTAXA's own paper reports it outperforming all other classifiers on the BLAST-16S and Warcup-ITS
  benchmarks ([Murali et al. 2018, Microbiome](https://link.springer.com/article/10.1186/s40168-018-0521-5)).
- An independent comparison on curated full-length 16S found **SINTAX and SPINGO** most accurate
  when trained on RDP ([Hung et al. 2022, Comput Biol Med](https://doi.org/10.1016/j.compbiomed.2022.105416)) —
  which conflicts with IDTAXA's ranking.
- The RDP Classifier and `q2-feature-classifier` "exhibit very similar performance when default
  parameters are used", and supplying realistic taxonomic weights for the environment improves
  species-level accuracy significantly
  ([Kaehler et al. 2019, Nat Commun](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC6789115/)).
- Naive Bayes is hard to beat: against random forests, neural networks and a perfect classifier, some practical
  cases left little to gain ([Ziemski et al. 2021, Front Microbiol](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC8249850/)).

**[disputed]** which classifier is most accurate. The reading that survives all of the above: on a
short region such as V4, the classifier matters **less than the reference database and the confidence
threshold**; the usual threshold is 0.7–0.8 bootstrap, and species-level calls from a 250–450 bp
fragment should be treated as hypotheses whatever the tool says.

### 4.1 · The reference databases

| Database | Marker | Current release | Size | Licence | Cadence |
|---|---|---|---|---|---|
| **SILVA** SSU | 16S + 18S | **144**, 26.08.2026 (LSU is still 138.2) | Ref NR 99: **905,628** sequences (Bacteria 607,252 / Archaea 32,179 / Eukaryota 266,197 on SILVA's page; 626,354 / 32,178 / 247,096 by the paths in its file, and the page does not say why); ARB file 476 MB; full Ref 7 GB; DADA2 training FASTA ~133–141 MB | **CC BY 4.0**, free for academic **and commercial** use with attribution. Note: the licence page also states possible benefit-sharing obligations under the CBD multilateral mechanism, including contributions to the Cali Fund from commercial users | roughly yearly |
| **UNITE** | ITS | **10.2**, 20.11.2026 | Fungi: 21,380 reference + 91,821 representative sequences (dynamic thresholds), or 21,380 + 163,967 with global and 3 % singletons. All-eukaryotes sets: 21,896 + 149,377 / 265,199. The release for USEARCH, UTAX and SINTAX: 185,347 sequences of fungi or 287,095 of all eukaryotes, 23 and 39 MB | **CC BY 4.0**, in the record of each file and at the foot of UNITE's pages; a citation and a DOI for each file | roughly yearly since 2018 (2024-04, 2025-02, 2026-11) |
| **PR2** | 18S (+ organelle 16S) | **5.1.1**, 27.10.2025 | "over 220,000 sequences" (homepage) / "about 240,000" (repository README) | Repository code is MIT; **the data licence is not stated** | irregular |
| **GTDB** (via SBDI-GTDB etc.) | 16S | tracks GTDB releases | smaller than SILVA | — | with GTDB |
| **Greengenes2** | 16S | 2022.10 and later | — | — | infrequent |
| **RDP** | 16S, ITS | legacy | — | — | effectively frozen |

Sources: [SILVA licence](https://www.arb-silva.de/silva-license-information/),
[SILVA release 144](https://www.arb-silva.de/documentation/release-144),
[UNITE repository](https://unite.ut.ee/repository.php),
[PR2](https://pr2-database.org/),
[PR2 repository](https://github.com/pr2database/pr2database).

Three things matter more than the table:

1. **The taxonomies disagree with each other.** Greengenes, SILVA and GTDB are taxonomically
   inconsistent, and few labels are shared below domain level
   ([Molano et al. 2023, preprint of GSR-DB](https://www.biorxiv.org/content/10.1101/2023.04.19.537515.full.pdf)). Mixing
   names from two databases in one paper produces nonsense. Pick one, name it with its version.
2. **Which is best is contested.** A 2025 benchmark over 69 mock communities (DADA2, genus level) found
   Greengenes2, MIMt and RefSeq consistently ahead of SILVA in recall, precision and abundances
   ([Baghbanzadeh et al. 2025, preprint](https://www.biorxiv.org/content/10.1101/2025.11.04.686545.full.pdf)).
   An earlier RESCRIPt comparison found SILVA gave the highest genus-level accuracy and best
   species-level coverage
   ([Robeson et al. 2021, PLOS Comput Biol](https://journals.plos.org/ploscompbiol/article/file?id=10.1371/journal.pcbi.1009581&type=printable)).
   Greengenes2's selling point is a single whole-genome reference tree that puts 16S and shotgun data
   on the same basis ([McDonald et al. 2024, Nat Biotechnol](https://www.nature.com/articles/s41587-023-01845-1)).
   **[disputed]**, clearly.
3. **Size costs time and memory.** *Training* QIIME 2's naive Bayes classifier on the V4 region took up to
   40 minutes and 25 GB of memory for SILVA, within 3 minutes and under 7 GB for RDP, GSR and Greengenes, about
   twice that for GTDB and Greengenes2
   ([Molano et al. 2024, mSystems](https://journals.asm.org/doi/10.1128/msystems.00950-23)). SINTAX has no
   training step, so these numbers say nothing about it; what it needs is in the design, §7.

For fungi there is effectively **one** database, UNITE; for 18S, effectively **one**, PR2. For 16S
there is a real choice, which is why a tool should not hard-code the list.

---

## 5 · What a publishable result contains

Collected from reporting guidelines and from what the contamination and normalisation literature asks
for.

**The data objects.** An **ASV (or OTU) table** of counts per sample; the **representative sequences**
as FASTA; the **taxonomy** per ASV with the confidence value and the database name and version. These
three, plus the raw reads in a public archive (SRA/ENA), are the minimum a reviewer can re-analyse.

**The read-count accounting.** A per-sample table of how many reads survived each step: input →
primer-trimmed → merged → quality-filtered → non-chimeric → classified. It is the first thing to look
at when a sample is odd, and the field treats its absence as a red flag. Multi-lab work on reference
reagents recommends minimum reporting standards covering "comprehensive details of methodologies,
pipeline parameters, and software versions employed"
([Anwar et al. 2025, mSystems](https://journals.asm.org/doi/10.1128/msystems.00466-25)).

**Negative controls and contamination.** The 2025 Nature Microbiology guidelines ask authors to
explicitly report the quantity and type of negative controls **for each batch**, to hold control
sequence data to the same standards as sample data, and to report qPCR quantification of the controls
next to the samples ([Fierer et al. 2025, Nat Microbiol](https://www.nature.com/articles/s41564-025-02035-2)). The
standard removal tool is **decontam**, which has two modes: the *frequency* method compares a taxon's
abundance to total DNA concentration, and the *prevalence* method compares samples with controls — and
the prevalence method **cannot run at all without negative controls**. Practical advice is to report
the composition of the controls and the decontamination criteria so a reviewer can judge them
([CD Genomics](https://www.cd-genomics.com/microbioseq/resources/low-biomass-microbiome-study-design.html), a vendor
resource; treat as practice, not standard). Bee gut samples are not low-biomass, but pollen, wash and
extraction-blank controls still catch kit contamination.

**A few reads are not a finding.** Reads of one sample turn up in others of the same run
([cross-talk, USEARCH manual](https://drive5.com/usearch/manual10/crosstalk.html)), and some errors pass the
denoiser. One published rule keeps a sequence if it reaches 0.25 % of the reads in **at least one** sample of the study
([Reitmeier et al. 2021, ISME Commun](https://doi.org/10.1038/s43705-021-00033-z), from mock communities and mice with a
known flora). That is aimed at false sequences. It cannot remove strays: they are frequent next door. From what share **within** a
sample a bacterium counts as present is another question, and I found no agreed value; what mock communities say here is in
the design, §3.3.

**Library size and normalisation.** This is the loudest live argument in the field.

- Schloss argues from simulations that **rarefaction is currently the best approach**: only
  rarefaction-based distances were insensitive to sequencing effort, against uncorrected counts,
  relative abundances, CSS and SRS, and it controlled for depth even when depth was confounded with
  treatment group ([Schloss 2024, mSphere 9:e00354-23](https://journals.asm.org/doi/10.1128/msphere.00354-23)).
  A follow-up extends the claim against robust Aitchison PCA and other compositional methods
  ([Schloss 2026, mSystems](https://journals.asm.org/doi/10.1128/msystems.00930-26)).
- The compositional-data camp holds that rarefying discards valid data and reduces statistical power
  (the "waste not, want not" position), and prefers CLR-based methods.

**[disputed]** — genuinely, and a reviewer may ask for either. The defensible answer is to **report
both**: rarefied diversity *and* the raw table, with the rarefaction depth, the random seed and how
many samples were dropped by it stated.

**Diversity.** Alpha diversity (observed ASVs, Shannon, Simpson — **not** Chao1/ACE on ASVs, §2.1) and
beta diversity (Bray–Curtis and Jaccard always; weighted/unweighted UniFrac if a phylogenetic tree was
built), with the ordination and a statistical test (PERMANOVA) of the grouping.

**16S copy number.** Taxa differ in how many 16S copies their genomes carry (some clades carry more
than ten), so read counts are skewed relative to cell counts. Correction tools exist — rrnDB,
CopyRighter ([Angly et al. 2014, Microbiome](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC4021573/)),
and PICRUSt's built-in correction — but Louca et al. found copy numbers can be predicted accurately
only for taxa with closely to moderately related sequenced representatives, and concluded the problem
remains unsolved
([Louca et al. 2018, Microbiome](https://microbiomejournal.biomedcentral.com/track/pdf/10.1186/s40168-018-0420-9)).
**[disputed]**; the conservative course is not to correct, and to describe the result as relative read
abundance rather than relative abundance of cells.

**The checklists.** **STORMS** — 17 items in six sections, for human microbiome studies
([Mirzayi et al. 2021, Nat Med](https://pubmed.ncbi.nlm.nih.gov/34789871/);
[stormsmicrobiome.org](https://www.stormsmicrobiome.org/)) — and its environmental/host-associated
successor **STREAMS**, 67 items
([Kelliher et al. 2025, Nat Microbiol](https://pubmed.ncbi.nlm.nih.gov/41326814/)). For a bee study STREAMS is the
relevant one.

---

## 6 · What is special about bees

### 6.1 · The bacterial community is small, known and shallow

The honey bee gut community is unusually simple: a handful of host-restricted phylotypes. Five are
usually called core — **Gilliamella**, **Snodgrassella**, *Lactobacillus* **Firm-5**,
*Lactobacillus* **Firm-4**, and **Bifidobacterium** — and in one study of 566 bees *Gilliamella*,
*Snodgrassella*, Firm-5 and *Bifidobacterium* were present in **every** bee, with Firm-4 in 98.4 %
([Kešnerová et al. 2020, ISME J](https://academic.oup.com/ismej/article/14/3/801/7474760)).

Two naming points that will otherwise confuse a database lookup:

- **Firm-4 is now *Bombilactobacillus***; Firm-5 stays within *Lactobacillus*. A 2026 meta-analysis
  names six core genera from 16S data: *Lactobacillus*, *Bombilactobacillus*, *Gilliamella*,
  *Snodgrassella*, *Frischella*, *Bifidobacterium* — and four more from whole-genome data: *Entomomonas*,
  *Bartonella*, *Apilactobacillus*, *Commensalibacter*
  ([Vardazaryan et al. 2026, Sci Rep](https://www.nature.com/articles/s41598-026-62172-4); with new bees from Armenia).
- ***Bartonella apis* is generally classed as non-core**, alongside *Frischella* and
  *Commensalibacter* — but "core" depends on the population: a study of African savannah honey
  bees found *Commensalibacter*, *Bartonella* and *Bifidobacterium* dominant and no *Gilliamella* at all
  ([Khumalo et al. 2025, Appl Microbiol Biotechnol](https://pmc.ncbi.nlm.nih.gov/articles/PMC12532740/)). For bees of another region, assume
  nothing from European studies.

### 6.2 · The 16S pitfall that matters most here

**A 250–450 bp 16S fragment cannot separate the bee's own symbionts at the level the bee literature
discusses them.** Two Firm-5 strains, wkB8 and wkB10, are **98.9 % identical at 16S but share only
86.0 % average nucleotide identity** across orthologous genomic regions
([Kwong et al. 2014, Genome Announc](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC4241670/)) — far
beyond the 97 % OTU threshold and beyond what a single-nucleotide ASV difference can be trusted to
mean. The 2026 meta-analysis makes the consequence explicit: its 16S datasets resolved *Lactobacillus* to two species
where whole-genome data showed four, and core species of *Gilliamella* came out of whole-genome data only
([Vardazaryan et al. 2026](https://www.nature.com/articles/s41598-026-62172-4)). A
2025 study of overwintering bees says its view of *Lactobacillus* is "limited by
the nature of 16S rRNA sequencing" and recommends qPCR or shotgun for finer detection
([Brar et al. 2025, Sci Rep](https://www.nature.com/articles/s41598-025-90763-0)).

**Consequence for this project:** 16S amplicons answer "which phylotypes, in what proportion, across
many samples cheaply". They do not answer "which strain" or "which functions" — that is what MetaPool
on shotgun data is for. The two are complements, not competitors.

### 6.3 · Plant and host DNA in 16S

The standard V4 primers 515F/806R **also amplify chloroplast and mitochondrial 16S**. Bees eat pollen and nectar,
so plant organellar DNA is in the gut by construction. In a study of the solitary resin bee *Megachile
tosticauda* with 515F/806R, chloroplasts and mitochondria made up **69.6 % of all reads**
([Williamson et al. 2025, FEMS Microbiol Ecol](https://academic.oup.com/femsec/article/101/4/fiaf023/8052006)).
Primers built to leave chloroplasts out exist, for another region: versions of 799F, tested on
plant-eating insects ([Hanshew et al. 2013, J Microbiol Methods](https://doi.org/10.1016/j.mimet.2013.08.007)). In plant
tissue the problem can be extreme: samples without PNA blockers lost an average of 92 % of reads to
chloroplast
([Flörl & Bokulich 2025, PhytoFrontiers](https://apsjournals.apsnet.org/doi/10.1094/PHYTOFR-11-24-0124-SC)).

Two mitigations, and both should be visible: **PNA blocking clamps at the bench** (reduce chloroplast
~88 %, mitochondria >95 % in the cited test), and **filtering chloroplast/mitochondrial ASVs after
classification** — which SILVA supports directly, since it labels them. Any tool for bee 16S must do
the second by default and report how many reads it removed.

### 6.4 · Fungi and microsporidia

Bee-associated fungi (yeasts in nectar and bee bread, *Ascosphaera*, moulds) are ordinary ITS
territory. **Microsporidia are not.**

- Microsporidia are detected in the bee literature by their **own small-subunit rRNA**, which that
  literature calls the "16S rRNA" gene, with species-specific primers — e.g. a multiplex assay that
  co-amplifies the *N. apis* and *N. ceranae* 16S rRNA gene together with the bee's *RpS5*
  ([Hamiduzzaman et al. 2010, J Invertebr Pathol](https://pubmed.ncbi.nlm.nih.gov/20570679/)); one survey reports *Vairimorpha
  ceranae* as "the only species detected by amplification of the 16S rRNA amplicon"
  ([Shekh Faraj & Rashed 2026, Open Vet J](https://pmc.ncbi.nlm.nih.gov/articles/PMC13314053/)).
- **[inference]** Universal *bacterial* 16S primers are designed on bacterial conserved regions and so
  would not be expected to amplify a eukaryotic SSU; a bacterial 16S survey therefore will not report
  *Nosema*/*Vairimorpha*. I did not find this stated as such in a source and it should be checked
  against primer-specificity data before being published.
- Whether **ITS** detects them is an open question, and **ITS2 is the worse bet**. *Vairimorpha necatrix*, a close
  relative, "has no 5.8S rRNA": that stretch is the beginning of its large-subunit rRNA
  ([Vossbrinck & Woese 1986, Nature](https://doi.org/10.1038/320287a0)), so the spacer called ITS2, between 5.8S and
  LSU, is not there to amplify **[inference]** for the bee's species. It agrees with the in-silico numbers of §1.2: of UNITE's
  Microsporidia ITS1 primers amplified over 90 %, ITS2 primers 20–59 %. I did not check whether *V. ceranae* is
  in UNITE, and a match in a computer is not a PCR on a bee. The bee study that sequenced 16S and ITS2 screened
  for *Nosema* separately, with the isolated DNA as the template
  ([Ptaszyńska et al. 2021, Pathogens](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC8004708/)). **Treat "ITS will
  find Nosema" as unproven.** If microsporidia are a question in the study, the reliable routes are a
  species-specific PCR/qPCR, an 18S amplicon with PR2, or shotgun data.
- **Naming, and it is [disputed].** Tokarev et al. (2020, *J Invertebr Pathol* 169) redefined the
  genera and moved *Nosema ceranae* to ***Vairimorpha ceranae***
  ([ScienceDirect](https://www.sciencedirect.com/science/article/abs/pii/S0022201119302435)), on the
  grounds that *N. apis*, *N. bombi* and *N. ceranae* are closer to *Vairimorpha necatrix* than to the
  *Nosema* type species. A published critique argues the revision "was flawed and misleads the bee
  scientific community" and would put *Vairimorpha* back into *Nosema*
  ([Bartolomé et al. 2024, J Invertebr Pathol](https://doi.org/10.1016/j.jip.2024.108146)).
  Most 2020–2026 papers write **"*Vairimorpha* (*Nosema*) *ceranae*"**, which is the safe form to use.

---

## 7 · Summary of what is still disputed

Listed in one place, because a tool must not hide these behind a default:

1. **Which 16S region** (V4 vs V3–V4 vs V1–V2) — no consensus; profiles are not comparable across regions.
2. **ITS1 vs ITS2** — ITS2 is the common default; both are biased, differently.
3. **ASVs vs OTUs** — ASVs have largely won, but the choice measurably moves diversity results, and
   some statistics (Chao1, ACE) are invalid on ASVs.
4. **Which denoiser** — DADA2 is the most used; USEARCH's UNOISE3 and Deblur were more specific and DADA2 more
   sensitive in one mock benchmark.
5. **Which classifier** — the benchmarks of SINTAX's and IDTAXA's authors favour their own tools; an
   independent one on full-length 16S favoured SINTAX and SPINGO, not IDTAXA (§4).
6. **Which 16S reference** — a 2025 benchmark puts Greengenes2 ahead of SILVA; a 2021 one put SILVA
   first. The taxonomies are mutually inconsistent.
7. **Rarefaction vs compositional methods** — an active argument, with simulation evidence published
   on the rarefaction side in 2024 and 2026.
8. **16S copy-number correction** — tools exist; the 2018 assessment says the problem is unsolved.
9. **What ITSx gains** after modern denoising — the field's guide asks for it; the one measurement found has opposite signs on
   made and on real communities (§3).
10. **Whether ITS detects microsporidia** — unproven; ITS2 is the worse bet (§6.4); do not rely on it.
11. **From what share of a sample's reads a bacterium counts as present** — no agreed value found (§5).

---

## 8 · What this means for a tool

Short version, expanded in [amplicon_design.md](amplicon_design.md):

- The six steps of §2 are stable enough to build on; the *parameters* of those steps are where the
  disputes live, so they must be visible and recorded, not buried.
- The marker decides the recipe (§3). A single pipeline with a marker switch, not one pipeline with a
  length parameter.
- The reference database must be the user's own file, pinned and cited (§4.1) — there is no fixed list
  to hard-code, and the licences require attribution.
- The result must carry the read-count accounting, the controls, the parameters and the database
  version (§5), or it is not publishable regardless of how good the numbers are.
- For bee 16S specifically: remove chloroplast and mitochondrial ASVs by default and say how many
  (§6.3), and never present an ASV as a strain (§6.2).

---

## 9 · What was not looked up

SILVA's page (release 144, licence) and its file were read on 24.12.2026, UNITE's pages and records and PR2's list of files on 30.12.2026, the
files of UNITE and PR2 themselves on 31.12.2026 (design, §4.2). Not looked up a second time: nf-core, the DADA2 tutorials, Technology Networks and CD Genomics; McDonald et al. 2024, Hanshew et al. 2013 and STREAMS beyond their
abstracts; and the numbers on PNA clamps in §6.3 (92 %, 88 %, 95 %).

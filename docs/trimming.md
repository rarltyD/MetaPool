# Trimming the reads

A read that is longer than its piece of DNA runs on into the adapter, and the ends of reads are often poor. «Trim…» in MetaPool's window and
`metapool trim` on the command line cut both off, and leave out the reads that are too short or too poor then. The work is done by
[fastp](https://github.com/OpenGene/fastp) 1.4.0. The files of the samples are only read: the trimmed reads go to a new folder.

It is for shotgun reads of Illumina and MGI in FASTQ, single or paired, plain or `.gz`. MetaGenus trims its own reads and does not need it.
FASTA has no qualities, and long reads (Nanopore, PacBio) need other programs: both are refused.

## When it is worth it

**Before MetaCleaner: yes.** MetaCleaner knows a read of the host by its whole length, so a host's read with an adapter or a poor tail at its end
is taken for a read of something else and stays. In a check on made reads, where three fragments of ten were shorter than the read, 1,500 pairs
of the host gave:

| | pairs of the host left |
|---|---|
| trimmed, then cleaned | 0 |
| cleaned, then trimmed | 274 |

So the order is: «Trim…», then MetaCleaner with the trimmed files, then the analysis. When samples in the list were cleaned already, the dialog says so.

**Before the analysis alone: it changes little.** Kaiju looks for a match inside the read, and an adapter behind the match does not take it away. In
a check with 30,000 made pairs of known viruses, again with three short fragments of ten, on the viruses database:

| | MEM, raw | MEM, trimmed | Greedy, raw | Greedy, trimmed |
|---|---|---|---|---|
| a taxon on the right lineage | 29,688 | 29,712 | 28,827 | 28,836 |
| a wrong taxon | 44 | 20 | 84 | 29 |
| none | 268 | 268 | 1,089 | 1,135 |

There are fewer wrong names, and as many right ones. How much it is on your reads depends on how short their fragments are: `trimming.html` says how
many reads had an adapter.

## In the window

1. Add the samples on «New analysis» and press «Trim…».
2. Leave the settings as they are, or change them (below), and press «Trim».
3. When all of them are done, the trimmed files stand in the list in place of the old ones, under the same names. For MetaCleaner, untick «Then analyse
   the trimmed reads» and add the new folder there with «From folder…».

The new folder is `trimmed_<date>-<time>` in `MetaPool-trimmed` in the MetaPool folder, or where you choose. «Stop» ends the work; the samples that were
done by then stay, whole and recorded.

| setting | at first | what it means |
|---|---|---|
| Adapters | found in the reads | the known ones (Illumina TruSeq, Illumina Nextera, MGI / BGI) are looked for in the first 250,000 reads of each sample; or choose one, type your own letters (those for R1 and for R2 with a comma between), or «Not cut» |
| Quality of the tails | 20 | a read is cut back from its end until four letters in a row have at least this mean quality; 1 to 30, or 0: not cut |
| Shortest read | 33 | shorter reads are left out; Kaiju finds nothing in fewer than 33 letters, which are 11 amino acids |

## What is cut, exactly

- **A known adapter**: it and all that follows. Ten reads that hold its first 13 letters are enough to choose it.
- **An unknown one, in pairs only**: when the two mates overlap, what stands behind the overlap belongs to neither. An overlap has more than 30
  letters, so of a fragment of 30 letters or fewer the unknown adapter stays. Single reads with an unknown adapter are not cut, and the report says that
  none was found: type its letters if you know them.
- **Runs of G at the end**, if the reads have them (one of 5,000 or more ends in ten G): a sequencer with two colours writes G where it sees nothing.
  On the command line `--poly-g yes` or `no` decides it.
- **Poor tails**, by the rule above.

Then a read is left out when it is shorter than asked for, when more than 40 % of its letters have a quality below 15, or when it has more than
5 N. Of a pair both mates go, so the two files stay in step.

Three habits of fastp to know: four letters of a known adapter or fewer, at the very end of a read, stay; a longer piece of it is known with one wrong
letter in eight, not with more; and where a tail is cut, up to three letters more go than the rule asks for.

## What you get

| file | what it is |
|---|---|
| `<sample>_R1.trimmed.fq.gz`, `<sample>_R2.trimmed.fq.gz` (one file `<sample>.trimmed.fq.gz` for single reads) | the reads that stay, in the old order, under their names |
| `trimming.html` | the report: how many reads and letters stay, why the others went, the mean quality along the read before and after. It loads nothing from the Internet |
| `trimming.json` | the record: the settings, every number, the SHA-256 of every file that was read and written, and the one command of fastp of each sample. Run by hand it gives the same files, byte for byte |
| `<sample>.fastp.json` | what fastp says itself |

Every read is counted once: kept, or left out for one reason. MetaPool counts the reads of the old and the new files itself, and if fastp's numbers were
others the sample would be refused. An analysis of trimmed reads names the trimming in its `run_log.txt`; so does one of reads that were trimmed and
then cleaned. `trimming.json` is written last of a sample's files: after a power cut or a `kill -9` a file that it does not name is of a sample that was
not finished.

## What is refused

fastp reads some damaged files to the damage, or not at all, and ends as if all were well. So MetaPool reads every file beside it, to the last byte, and
refuses, with the name of the file and the number of the read: a file that is cut short or damaged, letters without their qualities, mates that are
not of one pair or stand in another order, FASTA, qualities in the old encoding of before 2011 (Phred+64), reads of more than 1,000 letters. A disk
without room for the new files is refused before the work.

Files with the line ends of Windows are refused too, though nothing is damaged in them: fastp reads a file in pieces of 8 MiB, and where a line of such
a file ends just at the end of a piece it takes the rest for nothing. A sequencer does not write such files; an editor, or a transfer that
«translates» text, does.

## On the command line

```powershell
.\tools\MetaPool-cli.cmd trim -1 "G:\my reads\sample1_R1.fastq.gz" -2 "G:\my reads\sample1_R2.fastq.gz" --out G:\trimmed
.\tools\MetaPool-cli.cmd trim --samples G:\samples.tsv --out G:\trimmed --adapters nextera --tail-quality 15 --shortest 50
```

`--adapters`: `auto`, `truseq`, `nextera`, `mgi`, `none` or letters. `--samples` is the table that `run` takes ([cli.md](cli.md)). `--out` is a folder that
does not exist yet. Ctrl+C stops as «Stop» does. The exit code is `0` when all samples are done, `2` when it was refused before the work, `1` when a sample
failed during it (those before it stay), `130` when it was stopped.

It takes seconds to minutes: 2,000,000 pairs of 150 letters took about 17 s on 10 threads of a laptop.

## What is checked

On made reads, of which the check knows where each fragment ends, where its poor tail begins and which adapter follows: the right adapter is found; every
read that stays is the beginning of the read it was; every read is counted once; the recorded command gives the same bytes; nothing asked for changes nothing;
more than twenty kinds of damaged, foreign and changed files are refused in words; stopped, killed and with a full disk it leaves whole samples or nothing. Through the window:
MEM and Greedy of trimmed samples as plain Kaiju, read by read.

On published reads of a MiSeq: in eight libraries of the V4 region of the 16S gene every fragment ends with a known primer, so its end is known whatever
follows it. Of 1,126,804 reads 695,210 ran past that end. Those of them that stayed (99.6 %) end now:

| where | share |
|---|---|
| exactly at the end of the fragment | 87.1 % |
| before it, as the tail was poor | 9.0 % |
| 1 to 4 letters behind it, the habit of fastp named above | 3.6 % |
| further behind it | 0.3 % |

**Not checked:** real reads of a sequencer with two colours (NextSeq, NovaSeq), whose runs of G were tried on made ones only, and real reads of MGI.

## Citation

If you use the trimming, cite fastp: Chen S. fastp 1.0: An ultra-fast all-round tool for FASTQ data quality control and preprocessing.
*iMeta* 4(5), 2025, e70078. https://doi.org/10.1002/imt2.70078

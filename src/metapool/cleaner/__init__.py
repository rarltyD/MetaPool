"""MetaCleaner: host read removal before Kaiju, a separate program beside MetaPool.

reads.py reads FASTA/FASTQ records with their exact bytes; clean.py runs Bowtie2
and keeps the records (or pairs) none of whose reads aligned to the host;
host.py builds a host database from a genome FASTA. Design:
docs/metacleaner_design.md. The name «MetaCleaner» is never translated.
"""

NAME = "MetaCleaner"

# the window saves every cleaning here, one folder per sample (<label>_<date-time>, with its
# own cleaning.json); MetaPool's «From MetaCleaner» lists the same folder. There is no choice.
RESULTS = "MetaCleaner-results"


def results_folder(project_root):
    from pathlib import Path
    return Path(project_root) / RESULTS

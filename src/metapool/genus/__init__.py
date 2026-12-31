"""MetaGenus: which organisms are in a sample by the reads of one gene, a separate program beside MetaPool. Bacteria and
archaea by the 16S, fungi by the ITS, eukaryotes by the 18S.

genes.py says what differs between the three; primers.py knows the pairs of primers, tools.py runs the pinned programs
(cutadapt, VSEARCH; ITSx for the ITS) and keeps every command line; reference.py makes a reference package of a database
the user downloaded; route.py goes from the reads to the ASVs, their counts and names; tables.py, diversity.py and
report.py write what is published, analysis.py puts it together, cli.py and gui.py are its two faces. Design:
docs/amplicon_design.md. The name «MetaGenus» is never translated.
"""

NAME = "MetaGenus"

# The window saves every analysis here, each in a folder of its own (<label>_<date-time>). There is no choice.
RESULTS = "MetaGenus-results"


def results_folder(project_root):
    from pathlib import Path
    return Path(project_root) / RESULTS

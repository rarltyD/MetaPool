"""The marker genes MetaGenus reads, and everything that differs between them: whom they show, which names leave the table, what an
analysis of them cannot say, which database is the usual one. The route is one for all three.

    16S   bacteria and archaea
    18S   eukaryotes: the same gene of the ribosome in their cells
    ITS   fungi: the two pieces between the genes of the ribosome, ITS1 and ITS2, which differ between near species
"""

from __future__ import annotations

from dataclasses import dataclass

from metapool.genus.words import Text


@dataclass(frozen=True)
class Gene:
    key: str                            # as the command line, the references and the records call it
    who: Text                           # what the window lets one choose
    first: str                          # the rank that says whether an ASV is of the organisms that are looked for,
    own: frozenset[str]                 # and what stands there when it is
    gone: tuple[tuple[str, str], ...]   # (key, what filters.tsv says) of the ASVs that leave by their names
    title: Text                         # of the report's section with the organisms
    limits: tuple[Text, ...]            # what such an analysis cannot say, whoever makes it
    readme: str
    database: str                       # the usual one, where it is, and which of its files to take
    site: str
    advice: Text


_ONE_SEQUENCE = Text("An ASV is a sequence, not a species: one organism may have several, and several organisms may share one.")
_TO_THE_GENUS = Text("Names go down to the genus. A piece of this gene seldom tells species apart; the species in the tables are not confirmed.")

GENES = {gene.key: gene for gene in (
    Gene("16S", Text("Bacteria, 16S"), "domain", frozenset({"Bacteria", "Archaea"}),
         (("chloroplast", "chloroplasts (plants, pollen, algae)"), ("mitochondria", "mitochondria"),
          ("other domain", "neither Bacteria nor Archaea"), ("no domain", "not named even to a domain")),
         Text("Bacteria in the samples"),
         (Text("Shares are of reads, not of cells: some bacteria have one copy of this gene and some more than ten, and the primers do not "
               "copy all of them equally well."), _ONE_SEQUENCE, _TO_THE_GENUS),
         "which bacteria are in the samples, by the 16S gene", "SILVA", "https://ftp.arb-silva.de/current/Exports/",
         Text("MetaGenus downloads nothing by itself. For bacteria the usual database is SILVA: take the newest file "
              "SILVA_…_SSURef_NR99_tax_silva_trunc.fasta.gz from its site (about 300 MB, free) and choose it here. "
              "GTDB and Greengenes2 are read too.")),
    Gene("18S", Text("Eukaryotes, 18S"), "domain", frozenset({"Eukaryota", "Eukarya"}),
         (("chloroplast", "plastids"), ("mitochondria", "mitochondria"),
          ("nucleomorph", "nucleomorphs: what is left of the nucleus of an alga inside another one"),
          ("other domain", "no eukaryotes"), ("no domain", "not named even to a domain")),
         Text("Eukaryotes in the samples"),
         (Text("Shares are of reads, not of cells or of biomass: a small alga has a few copies of this gene, a ciliate or a dinoflagellate "
               "thousands, and the primers do not copy all of them equally well."), _ONE_SEQUENCE, _TO_THE_GENUS),
         "which eukaryotes are in the samples, by the 18S gene", "PR2", "https://github.com/pr2database/pr2database/releases",
         Text("MetaGenus downloads nothing by itself. For eukaryotes the usual database is PR2: take the newest file "
              "pr2_version_…_SSU_taxo_long.fasta.gz from its page of releases (about 60 MB, free) and choose it here.")),
    Gene("ITS", Text("Fungi, ITS"), "kingdom", frozenset({"Fungi"}),
         (("other domain", "no fungi"), ("no domain", "not named even to a kingdom")),
         Text("Fungi in the samples"),
         (Text("Shares are of reads, not of cells or of biomass: a fungus has from ten to more than a thousand copies of the ITS region, and "
               "short ones are copied and read better than long ones."), _ONE_SEQUENCE,
          Text("A species is named only where its support is enough and the ASV is nearly the same as a sequence of that species. Some near "
               "species have one and the same ITS: there the name is one of several possible.")),
         "which fungi are in the samples, by the ITS region", "UNITE", "https://unite.ut.ee/repository.php",
         Text("MetaGenus downloads nothing by itself. For fungi the usual database is UNITE: take the newest release for UTAX and SINTAX "
              "with all eukaryotes, utax_reference_dataset_all_….fasta.gz, from its site (about 40 MB, free) and choose it here. With the "
              "file of fungi alone the ITS of a plant would be given the name of a fungus.")))}

# PR2 writes these behind every name of a gene that is not of the cell's own nucleus.
MARKS = {"plas": "chloroplast", "apic": "chloroplast", "chro": "chloroplast", "mito": "mitochondria", "nucl": "nucleomorph"}


def foreign(gene: Gene, names: dict[str, str], organelles: bool, others: bool) -> str:
    """Why an ASV with these names ({rank: name}, those that count) leaves the table: a key of `gone`, or nothing. `organelles`: whether
    the genes of plastids and mitochondria leave; `others`: whether what is not of the organisms that are looked for does."""
    first, _, mark = names.get(gene.first, "").partition(":")
    if gene.key == "16S":
        organelle = "chloroplast" if names.get("order") == "Chloroplast" else "mitochondria" if names.get("family") == "Mitochondria" else ""
    else:
        organelle = MARKS.get(mark, "") if gene.key == "18S" else ""
    if organelle and organelles:
        return organelle
    if not others:
        return ""
    return "no domain" if not first else "" if first in gene.own else "other domain"

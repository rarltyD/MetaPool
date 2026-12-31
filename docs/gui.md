# The MetaPool window

The window is Tkinter/ttk from Python's standard library (`src/metapool/gui/`); the folder ships its own Python and
Tcl/Tk ([windows_portable_workflow.md](windows_portable_workflow.md)). The window never runs Kaiju itself: every job
runs in the pinned Linux worker ([wsl_worker_contract.md](wsl_worker_contract.md)).

![The «New analysis» section](pictures/new_analysis.png)

## Starting

Open `MetaPool.exe`. The portable folder checks its own files first and starts its bundled `pythonw.exe` in isolated
mode; a damaged or incomplete folder stops with a message ([windows_portable_workflow.md](windows_portable_workflow.md),
«How the folder protects itself»). The start, the window's readiness, the end and errors are
written to `work/gui-launch.log`; an error is also shown in a window. The window opens at once and connects to the Linux
runtime chosen in `wsl-worker.json` while it is already in use; a wrong fingerprint or an unreachable worker blocks analysis
until it is fixed or another runtime is chosen. The window does not install WSL or change Windows components.
A second start shows the window that is open; «New window» opens another one.

## Layout

MetaPool, MetaCleaner (the host read removal app) and [MetaGenus](metagenus.md) (bacteria, fungi and eukaryotes by a marker gene) have one
frame. At the left is the menu: the sections of the program, below them the two other programs, whether Linux is
connected, the version, the language box (English, Русский, Қазақша, 中文, 日本語, 한국어, Français, Español, Deutsch,
Português), the light or dark theme and «New window». The language and the theme are remembered and shared by the three;
the theme changes at once, MetaPool's language after a restart.

A section is made of blocks, each with its title, its «?» and its buttons in a band above it. The bar at the bottom is the
same on every section: what the program is doing, and while an analysis or a database build runs its progress, how long it has
been running and «Stop». On «New analysis» it holds «Check readiness» and «Start analysis», always in sight. A «?» opens its
hint under the mouse, on a click and with the keyboard.

The letters, the buttons, the rows and the pictures have one size in all three programs (`SIZE` in `gui/theme.py`): the usual
text is 16 dots high. On a screen of fewer than 1,000 lines everything is smaller, the text 13 dots: a page would not fit
otherwise, and it is mostly a finer screen on which Windows enlarges the window by itself (125 % of 1,080 lines leaves 864).

A section, a dialog and the window itself are drawn out of sight and shown when they are whole. The smallest window is 960×640
dots of an unscaled screen (1152×768 where everything is larger); there a table leaves out the column that matters least (the
lineage, the job's name) so that the others can be read, and the hint of a row says what was left out and, whole, the text of a
cell that is cut.

## Sections

**New analysis**

- *Samples*: add a sample (FASTA/FASTQ, also gzip, with an optional R2), a whole folder of samples, or
   **From MetaCleaner…** — a list of the cleaned samples in `MetaCleaner-results/` to tick. R1 and R2 may not be
   the same file; a path copied with Explorer's «Copy as path» is accepted with its quotes. A name in the table is changed
   by a double-click on it (or F2 on the chosen row): it is what the tables, the charts and the list of analyses call the
   sample; two samples with one name get «(2)» when the analysis starts.
   **Trim…** cuts the adapters and the poor tails off the reads of the samples in the list and puts the trimmed files, in a new folder,
   in place of the old ones, which are only read ([trimming.md](trimming.md)).
   **Run in turns that fit the disk** (off by default): with more than one sample, MetaPool first counts the
   reads of each sample, shows a plan — turns that fit the free disk now, the largest samples first, and any sample
   that does not fit even alone — and after «Yes» runs one turn after another, each a job of its own. Each turn is
   planned again when it begins. When a turn is finished, the window keeps a verified copy of its results (and saves
   them to the chosen folder), and only then is its copy in Linux deleted to make room for the next turn. With a
   results folder chosen, each turn is kept only there: the folder holds every file of the results, and once
   it has been read again and found equal to the job's certificate, file by file, the window's own copy of the turn
   is deleted too. «Jobs» then shows «results kept only in <folder>» and opens the turn from that folder; a folder
   moved, renamed or changed later is named when the jobs are refreshed or the result is opened. Stop, a refusal or
   a closed window leave the analysis where it was: «Start analysis» with the same samples and settings offers to
   continue it.
- *Database*: the chosen one, its method, parts and memory for one part, and why it does not suit, if so; «Change…»
   opens the section where it is chosen. The Kaiju build is chosen automatically from the database and the mode;
   that never replaces an installed build.
- *Search settings*: the Kaiju mode (MEM: exact matches; Greedy: substitutions, scored), CPU threads and the Kaiju
   memory limit, with a line that says how many parts are searched at once or why the limit does not do. «More
   settings» opens the minimum length, the Greedy score, mismatches and E-value, and SEG; closed, it names their values.
- *Save results to*: the folder the results are saved to.

«Check readiness» checks the reads, the database, the pinned build and the resources before a job is created; no
command line is typed by the user.

**Database & runtime**: the catalogue of prepared databases, «Install tiny example», «Build database…» (prepared
proteins FASTA with `accession_taxid` headers, `nodes.dmp`, optional `names.dmp`, a new database ID and the number of
parts; [database_packages.md](database_packages.md)), the method of each database («By parts (MetaPool)» or «Whole
index (Kaiju)»), «Check WSL», «Connect Linux (WSL)» and «Linux version…», which checks a saved runtime before it is
chosen. «Check build» checks the files of a build, runs `kaiju -h` and checks the version and the required functions;
a package description alone is never shown as a check.

**Jobs**: progress, errors, earlier results and Resume. A stopped or interrupted job («Interrupted — can be
resumed») continues from its verified checkpoints with the same pinned engine, inputs and database, whatever is
selected for new analyses.

**Debug…** (on «Jobs») shows what analyses keep on MetaPool's Linux disk, with the size of each: unfinished
analyses (failed, stopped, interrupted or never started), deleted whole with the copies of reads only they used; the
working files of finished ones (their results, configuration and certificate stay, and open and export as before);
leftovers; the analyses of older MetaPool versions (an update makes a new runtime and leaves the old one's analyses
where they were; their databases and program files stay); copies of reads that no unfinished analysis needs. A
running analysis, one created in the last ten minutes, a job whose folder holds finished results (a certificate or a
release record, whatever its state says), a runtime another window is connected to or with an analysis running in it,
and a newer runtime are shown grey and never deleted. Selecting a group selects all of it; «Delete selected…» asks
first, then says what was freed and what was refused, item by item; Stop ends after the current item. Each item is
first moved, all of it, into the runtime's hidden folder of deletions and only then deleted: if a move fails, what
had moved is put back and nothing is deleted; if the deletion stops part way, the window says what it freed and
that the rest waits under «Deletions cut short». Deleting frees space inside
Linux only: «Compact the Linux disk…» gives it back to the Windows drive — it stops every WSL system, and asks for
administrator rights only when Windows refuses this account ([read_only_disk.md](read_only_disk.md), «Freeing the disk
from the window»).

**Results**: the main numbers (samples, reads or pairs, the classified share, taxa), then *Taxa* (pages of taxa with scientific
names, search), *Organism groups* and *Reads / pairs* (the first rows with the original names); the rank tables
(`kaiju2table` with this database's taxonomy); Krona; «Export» of the full table (TSV/CSV, in the background, published
atomically), the HTML report and «Save results folder…»; under «More», the result's folder and «Compare with kaiju.out…». A pair
counts as one object; a taxon's share is of all input objects, not of cells; unclassified objects have no score. Numbers are written
as the window's language writes them («12 000», «71,3 %»); the exported tables always have a point and no spaces. The HTML report
holds the same numbers and bars in one page for a browser, light or dark as the reader's system is. A folder named
`.MetaPool_…partial-…` is a results folder still being saved. When a window is killed or the computer is switched off meanwhile,
such a folder stays; the next window deletes it once it is connected, and with it the unfinished copy of results in `work/`.

Beside every name there is a bar for its share: in *Taxa* against the largest taxon of the level, on every page and in every
order, in a search too, so a taxon has the same bar everywhere; in *Organism groups* against the largest group, and in the
list under it against the largest taxon of that group. In *Taxa* a chosen row shows its whole lineage under the table, which
the column has no room for. «Krona» opens a copy of the chart with a note in the corner: the sample, the time, the mode, the
job, the database, the counts and, for a sample cleaned by MetaCleaner, how many reads were removed as host. The chart of a
batch holds every sample and shows one at a time; its note says that the counts are of all of them together. A click folds
the note, and in a window where it would lie on the chart it starts folded. The chart in the results folder is never
changed; the last 20 copies stay in `work\krona`, and a chart larger than 128 MiB opens as it is.

Comparisons:

- **Compare with kaiju.out…** — this result against another Kaiju output: per read status and taxid, and
  length/score when the other file has a 4th column.
- **Compare samples…** — two samples or more, with or without controls (for example, fish against the water it lived
  in): per taxon shares at a chosen rank (viruses as one row, as in `kaiju2table`), each sample's share and the
  difference in percentage points, sorted into only in the sample, more in the samples (significant or not), similar,
  more in the control (significant or not), only in the control and too few reads, with a fold difference and a
  minimum read count; with at least two samples and two controls also a Welch t-test on log shares with
  Benjamini–Hochberg q-values. Without a control, each sample's share only. «Show: differences only» and a click on a
  heading sort the table; «Save table…» writes every row, whatever is shown. Reads are never subtracted
  ([metacleaner_reads_design.md](metacleaner_reads_design.md)).
  Every comparison is saved as a new folder `MetaPool-comparisons\<date>_<time>_<level>` in the MetaPool folder:
  `report.html` (the samples, the chart, the table), `krona.html` (the **comparative Krona**: the samples'
  taxon trees joined; «By sample» cuts each sector into the samples' colours, «Fold difference» colours it by the
  ratio of the groups; colours readable with colour blindness), the table as TSV and CSV and `comparison.json`.
  «Krona», «Report» and «Open folder» open them.

## Behaviour

- Reading inputs, hashing, the Linux calls, building databases and exports run in background threads; widgets are
  updated only by the main thread through a bounded queue of compact events. Millions of rows are never sent to the
  window.
- Stop cancels the active job in Linux and keeps its verified checkpoints. A Stop during the first hashing prevents
  Kaiju from starting once that step ends.
- When a result cannot be opened, the previous table and export paths are cleared, so one job's data is never tied to
  another job's files. A numeric error names the field; a zero or non-finite E-value is never used to bypass the
  filter.
- Window texts are English keys in `t("…")`; translations live in `gui/locales/` (for new
  labels: English in code, Russian by hand in `locales/ru.py`, then the other languages).
- What the three programs share: `gui/start.py` (how a window starts), `gui/shell.py` (the frame), `gui/smooth.py` (windows, pages and
  dialogs shown whole), `gui/widgets.py` (blocks, tables, hints), `gui/theme.py` and `gui/drawing.py` (colours, styles, pictures). The pages
  for a browser take the same colours from `results/look.py`.

## Checks

- Unit tests drive real Tk widgets and callbacks (`tests/unit/test_gui_*.py`, `test_smooth.py`, `test_tables.py`); `test_theme.py` holds
  the look: words can be read in both themes (contrast 4.5 or more), the start stays in sight in a small window. `scripts/run_unit_tests.sh`
  opens their windows on a desktop of its own (`tests/out_of_sight.py`), so nothing flashes on the screen.
- The window's own client path (`WslJobController` → worker → Kaiju → the verified bundle on Windows) runs on test inputs before a
  release, and pictures are taken of every section and dialog of the three programs in a language, theme and size; a text or a number
  with less room than it needs is an error there.
- Neither replaces a check of the window by hand with the mouse.

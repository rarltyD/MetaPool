"""Generate the MEM lengths/listing patch (MEM v2) from the pinned, untouched source.

Two new modes of the patched kaiju, both MEM only; the ordinary mode is unchanged:

-W  pass 1 (lengths). For every fragment (stock getNextFragment order) print the
    longest local match ending at each query position, from the last position
    down to the first one where the match starts at 0 or 1 (stock early stop of
    greedyExact) or down to min_fragment_length-1. No suffix occurrences.
-Q  pass 2 (listing). -i is a request file, one line per final match:
        R <object> <fragment> <endpoint> <amino-acid match>
    For each, the part walks the match's suffix-array interval in SA order and
    prints the first occurrence of every new taxon ID, stopping like stock
    ids_from_SI once more than max_match_ids (20) IDs were collected.

Protocol rows are documented in patches/kaiju/global-search-mem-lengths-v1.md.

--patchset v2 (global-search-mem-lengths-v2) keeps both modes byte for byte and adds
-Y  with -W, the single pass: after an object's last fragment the part lists its candidates, the
    ends where its longest local length occurs (rows C, then L and Z as in -Q, then X), from the
    interval it already holds. The coordinator keeps the parts that reach the global best, so no
    second pass loads the index again. Rows: patches/kaiju/global-search-mem-lengths-v2.md.
Without --patchset the v1 patch is written, the same bytes as before.
"""
import argparse
import difflib
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool import kaiju_pins  # noqa: E402

SOURCE = ROOT / kaiju_pins.SOURCE
PATCHSET = "global-search-mem-lengths-v1"
PROTOCOL = "kaiju-mem-lengths-v1"
PATCHSET_V2 = "global-search-mem-lengths-v2"
PROTOCOL_V2 = "kaiju-mem-lengths-v2"

LENGTHS = r'''if (kaiju_mem_lengths) {
    // MEM v2 pass 1: local longest match per endpoint, no occurrences. The
    // coordinator takes the maximum over all parts and replays greedyExact.
    output << "O\t" << item->name << "\t" << query_len << "\n";
    unsigned int fragment_no = 0;
    while (Fragment * t = getNextFragment(0)) {
        output << "F\t" << item->name << "\t" << fragment_no << "\t" << t->seq << "\n";
        std::vector<char> seq(t->seq.begin(), t->seq.end());
        translate2numbers((uchar *)seq.data(), (unsigned int)seq.size(), config->astruct);
        output << "M\t" << item->name << "\t" << fragment_no << "\t";
        const int lowest = (int)config->min_fragment_length - 1;
        bool first_value = true;
        for (int j = (int)seq.size()-1; j >= 0 && j >= lowest; --j) {
            IndexType interval[2];
            int i = j;
            InitialSI(config->fmi, seq[i], interval);
            while (i-- > 0) {
                if (UpdateSI(config->fmi, seq[i], interval, NULL) == 0) break;
            }
            i += 1;
            output << (first_value ? "" : ",") << j-i+1;
            first_value = false;
            if (i <= 1) break; // stock early stop: no later endpoint is needed
        }
        output << "\n";
        if (output.tellp() >= 65536) flush_output();
        ++fragment_no;
        delete t;
    }
    output << "U\t" << item->name << "\t0\n"; // terminal protocol marker
    if (output.tellp() >= 65536) flush_output();
    delete item;
    clearFragments();
    continue;
}

'''

LISTING = r'''

// MEM v2 pass 2: occurrences of final matches, first occurrence per taxon ID in
// suffix-array order, stopping like ids_from_SI (more than max_match_ids IDs).
int kaiju_mem_listing_run(Config * config, const std::string & filename, std::ostream * out) {
    std::ifstream requests(filename);
    if (!requests.is_open()) {
        std::cerr << "Could not open MEM listing requests " << filename << std::endl;
        return EXIT_FAILURE;
    }
    std::string line;
    unsigned long line_no = 0;
    while (std::getline(requests, line)) {
        ++line_no;
        if (line.empty()) continue;
        std::vector<std::string> field;
        size_t start = 0, tab;
        while ((tab = line.find('\t', start)) != std::string::npos) {
            field.push_back(line.substr(start, tab - start));
            start = tab + 1;
        }
        field.push_back(line.substr(start));
        if (field.size() != 5 || field[0] != "R" || field[4].empty()) {
            std::cerr << "Malformed MEM listing request at line " << line_no << std::endl;
            return EXIT_FAILURE;
        }
        const std::string & key = field[1] + "\t" + field[2] + "\t" + field[3];
        std::vector<char> seq(field[4].begin(), field[4].end());
        translate2numbers((uchar *)seq.data(), (unsigned int)seq.size(), config->astruct);
        IndexType interval[2];
        int i = (int)seq.size() - 1;
        InitialSI(config->fmi, seq[i], interval);
        bool found = interval[1] > interval[0];
        while (found && i-- > 0) {
            if (UpdateSI(config->fmi, seq[i], interval, NULL) == 0) found = false;
        }
        if (!found) {
            *out << "Z\t" << key << "\t0\tabsent\n";
            continue;
        }
        std::set<uint64_t> ids;
        const char * status = "exhausted";
        for (IndexType rank = interval[0]; rank < interval[1]; ++rank) {
            if (ids.size() > config->max_match_ids) { status = "capped"; break; }
            int iseq;
            IndexType pos;
            get_suffix(config->fmi, config->bwt->s, rank, &iseq, &pos);
            uint64_t id = ULONG_MAX;
            const char * pch = strrchr(config->bwt->s->ids[iseq], '_');
            id = strtoul(pch != NULL ? pch + 1 : config->bwt->s->ids[iseq], NULL, 10);
            if (id == ULONG_MAX) continue; // stock skips unparsable names
            if (ids.insert(id).second) {
                *out << "L\t" << key << "\t" << config->bwt->s->seqTermOrder[iseq] << "\t" << pos
                     << "\t" << id << "\t" << (uint64_t)(interval[1] - interval[0]) << "\n";
            }
        }
        *out << "Z\t" << key << "\t" << ids.size() << "\t" << status << "\n";
    }
    return EXIT_SUCCESS;
}
'''

# v2: the same pass 1 rows; with -Y also the candidates of the object, listed after its last fragment.
LENGTHS_V2 = r'''if (kaiju_mem_lengths) {
    // MEM v2 pass 1: local longest match per endpoint, no occurrences. The
    // coordinator takes the maximum over all parts and replays greedyExact.
    // -Y (single pass, v2): the ends of this object's longest local length keep the
    // suffix-array interval they already have; after the last fragment each is listed
    // (rows C, L, Z) and X closes the list. The global best is the largest of the parts'
    // longest lengths, so the parts that reach it list every final match.
    output << "O\t" << item->name << "\t" << query_len << "\n";
    unsigned int fragment_no = 0;
    unsigned int local_best = 0;
    std::vector<KaijuMemCandidate> candidates;
    while (Fragment * t = getNextFragment(0)) {
        output << "F\t" << item->name << "\t" << fragment_no << "\t" << t->seq << "\n";
        std::vector<char> seq(t->seq.begin(), t->seq.end());
        translate2numbers((uchar *)seq.data(), (unsigned int)seq.size(), config->astruct);
        output << "M\t" << item->name << "\t" << fragment_no << "\t";
        const int lowest = (int)config->min_fragment_length - 1;
        bool first_value = true;
        for (int j = (int)seq.size()-1; j >= 0 && j >= lowest; --j) {
            IndexType interval[2];
            int i = j;
            InitialSI(config->fmi, seq[i], interval);
            while (i-- > 0) {
                if (UpdateSI(config->fmi, seq[i], interval, NULL) == 0) break;
            }
            i += 1;
            output << (first_value ? "" : ",") << j-i+1;
            first_value = false;
            if (kaiju_mem_candidates) {
                const unsigned int length = (unsigned int)(j-i+1);
                if (length > local_best) { local_best = length; candidates.clear(); }
                if (length == local_best && length >= config->min_fragment_length)
                    candidates.push_back(KaijuMemCandidate{fragment_no, j, interval[0], interval[1]});
            }
            if (i <= 1) break; // stock early stop: no later endpoint is needed
        }
        output << "\n";
        if (output.tellp() >= 65536) flush_output();
        ++fragment_no;
        delete t;
    }
    if (kaiju_mem_candidates) {
        // the same word at several ends has one interval: it is walked once (a repeat in a long read)
        std::map<std::pair<IndexType, IndexType>, KaijuMemListing> walked;
        for (const KaijuMemCandidate & c : candidates) {
            const std::string key = item->name + "\t" + std::to_string(c.fragment) + "\t" + std::to_string(c.end);
            const IndexType interval[2] = {c.begin, c.stop};
            output << "C\t" << key << "\t" << local_best << "\t" << (uint64_t)(c.stop - c.begin) << "\n";
            auto found = walked.find(std::make_pair(c.begin, c.stop));
            if (found == walked.end())
                found = walked.emplace(std::make_pair(c.begin, c.stop), kaiju_mem_walk(config, interval)).first;
            kaiju_mem_write(output, key, found->second, (uint64_t)(c.stop - c.begin));
            if (output.tellp() >= 65536) flush_output();
        }
        output << "X\t" << item->name << "\t" << local_best << "\t" << candidates.size() << "\n";
    }
    output << "U\t" << item->name << "\t0\n"; // terminal protocol marker
    if (output.tellp() >= 65536) flush_output();
    delete item;
    clearFragments();
    continue;
}

'''

LISTING_V2 = r'''

// MEM v2: the first occurrence of each new taxon ID of one suffix-array interval, in
// suffix-array order, stopping like ids_from_SI once more than max_match_ids (20) IDs
// were collected; rows L, then Z. Pass 2 (-Q) and the single pass (-W -Y) share it.
static KaijuMemListing kaiju_mem_walk(Config * config, const IndexType interval[2]) {
    KaijuMemListing listing;
    std::set<uint64_t> ids;
    for (IndexType rank = interval[0]; rank < interval[1]; ++rank) {
        if (ids.size() > config->max_match_ids) { listing.status = "capped"; break; }
        int iseq;
        IndexType pos;
        get_suffix(config->fmi, config->bwt->s, rank, &iseq, &pos);
        uint64_t id = ULONG_MAX;
        const char * pch = strrchr(config->bwt->s->ids[iseq], '_');
        id = strtoul(pch != NULL ? pch + 1 : config->bwt->s->ids[iseq], NULL, 10);
        if (id == ULONG_MAX) continue; // stock skips unparsable names
        if (ids.insert(id).second) {
            std::ostringstream row;
            row << "\t" << config->bwt->s->seqTermOrder[iseq] << "\t" << pos << "\t" << id;
            listing.rows.push_back(row.str());
        }
    }
    return listing;
}

static void kaiju_mem_write(std::ostream & out, const std::string & key, const KaijuMemListing & listing, uint64_t width) {
    for (const std::string & row : listing.rows) out << "L\t" << key << row << "\t" << width << "\n";
    out << "Z\t" << key << "\t" << listing.rows.size() << "\t" << listing.status << "\n";
}

static void kaiju_mem_list(Config * config, std::ostream & out, const std::string & key, const IndexType interval[2]) {
    kaiju_mem_write(out, key, kaiju_mem_walk(config, interval), (uint64_t)(interval[1] - interval[0]));
}

// MEM v2 pass 2: occurrences of final matches, first occurrence per taxon ID in
// suffix-array order, stopping like ids_from_SI (more than max_match_ids IDs).
int kaiju_mem_listing_run(Config * config, const std::string & filename, std::ostream * out) {
    std::ifstream requests(filename);
    if (!requests.is_open()) {
        std::cerr << "Could not open MEM listing requests " << filename << std::endl;
        return EXIT_FAILURE;
    }
    std::string line;
    unsigned long line_no = 0;
    while (std::getline(requests, line)) {
        ++line_no;
        if (line.empty()) continue;
        std::vector<std::string> field;
        size_t start = 0, tab;
        while ((tab = line.find('\t', start)) != std::string::npos) {
            field.push_back(line.substr(start, tab - start));
            start = tab + 1;
        }
        field.push_back(line.substr(start));
        if (field.size() != 5 || field[0] != "R" || field[4].empty()) {
            std::cerr << "Malformed MEM listing request at line " << line_no << std::endl;
            return EXIT_FAILURE;
        }
        const std::string & key = field[1] + "\t" + field[2] + "\t" + field[3];
        std::vector<char> seq(field[4].begin(), field[4].end());
        translate2numbers((uchar *)seq.data(), (unsigned int)seq.size(), config->astruct);
        IndexType interval[2];
        int i = (int)seq.size() - 1;
        InitialSI(config->fmi, seq[i], interval);
        bool found = interval[1] > interval[0];
        while (found && i-- > 0) {
            if (UpdateSI(config->fmi, seq[i], interval, NULL) == 0) found = false;
        }
        if (!found) {
            *out << "Z\t" << key << "\t0\tabsent\n";
            continue;
        }
        kaiju_mem_list(config, *out, key, interval);
    }
    if (requests.bad()) {
        std::cerr << "Could not read MEM listing requests " << filename << std::endl;
        return EXIT_FAILURE;
    }
    return EXIT_SUCCESS;
}
'''


def generate(version: str = "v1"):
    if version == "v2":
        return generate_v2()
    files = {}
    changes = []

    def edit(name, replacements, append=""):
        original = (SOURCE / name).read_bytes().replace(b"\r\n", b"\n").decode()
        if not original.endswith("\n"):
            raise ValueError(name + " must end with a newline")
        patched = original
        for before, after in replacements:
            if patched.count(before) != 1:
                raise ValueError(f"Expected one anchor in {name}: {before[:60]}")
            patched = patched.replace(before, after)
        patched += append
        files[name] = dict(base_sha256=hashlib.sha256(original.encode()).hexdigest(),
                           patched_sha256=hashlib.sha256(patched.encode()).hexdigest())
        changes.extend(difflib.unified_diff(original.splitlines(True), patched.splitlines(True),
                                           fromfile="a/" + name, tofile="b/" + name))

    edit("src/ConsumerThread.cpp", [
        ('#include "ConsumerThread.hpp"',
         '#include "ConsumerThread.hpp"\n#include <fstream>\n\n'
         'extern bool kaiju_mem_lengths; // immutable after CLI parsing, before workers start'),
        ('\t\tread_count++;', '\t\tif (kaiju_mem_lengths && output.tellp() >= 65536) flush_output();\n\t\tread_count++;'),
        ("\t\tif(config->mode == MEM) {\n\t\t\tlca = classify_length();",
         LENGTHS + "\t\tif(config->mode == MEM) {\n\t\t\tlca = classify_length();"),
    ], append=LISTING)

    edit("src/kaiju.cpp", [
        ('"a:hdpxXvn:m:e:E:l:t:f:i:j:s:z:o:"', '"a:hdpxXWQvn:m:e:E:l:t:f:i:j:s:z:o:"'),
        ("void usage(char *progname);",
         "void usage(char *progname);\n\n"
         "bool kaiju_mem_lengths = false; // MEM v2 pass 1, immutable after CLI parsing\n"
         "bool kaiju_mem_listing = false; // MEM v2 pass 2\n"
         "int kaiju_mem_listing_run(Config * config, const std::string & filename, std::ostream * out);"),
        ("\t\t\tcase 'v':",
         "\t\t\tcase 'W':\n\t\t\t\tkaiju_mem_lengths = true; break;\n"
         "\t\t\tcase 'Q':\n\t\t\t\tkaiju_mem_listing = true; break;\n\t\t\tcase 'v':"),
        ("\tif(verbose) {\n\t\tstd::cerr << \"Parameters: ",
         "\tif((kaiju_mem_lengths || kaiju_mem_listing) && config->mode != MEM) { error(\"-W and -Q require MEM mode.\"); usage(argv[0]); }\n"
         "\tif(kaiju_mem_lengths && kaiju_mem_listing) { error(\"-W and -Q cannot be combined.\"); usage(argv[0]); }\n"
         "\tif(kaiju_mem_listing && paired) { error(\"-Q reads one request file, not paired input.\"); usage(argv[0]); }\n\n"
         "\tif(verbose) {\n\t\tstd::cerr << \"Parameters: "),
        ("\tProducerConsumerQueue<ReadItem*>* myWorkQueue",
         "\tif(kaiju_mem_listing) {\n"
         "\t\tconst int code = kaiju_mem_listing_run(config, in1_filename, config->out_stream);\n"
         "\t\tconfig->out_stream->flush();\n"
         "\t\tif(output_filename.length() > 0) { ((std::ofstream*)config->out_stream)->close(); }\n"
         "\t\treturn code;\n\t}\n\n"
         "\tProducerConsumerQueue<ReadItem*>* myWorkQueue"),
        ('\tfprintf(stderr, "   -v            Enable verbose output\\n");',
         '\tfprintf(stderr, "   -W            MEM v2 pass 1: local match lengths per endpoint (not classifications)\\n");\n'
         '\tfprintf(stderr, "   -Q            MEM v2 pass 2: -i is a request file; list first occurrence per taxon\\n");\n'
         '\tfprintf(stderr, "   -v            Enable verbose output\\n");'),
    ])
    patch = "".join(changes).encode()
    directory = ROOT / "patches/kaiju"
    (directory / (PATCHSET + ".patch")).write_bytes(patch)
    metadata = dict(schema_version=1, patchset=PATCHSET,
                    upstream_commit=kaiju_pins.COMMIT,
                    patch_sha256=hashlib.sha256(patch).hexdigest(), source_files=files,
                    protocol=PROTOCOL, status="experimental",
                    ordinary_mode_preserved=True, equivalence_certified=False,
                    output_chunk_threshold_bytes=65536, complete_lines_only=True,
                    thread_chunks_may_interleave=True)
    (directory / (PATCHSET + ".json")).write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(PATCHSET, metadata["patch_sha256"])


def _edit(files: dict, changes: list, name: str, replacements, append: str = "") -> None:
    original = (SOURCE / name).read_bytes().replace(b"\r\n", b"\n").decode()
    if not original.endswith("\n"):
        raise ValueError(name + " must end with a newline")
    patched = original
    for before, after in replacements:
        if patched.count(before) != 1:
            raise ValueError(f"Expected one anchor in {name}: {before[:60]}")
        patched = patched.replace(before, after)
    patched += append
    files[name] = dict(base_sha256=hashlib.sha256(original.encode()).hexdigest(),
                       patched_sha256=hashlib.sha256(patched.encode()).hexdigest())
    changes.extend(difflib.unified_diff(original.splitlines(True), patched.splitlines(True),
                                        fromfile="a/" + name, tofile="b/" + name))


def generate_v2():
    """global-search-mem-lengths-v2: v1's -W and -Q rows unchanged, -Y for the single pass, and a
    failed write of the -W or -Q output is an error (exit 1) instead of a short file with exit 0."""
    files, changes = {}, []
    _edit(files, changes, "src/ConsumerThread.cpp", [
        ('#include "ConsumerThread.hpp"',
         '#include "ConsumerThread.hpp"\n#include <fstream>\n#include <map>\n#include <set>\n#include <sstream>\n\n'
         'extern bool kaiju_mem_lengths; // immutable after CLI parsing, before workers start\n'
         'extern bool kaiju_mem_candidates; // -Y, the single pass (v2); immutable after CLI parsing\n'
         'struct KaijuMemCandidate { unsigned int fragment; int end; IndexType begin, stop; };\n'
         '// one interval\'s listing: the "\\t<protein>\\t<position>\\t<taxid>" of each L row, and the Z status\n'
         'struct KaijuMemListing { std::vector<std::string> rows; const char * status = "exhausted"; };\n'
         'static KaijuMemListing kaiju_mem_walk(Config * config, const IndexType interval[2]);\n'
         'static void kaiju_mem_write(std::ostream & out, const std::string & key, const KaijuMemListing & listing,\n'
         '                            uint64_t width);\n'
         'static void kaiju_mem_list(Config * config, std::ostream & out, const std::string & key,\n'
         '                           const IndexType interval[2]);'),
        ('\t\tread_count++;', '\t\tif (kaiju_mem_lengths && output.tellp() >= 65536) flush_output();\n\t\tread_count++;'),
        ("\t\tif(config->mode == MEM) {\n\t\t\tlca = classify_length();",
         LENGTHS_V2 + "\t\tif(config->mode == MEM) {\n\t\t\tlca = classify_length();"),
    ], append=LISTING_V2)
    stream = "((std::ofstream*)config->out_stream)"
    _edit(files, changes, "src/kaiju.cpp", [
        ('"a:hdpxXvn:m:e:E:l:t:f:i:j:s:z:o:"', '"a:hdpxXWQYvn:m:e:E:l:t:f:i:j:s:z:o:"'),
        ("void usage(char *progname);",
         "void usage(char *progname);\n\n"
         "bool kaiju_mem_lengths = false; // MEM v2 pass 1, immutable after CLI parsing\n"
         "bool kaiju_mem_listing = false; // MEM v2 pass 2\n"
         "bool kaiju_mem_candidates = false; // -Y with -W: the single pass (v2)\n"
         "int kaiju_mem_listing_run(Config * config, const std::string & filename, std::ostream * out);"),
        ("\t\t\tcase 'v':",
         "\t\t\tcase 'W':\n\t\t\t\tkaiju_mem_lengths = true; break;\n"
         "\t\t\tcase 'Q':\n\t\t\t\tkaiju_mem_listing = true; break;\n"
         "\t\t\tcase 'Y':\n\t\t\t\tkaiju_mem_candidates = true; break;\n\t\t\tcase 'v':"),
        ("\tif(verbose) {\n\t\tstd::cerr << \"Parameters: ",
         "\tif((kaiju_mem_lengths || kaiju_mem_listing) && config->mode != MEM) { error(\"-W and -Q require MEM mode.\"); usage(argv[0]); }\n"
         "\tif(kaiju_mem_lengths && kaiju_mem_listing) { error(\"-W and -Q cannot be combined.\"); usage(argv[0]); }\n"
         "\tif(kaiju_mem_listing && paired) { error(\"-Q reads one request file, not paired input.\"); usage(argv[0]); }\n"
         "\tif(kaiju_mem_candidates && !kaiju_mem_lengths) { error(\"-Y requires -W.\"); usage(argv[0]); }\n\n"
         "\tif(verbose) {\n\t\tstd::cerr << \"Parameters: "),
        ("\tProducerConsumerQueue<ReadItem*>* myWorkQueue",
         "\tif(kaiju_mem_listing) {\n"
         "\t\tint code = kaiju_mem_listing_run(config, in1_filename, config->out_stream);\n"
         "\t\tconfig->out_stream->flush();\n"
         "\t\tif(!*config->out_stream) { error(\"Could not write the MEM v2 listing.\"); code = EXIT_FAILURE; }\n"
         f"\t\tif(output_filename.length() > 0) {{ {stream}->close(); if({stream}->fail()) {{ error(\"Could not close the MEM v2 listing.\"); code = EXIT_FAILURE; }} }}\n"
         "\t\treturn code;\n\t}\n\n"
         "\tProducerConsumerQueue<ReadItem*>* myWorkQueue"),
        (f"\tconfig->out_stream->flush();\n\tif(output_filename.length()>0) {{\n\t\t{stream}->close();\n",
         "\tconfig->out_stream->flush();\n"
         "\tif(kaiju_mem_lengths && !*config->out_stream) { error(\"Could not write the MEM v2 output.\"); exit(EXIT_FAILURE); }\n"
         f"\tif(output_filename.length()>0) {{\n\t\t{stream}->close();\n"
         f"\t\tif(kaiju_mem_lengths && {stream}->fail()) {{ error(\"Could not close the MEM v2 output.\"); exit(EXIT_FAILURE); }}\n"),
        ('\tfprintf(stderr, "   -v            Enable verbose output\\n");',
         '\tfprintf(stderr, "   -W            MEM v2 pass 1: local match lengths per endpoint (not classifications)\\n");\n'
         '\tfprintf(stderr, "   -Q            MEM v2 pass 2: -i is a request file; list first occurrence per taxon\\n");\n'
         '\tfprintf(stderr, "   -Y            With -W: also list the ends of each object\'s longest local match (single pass)\\n");\n'
         '\tfprintf(stderr, "   -v            Enable verbose output\\n");'),
    ])
    patch = "".join(changes).encode()
    directory = ROOT / "patches/kaiju"
    (directory / (PATCHSET_V2 + ".patch")).write_bytes(patch)
    metadata = dict(schema_version=1, patchset=PATCHSET_V2,
                    upstream_commit=kaiju_pins.COMMIT,
                    patch_sha256=hashlib.sha256(patch).hexdigest(), source_files=files,
                    protocol=PROTOCOL_V2, status="experimental",
                    ordinary_mode_preserved=True, equivalence_certified=False,
                    output_chunk_threshold_bytes=65536, complete_lines_only=True,
                    thread_chunks_may_interleave=True)
    (directory / (PATCHSET_V2 + ".json")).write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(PATCHSET_V2, metadata["patch_sha256"])


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--patchset", choices=("v1", "v2"), default="v1")
    generate(cli.parse_args().patchset)

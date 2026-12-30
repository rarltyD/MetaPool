// mpmem — MetaPool MEM v2 coordinator (see docs/mem_v2_design.md).
//
// Reproduces stock Kaiju 1.10.3 MEM (classify_length, greedyExact,
// ids_from_SI, lca_from_ids) from the answers of database parts produced by
// the global-search-mem-lengths-v1 patch:
//
//   pack     part protein FASTA -> .seq (residues), .off (offsets), .ord (global ordinals)
//            (jobs also read the 13-bit .r13 of packed proteins v2, results/residue_codec.py)
//   fold     pass 1 stream of one part (-W) + previous state -> state (max lengths)
//   decide   state -> decisions + pass 2 request file (same for every part)
//   collect  pass 2 output of one part (-Q) + previous listing -> listing
//            (merged in suffix order, first occurrence per taxon, at most 21)
//   answer   decisions + listing + nodes.dmp -> Kaiju-like result TSV
//   accfilter rows of prot.accession2taxid(.FULL) for given accessions (database building)
//   single-fold, single-decide (v5): the single pass of the global-search-mem-lengths-v2
//            patch (kaiju -W -Y): pass 1 also lists each part's longest local matches, so the
//            listing is merged while folding and pass 2 is not needed (see the section below)
//
// All intermediate files are streams in object order; memory stays bounded by
// the out-of-order window of Kaiju's worker threads.
//
// Copyright 2026 MetaPool authors. GPL-3.0-or-later (same as Kaiju).
#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <fstream>
#include <iostream>
#include <map>
#include <memory>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <unordered_map>
#include <unordered_set>
#include <vector>

static const char * PROTOCOL = "metapool-mem-v2-coordinator-1";
// v5: the header of a single-pass fold state, so it is never read as a two-pass one (or back)
static const char * SINGLE_PROTOCOL = "metapool-mem-single-pass-1";
static const size_t MAX_MATCH_IDS = 20;  // Kaiju Config::max_match_ids (set may reach 21)

[[noreturn]] static void fail(const std::string & message) {
    std::cerr << "mpmem: " << message << std::endl;
    std::exit(1);
}

// ---------- binary stream helpers (LEB128 varints) ----------
// A full disk must fail the command, never leave a cut file behind exit 0: every output stream is flushed and checked.
static void finish(std::ofstream & stream, const char * what) {
    stream.flush();
    if (!stream) fail(std::string("write error: ") + what);
    stream.close();
    if (stream.fail()) fail(std::string("close error: ") + what);
}

struct Writer {
    std::ofstream out;
    explicit Writer(const std::string & path, const char * header = PROTOCOL) : out(path, std::ios::binary | std::ios::trunc) {
        if (!out) fail("cannot write " + path);
        out.write(header, (std::streamsize)std::strlen(header));
        out.put('\n');
    }
    void u(uint64_t v) {
        while (v >= 0x80) { out.put((char)(v | 0x80)); v >>= 7; }
        out.put((char)v);
    }
    void s(const std::string & v) { u(v.size()); out.write(v.data(), (std::streamsize)v.size()); }
    void close() { finish(out, "state, decisions or listing"); }
};

struct Reader {
    std::ifstream in;
    std::string path;
    explicit Reader(const std::string & p, const char * expected = PROTOCOL) : in(p, std::ios::binary), path(p) {
        if (!in) fail("cannot read " + p);
        std::string header;
        std::getline(in, header);
        if (header != expected) fail("not a " + std::string(expected) + " file: " + p);
    }
    bool more() {
        if (in.peek() != std::char_traits<char>::eof()) return true;
        // v7: a read error between two records is not the end of the file
        if (in.bad() || !in.eof()) fail("cannot read all of " + path);
        return false;
    }
    uint64_t u() {
        uint64_t v = 0; int shift = 0;
        while (true) {
            int c = in.get();
            if (c == EOF) fail("truncated file " + path);
            v |= (uint64_t)(c & 0x7f) << shift;
            if (!(c & 0x80)) return v;
            shift += 7;
            if (shift > 63) fail("bad varint in " + path);
        }
    }
    std::string s() {
        uint64_t n = u();
        std::string v(n, '\0');
        if (n && !in.read(&v[0], (std::streamsize)n)) fail("truncated file " + path);
        return v;
    }
};

static std::vector<std::string> split(const std::string & line, char sep = '\t') {
    std::vector<std::string> fields;
    size_t start = 0, pos;
    while ((pos = line.find(sep, start)) != std::string::npos) {
        fields.push_back(line.substr(start, pos - start));
        start = pos + 1;
    }
    fields.push_back(line.substr(start));
    return fields;
}

static uint64_t number(const std::string & text, const char * what) {
    if (text.empty() || text.find_first_not_of("0123456789") != std::string::npos) fail(std::string("bad ") + what + ": " + text);
    return std::stoull(text);
}

// v7: a number kept in 32 bits (a length, a fragment, an end) must fit in them.
static uint32_t number32(const std::string & text, const char * what) {
    const uint64_t value = number(text, what);
    if (value > UINT32_MAX) fail(std::string("bad ") + what + ": " + text);
    return (uint32_t)value;
}

// The end of a text input: the last getline met the end of the file, not a read error (v7).
static void read_whole(const std::istream & in, const std::string & what) {
    if (in.bad() || !in.eof()) fail("cannot read all of " + what);
}

// Object names are MetaPool canonical IDs (mp000000000123) or test names (r123):
// the trailing digits are the object ordinal, in input order.
static uint64_t ordinal_of(const std::string & name) {
    size_t i = name.size();
    while (i > 0 && name[i - 1] >= '0' && name[i - 1] <= '9') --i;
    if (i == name.size()) fail("object name without ordinal: " + name);
    return number(name.substr(i), "object ordinal");
}

struct Args {
    std::map<std::string, std::string> values;
    Args(int argc, char ** argv, int start) {
        for (int i = start; i < argc; i += 2) {
            std::string key = argv[i];
            if (key.rfind("--", 0) != 0 || i + 1 >= argc) fail("expected --option value pairs");
            values[key.substr(2)] = argv[i + 1];
        }
    }
    std::string get(const std::string & key) const {
        auto it = values.find(key);
        if (it == values.end()) fail("missing --" + key);
        return it->second;
    }
    std::string opt(const std::string & key, const std::string & fallback = "") const {
        auto it = values.find(key);
        return it == values.end() ? fallback : it->second;
    }
};

// The job's number of objects, when the caller gives it (--objects; decide and answer since v7): a file cut after a
// whole object would pass for one with fewer of them.
static void require_objects(const Args & a, uint64_t found, const char * what) {
    if (!a.opt("objects").empty() && found != number(a.get("objects"), "object count"))
        fail(std::string(what) + " holds " + std::to_string(found) + " objects, the input " + a.get("objects"));
}

// ---------- object state ----------
struct Object {
    uint64_t ordinal = 0;
    std::string name;
    std::vector<std::string> fragments;
    std::vector<std::vector<uint32_t>> lengths;  // index k -> endpoint len-1-k
    bool has_o = false, done = false;
};

static void write_object(Writer & w, const Object & o) {
    w.u(o.ordinal); w.s(o.name); w.u(o.fragments.size());
    for (size_t f = 0; f < o.fragments.size(); ++f) {
        w.s(o.fragments[f]); w.u(o.lengths[f].size());
        for (uint32_t v : o.lengths[f]) w.u(v);
    }
}

static Object read_object(Reader & r) {
    Object o;
    o.ordinal = r.u(); o.name = r.s();
    uint64_t n = r.u();
    o.fragments.resize(n); o.lengths.resize(n);
    for (uint64_t f = 0; f < n; ++f) {
        o.fragments[f] = r.s();
        uint64_t m = r.u();
        o.lengths[f].resize(m);
        for (uint64_t k = 0; k < m; ++k) o.lengths[f][k] = (uint32_t)r.u();
    }
    o.done = true;
    return o;
}

// fold: one part's pass 1 rows (any thread interleaving) into the running state.
static int cmd_fold(const Args & a) {
    std::istream * in = &std::cin;
    std::ifstream file;
    if (a.opt("pass1", "-") != "-") { file.open(a.get("pass1")); if (!file) fail("cannot read pass 1"); in = &file; }
    std::unique_ptr<Reader> previous;
    if (!a.opt("state").empty()) previous.reset(new Reader(a.get("state")));
    Writer out(a.get("out"));
    uint64_t expected = std::stoull(a.opt("first", "1"));
    std::map<uint64_t, Object> pending;
    uint64_t written = 0, max_pending = 0;
    auto emit_ready = [&]() {
        while (!pending.empty() && pending.begin()->first == expected && pending.begin()->second.done) {
            Object & o = pending.begin()->second;
            if (previous) {
                if (!previous->more()) fail("state has fewer objects than this part");
                Object p = read_object(*previous);
                if (p.ordinal != o.ordinal || p.name != o.name || p.fragments != o.fragments)
                    fail("parts disagree on object or fragments: " + o.name);
                for (size_t f = 0; f < o.fragments.size(); ++f) {
                    // Global stop is the earliest local stop: keep the shorter list.
                    size_t n = std::min(o.lengths[f].size(), p.lengths[f].size());
                    o.lengths[f].resize(n);
                    for (size_t k = 0; k < n; ++k) o.lengths[f][k] = std::max(o.lengths[f][k], p.lengths[f][k]);
                }
            }
            write_object(out, o);
            ++written; ++expected;
            pending.erase(pending.begin());
        }
    };
    std::string line;
    while (std::getline(*in, line)) {
        if (line.empty()) continue;
        std::vector<std::string> f = split(line);
        if (f.size() < 3) fail("short pass 1 row: " + line);
        uint64_t ord = ordinal_of(f[1]);
        if (ord < expected) fail("object repeated or out of range: " + f[1]);
        Object & o = pending[ord];
        if (o.done) fail("rows after terminal marker: " + f[1]);
        o.ordinal = ord; o.name = f[1];
        if (f[0] == "O") {
            if (o.has_o) fail("repeated O row: " + f[1]);
            o.has_o = true;
        } else if (f[0] == "F") {
            if (f.size() != 4 || number(f[2], "fragment") != o.fragments.size()) fail("bad F row: " + line);
            o.fragments.push_back(f[3]);
            o.lengths.emplace_back();
        } else if (f[0] == "M") {
            if (f.size() != 4) fail("bad M row: " + line);
            uint64_t fragment = number(f[2], "fragment");
            if (fragment >= o.fragments.size()) fail("M before F: " + line);
            if (!f[3].empty()) for (const std::string & v : split(f[3], ',')) o.lengths[fragment].push_back(number32(v, "length"));
        } else if (f[0] == "U") {
            o.done = true;  // objects without fragments carry only U
        } else {
            fail("unknown pass 1 row: " + line);
        }
        max_pending = std::max<uint64_t>(max_pending, pending.size());
        if (o.done) emit_ready();
    }
    read_whole(*in, "pass 1");
    if (!pending.empty()) fail("pass 1 ended with incomplete or missing objects near " + std::to_string(expected));
    if (previous && previous->more()) fail("state has more objects than this part");
    // v5: a pass 1 cut after a whole object would pass the checks above on the first part
    require_objects(a, written, "pass 1");
    out.close();
    std::cerr << "fold: objects " << written << ", largest reorder window " << max_pending << std::endl;
    return 0;
}

// Stock classify_length/greedyExact on the global (max) lengths: the best length and the
// final matches (fragment, end) in fragment order, ends increasing within a fragment.
using Key2 = std::pair<uint32_t, uint32_t>;
static std::pair<uint32_t, std::vector<Key2>> replay(const Object & o, uint32_t min_length) {
    uint32_t best = 0;
    std::vector<Key2> chosen;
    for (uint32_t f = 0; f < o.fragments.size(); ++f) {
        const std::string & seq = o.fragments[f];
        if (seq.size() < best) break;  // getNextFragment(best)
        uint32_t L = std::max(min_length, best);
        std::vector<uint32_t> local;
        const std::vector<uint32_t> & values = o.lengths[f];
        for (int64_t j = (int64_t)seq.size() - 1; j >= (int64_t)L - 1; --j) {
            size_t k = seq.size() - 1 - (size_t)j;
            if (k >= values.size()) fail("missing global endpoint for " + o.name);
            uint32_t l = values[k];
            int64_t i = j - (int64_t)l + 1;
            if (l >= L) {
                if (l > L) { local.clear(); L = l; }
                local.push_back((uint32_t)j);
            }
            if (i <= 1) break;
        }
        if (local.empty()) continue;
        if (L > best) { best = L; chosen.clear(); }
        std::sort(local.begin(), local.end());
        for (uint32_t j : local) chosen.emplace_back(f, j);
    }
    return {best, chosen};
}

// decide: stock classify_length/greedyExact on the global (max) lengths.
static int cmd_decide(const Args & a) {
    Reader state(a.get("state"));
    Writer decisions(a.get("decisions"));
    std::ofstream requests(a.get("requests"));
    if (!requests) fail("cannot write requests");
    const uint32_t min_length = (uint32_t)std::stoul(a.opt("min-length", "11"));
    uint64_t objects = 0, matches = 0;
    while (state.more()) {
        Object o = read_object(state);
        auto [best, chosen] = replay(o, min_length);
        decisions.u(o.ordinal); decisions.s(o.name); decisions.u(best); decisions.u(chosen.size());
        for (auto & c : chosen) {
            decisions.u(c.first); decisions.u(c.second);
            requests << "R\t" << o.name << "\t" << c.first << "\t" << c.second << "\t"
                     << o.fragments[c.first].substr(c.second - best + 1, best) << "\n";
        }
        ++objects; matches += chosen.size();
    }
    require_objects(a, objects, "the state");
    decisions.close();
    finish(requests, "requests");
    std::cerr << "decide: objects " << objects << ", final matches " << matches << std::endl;
    return 0;
}

// Packed residues (plain .seq or 13-bit .r13), shared with the other coordinator:
// native/common/packed_residues.hpp (the build copies it next to this file).
#include "packed_residues.hpp"

// ---------- packed part proteins ----------
struct Pack {
    Residues residues;
    const uint64_t * off = nullptr; size_t records = 0;
    const uint64_t * ord = nullptr;
    const uint64_t * tax = nullptr;  // v5: every listed taxon is checked against its protein's
    size_t seq_size = 0, off_size = 0, ord_size = 0, tax_size = 0;
    static const void * map(const std::string & path, size_t & size) {
        int fd = open(path.c_str(), O_RDONLY);
        if (fd < 0) fail("cannot open " + path);
        struct stat st;
        if (fstat(fd, &st)) { close(fd); fail("cannot read the size of " + path); }
        size = (size_t)st.st_size;
        const void * data = size ? mmap(nullptr, size, PROT_READ, MAP_SHARED, fd, 0) : nullptr;
        close(fd);
        if (size && data == MAP_FAILED) fail("cannot map " + path);
        return data;
    }
    explicit Pack(const std::string & prefix) {
        residues.data = (const unsigned char *)map(residue_path(prefix, residues.packed), seq_size);
        off = (const uint64_t *)map(prefix + ".off", off_size);
        ord = (const uint64_t *)map(prefix + ".ord", ord_size);
        tax = (const uint64_t *)map(prefix + ".tax", tax_size);
        if (off_size < 8 || off_size % 8) fail("inconsistent pack " + prefix);
        records = off_size / 8 - 1;
        residues.letters = off[records];
        if (ord_size != records * 8 || tax_size != records * 8 || !residue_size_ok(residues, seq_size))
            fail("inconsistent pack " + prefix);
    }
    void files(PackReads & reads) const {
        reads.file(residues.data, seq_size); reads.file(off, off_size);
        reads.file(ord, ord_size); reads.file(tax, tax_size);
    }
    // Kaiju's taxon of a listed occurrence (the number after the protein name's last '_') is the pack's
    uint64_t taxid(uint64_t local) const {
        if (local >= records) fail("local ordinal out of range");
        return tax[local];
    }
    Tail tail(uint64_t local, uint64_t pos) const {
        if (local >= records) fail("local ordinal out of range");
        const uint64_t start = off[local], end = off[local + 1];
        // v7: a damaged offset is refused before anything is read by it
        if (start > end || end > residues.letters) fail("damaged pack offsets");
        if (pos > end - start) fail("position out of range");
        return Tail{residues, start + pos, end - start - pos};
    }
};

// pack: protein FASTA of one part -> .seq/.off/.ord. Global ordinals come from
// the ledger (records.jsonl, interleaved parts) or from --base (contiguous parts).
static int cmd_pack(const Args & a) {
    std::ifstream fasta(a.get("fasta"));
    if (!fasta) fail("cannot read FASTA");
    std::vector<uint64_t> ordinals;
    if (!a.opt("ledger").empty()) {
        std::ifstream ledger(a.get("ledger"));
        const std::string part = "\"part_id\": \"" + a.get("part") + "\"";
        std::string line;
        while (std::getline(ledger, line)) {
            if (line.find(part) == std::string::npos) continue;
            size_t p = line.find("\"ordinal\": ");
            if (p == std::string::npos) fail("ledger row without ordinal");
            ordinals.push_back(std::stoull(line.substr(p + 11)));
        }
        read_whole(ledger, "the ledger");
    }
    const std::string prefix = a.get("out");
    std::ofstream seq(prefix + ".seq", std::ios::binary), off(prefix + ".off", std::ios::binary),
        ord(prefix + ".ord", std::ios::binary);
    uint64_t total = 0, record = 0, base = std::stoull(a.opt("base", "1"));
    std::string line;
    bool open_record = false;
    auto start_record = [&]() {
        off.write((const char *)&total, 8);
        uint64_t global = ordinals.empty() ? base + record : (record < ordinals.size() ? ordinals[record] : 0);
        if (!global) fail("ledger has fewer records than FASTA");
        ord.write((const char *)&global, 8);
        ++record;
    };
    while (std::getline(fasta, line)) {
        if (!line.empty() && line[0] == '>') { start_record(); open_record = true; continue; }
        if (!open_record) continue;
        for (char c : line) if (c != '\r' && c != ' ') { seq.put(c); ++total; }
    }
    read_whole(fasta, "the FASTA");
    off.write((const char *)&total, 8);
    if (!ordinals.empty() && ordinals.size() != record) fail("ledger and FASTA record counts differ");
    finish(seq, "pack sequences");
    finish(off, "pack offsets");
    finish(ord, "pack ordinals");
    std::cerr << "pack: records " << record << ", residues " << total << std::endl;
    return 0;
}

// ---------- listings ----------
struct Entry { uint64_t global, taxid, local, pos; uint32_t part; };

struct Place { uint32_t part; uint64_t local, pos; };

struct Listing {
    std::vector<Pack> packs;
    PackReads reads;  // v6: page by page when the packs do not fit in memory
    void open(const Args & a) {
        for (const std::string & prefix : split(a.get("packs"), ',')) packs.emplace_back(prefix);
        for (const Pack & pack : packs) pack.files(reads);
        reads.begin(PackReads::mode_of(a.opt("pack-reads", "auto")));
    }
    // v7: the places an earlier step wrote down lie in these packs; the ordering reads by them. Only what
    // the ordering reads is looked at: the pages asked for ahead (read_ahead without `check`) are those of the offsets.
    void check(const std::vector<Entry> & entries) const {
        for (const Entry & e : entries) {
            if (e.part >= packs.size()) fail("a listed occurrence of an unknown part");
            packs[e.part].tail(e.local, e.pos);  // refuses an unknown protein and a place outside it
        }
    }
    // The pages these occurrences are ordered by, and for new ones (`check`) the ordinals and taxa they are checked
    // against. Only advice: a place outside its pack is left out here and refused where it is used.
    void read_ahead(const std::vector<Place> & places, bool check) {
        for (const Place & p : places) {
            const Pack & pack = packs[p.part];
            if (p.local >= pack.records) continue;
            reads.want(pack.off, pack.off_size, 8 * p.local, 16);
            if (!check) continue;
            reads.want(pack.ord, pack.ord_size, 8 * p.local, 8);
            reads.want(pack.tax, pack.tax_size, 8 * p.local, 8);
        }
        reads.ask();
        for (const Place & p : places) {
            const Pack & pack = packs[p.part];
            if (p.local >= pack.records) continue;
            const uint64_t start = pack.off[p.local], end = pack.off[p.local + 1];
            if (end < start || p.pos > end - start) continue;
            auto [at, n] = residue_bytes(pack.residues, start + p.pos, std::min<uint64_t>(end - start - p.pos, LAST_BLOCK));
            reads.want(pack.residues.data, pack.seq_size, at, n);
        }
        reads.ask();
    }
    bool less(const Entry & x, const Entry & y) const {
        int c = compare_tails(packs[x.part].tail(x.local, x.pos), packs[y.part].tail(y.local, y.pos));
        if (c != 0) return c < 0;  // a shorter equal tail first: its terminator sorts first
        return x.global < y.global;  // input-order terminators
    }
};

static void write_entries(Writer & w, const std::vector<Entry> & entries) {
    w.u(entries.size());
    for (const Entry & e : entries) { w.u(e.global); w.u(e.taxid); w.u(e.part); w.u(e.local); w.u(e.pos); }
}

static std::vector<Entry> read_entries(Reader & r) {
    std::vector<Entry> v(r.u());
    for (Entry & e : v) { e.global = r.u(); e.taxid = r.u(); e.part = (uint32_t)r.u(); e.local = r.u(); e.pos = r.u(); }
    return v;
}

// The rows of a part's answers, in order. When the pack is read page by page, they are taken a block at a
// time, and the pages the block's L rows are checked against are asked for together.
struct AnswerRows {
    std::istream & in;
    Listing & listing;
    const uint32_t part;
    std::vector<std::string> block;
    size_t used = 0;
    bool next(std::string & line) {
        if (!listing.reads.pages()) return (bool)std::getline(in, line);
        if (used == block.size() && !fill()) { line.clear(); return false; }
        line.swap(block[used++]);
        return true;
    }
private:
    bool fill() {
        block.clear();
        used = 0;
        std::vector<Place> places;
        std::string row;
        for (size_t bytes = 0; bytes < (4u << 20) && std::getline(in, row); block.push_back(std::move(row))) {
            bytes += row.size() + sizeof(row);  // what the block takes in memory, also for empty lines
            if (row.size() < 2 || row[0] != 'L' || row[1] != '\t') continue;
            size_t from = 0;  // the fields from the fifth on: L, name, fragment, end, local record, position
            for (int tabs = 0; tabs < 4 && from != std::string::npos; ++tabs) {
                from = row.find('\t', from);
                if (from != std::string::npos) ++from;
            }
            if (from == std::string::npos) continue;
            const size_t middle = row.find('\t', from);
            if (middle == std::string::npos) continue;
            const size_t last = row.find('\t', middle + 1);
            const std::string_view text(row);
            Place place{part, 0, 0};
            if (plain_number(text.substr(from, middle - from), place.local)
                && plain_number(text.substr(middle + 1, (last == std::string::npos ? row.size() : last) - middle - 1), place.pos))
                places.push_back(place);
        }
        listing.read_ahead(places, true);
        return !block.empty();
    }
};

// The occurrences of earlier parts that this part's are about to be ordered with.
static void read_kept_ahead(Listing & listing, const std::vector<const std::vector<Entry> *> & kept) {
    if (!listing.reads.pages()) return;
    std::vector<Place> places;
    for (const std::vector<Entry> * entries : kept)
        for (const Entry & e : *entries) if (e.part < listing.packs.size()) places.push_back({e.part, e.local, e.pos});
    listing.read_ahead(places, false);
}

// collect: merge one part's pass 2 answers into the listing (request order).
static int cmd_collect(const Args & a) {
    Listing listing;
    listing.open(a);
    const uint32_t part = (uint32_t)std::stoul(a.get("part"));
    if (part >= listing.packs.size()) fail("--part beyond --packs");
    std::ifstream requests(a.get("requests")), answers(a.get("answers"));
    if (!requests || !answers) fail("cannot read requests or answers");
    std::unique_ptr<Reader> previous;
    if (!a.opt("listing").empty()) previous.reset(new Reader(a.get("listing")));
    Writer out(a.get("out"));
    std::string request, line;
    AnswerRows rows{answers, listing, part, {}, 0};
    uint64_t keys = 0, listed = 0;
    while (std::getline(requests, request)) {
        if (request.empty()) continue;
        std::vector<std::string> r = split(request);
        if (r.size() != 5 || r[0] != "R" || r[4].empty()) fail("bad request row: " + request);
        const std::string key = r[1] + "\t" + r[2] + "\t" + r[3];
        std::vector<Entry> entries;
        if (previous) { entries = read_entries(*previous); read_kept_ahead(listing, {&entries}); listing.check(entries); }
        std::set<uint64_t> part_taxa;  // v5: this part's rows of the key, checked against its Z row
        while (true) {
            if (!rows.next(line)) fail("pass 2 answers end early at " + key);
            std::vector<std::string> f = split(line);
            if (f.size() < 6 || f[1] + "\t" + f[2] + "\t" + f[3] != key) fail("pass 2 answer out of order: " + line);
            if (f[0] == "Z") {
                // absent: the word is not in this part; otherwise its interval is not empty, so at least one taxon,
                // and capped means the 21st was reached with more left (Kaiju's ids_from_SI)
                uint64_t count = number(f[4], "count");
                bool ok = f[5] == "absent" ? count == 0 && part_taxa.empty()
                        : f[5] == "exhausted" ? count >= 1 && count <= MAX_MATCH_IDS + 1
                        : f[5] == "capped" && count == MAX_MATCH_IDS + 1;
                if (!ok || f.size() != 6 || count != part_taxa.size()) fail("incomplete pass 2 listing: " + line);
                break;
            }
            if (f[0] != "L" || f.size() != 8) fail("bad pass 2 row: " + line);
            Entry e;
            e.part = part; e.local = number(f[4], "local ordinal"); e.pos = number(f[5], "position");
            e.taxid = number(f[6], "taxid");
            auto t = listing.packs[part].tail(e.local, e.pos);  // checks the local ordinal range
            e.global = listing.packs[part].ord[e.local];
            if (!tail_starts_with(t, r[4]))
                fail("listed occurrence does not hold the match: " + line);
            if (e.taxid != listing.packs[part].taxid(e.local) || !part_taxa.insert(e.taxid).second)
                fail("listed taxon is not its protein's or is repeated: " + line);
            entries.push_back(e);
            ++listed;
        }
        std::stable_sort(entries.begin(), entries.end(),
                         [&](const Entry & x, const Entry & y) { return listing.less(x, y); });
        // First occurrence per taxon, at most MAX_MATCH_IDS+1 taxa (see design, fact 4).
        std::vector<Entry> kept;
        std::set<uint64_t> seen;
        for (const Entry & e : entries) {
            if (seen.size() > MAX_MATCH_IDS) break;
            if (seen.insert(e.taxid).second) kept.push_back(e);
        }
        write_entries(out, kept);
        ++keys;
    }
    read_whole(requests, "the requests");
    if (rows.next(line) && !line.empty()) fail("extra pass 2 rows: " + line);
    if (answers.bad()) fail("cannot read pass 2 answers");
    if (previous && previous->more()) fail("listing has more keys than requests");
    out.close();
    std::cerr << "collect: keys " << keys << ", listed rows " << listed << std::endl;
    PackReads::report();
    return 0;
}

// ---------- the single pass (v5) ----------
// kaiju -W -Y (patchset global-search-mem-lengths-v2) writes, after an object's F and M rows,
// its candidates: every reported end where this part's longest local length M_p occurs, each as
// C (key, length, interval width), the L rows of -Q for that interval, Z (count, status); then
// X (M_p, number of candidates). Every end the monolith scans is scanned by every part, and an
// end outside its scan is never longer than its best B, so B is the largest M_p and the parts
// with M_p == B list every final match (docs/mem_v2_design.md, «One pass per part»).
// single-fold checks each part's candidates against its own M rows, keeps per object the first
// <=21 taxa per key (in suffix order) of the parts tied at the running maximum, and drops the
// rest; single-decide replays like decide, checks B against that maximum and writes the
// decisions and the listing that answer reads.
struct KeyRows {
    uint32_t fragment = 0, end = 0;
    uint64_t length = 0, width = 0, count = 0;
    std::string status;
    bool closed = false;
    std::vector<Entry> entries;
    std::vector<uint64_t> row_widths;  // the interval width each L row repeats
};
struct SingleObject { Object o; std::vector<KeyRows> keys; bool has_x = false; uint64_t x_best = 0, x_count = 0; };
struct StateKey { uint64_t width = 0; std::vector<Entry> entries; };
struct SingleState { Object o; uint64_t best = 0; std::map<Key2, StateKey> keys; };

static void write_single(Writer & w, const SingleState & s) {
    write_object(w, s.o);
    w.u(s.best); w.u(s.keys.size());
    for (const auto & [key, value] : s.keys) {
        w.u(key.first); w.u(key.second); w.u(value.width);
        write_entries(w, value.entries);
    }
}

static SingleState read_single(Reader & r) {
    SingleState s;
    s.o = read_object(r);
    s.best = r.u();
    uint64_t n = r.u();
    for (uint64_t k = 0; k < n; ++k) {
        uint32_t f = (uint32_t)r.u(), j = (uint32_t)r.u();
        StateKey value;
        value.width = r.u();
        value.entries = read_entries(r);
        if (!s.keys.emplace(Key2{f, j}, std::move(value)).second) fail("repeated key in single-pass state " + r.path);
    }
    return s;
}

// First occurrence per taxon in suffix order, at most MAX_MATCH_IDS+1 taxa (design, fact 4).
static std::vector<Entry> first_taxa(const Listing & listing, std::vector<Entry> entries) {
    std::stable_sort(entries.begin(), entries.end(), [&](const Entry & x, const Entry & y) { return listing.less(x, y); });
    std::vector<Entry> kept;
    std::set<uint64_t> seen;
    for (const Entry & e : entries) {
        if (seen.size() > MAX_MATCH_IDS) break;
        if (seen.insert(e.taxid).second) kept.push_back(e);
    }
    return kept;
}

// The part's candidates must be exactly its ends with its own longest length (when that is at
// least min_length), in scan order, each listed completely and in its suffix order.
static void check_candidates(const SingleObject & p, const Listing & listing, uint32_t part, uint64_t min_length) {
    const Object & o = p.o;
    if (!o.has_o) {  // too short for fragments: Kaiju's own "U name 0" only, as in pass 1
        if (p.has_x || !p.keys.empty() || !o.fragments.empty()) fail("single pass: rows of a short object: " + o.name);
        return;
    }
    uint64_t best = 0;
    for (size_t f = 0; f < o.fragments.size(); ++f)
        for (size_t k = 0; k < o.lengths[f].size(); ++k) {
            // the match ending at j = len-1-k starts at 0 or later
            if (k >= o.fragments[f].size() || o.lengths[f][k] > o.fragments[f].size() - k)
                fail("single pass: a length longer than its end in " + o.name);
            best = std::max<uint64_t>(best, o.lengths[f][k]);
        }
    std::vector<Key2> expected;
    if (best >= min_length)
        for (uint32_t f = 0; f < o.fragments.size(); ++f)
            for (size_t k = 0; k < o.lengths[f].size(); ++k)
                if (o.lengths[f][k] == best) expected.emplace_back(f, (uint32_t)(o.fragments[f].size() - 1 - k));
    if (!p.has_x || p.x_best != best || p.x_count != expected.size() || p.keys.size() != expected.size())
        fail("single pass: the candidates of " + o.name + " differ from the part's own lengths");
    const Pack & pack = listing.packs[part];
    for (size_t c = 0; c < expected.size(); ++c) {
        const KeyRows & key = p.keys[c];
        if (!key.closed || key.fragment != expected[c].first || key.end != expected[c].second || key.length != best
            || key.end + 1 < best)
            fail("single pass: a candidate of " + o.name + " is out of place");
        // An empty interval is only the length-1 match of a letter absent from the part (InitialSI); any other
        // interval holds at least one taxon (a listing without its rows must not pass)
        bool status_ok = key.status == "exhausted"
                             ? (key.width == 0 ? key.count == 0 && best == 1 : key.count >= 1 && key.count <= MAX_MATCH_IDS + 1)
                             : key.status == "capped" && key.count == MAX_MATCH_IDS + 1 && key.width > key.count;
        if (!status_ok || key.count != key.entries.size() || key.count > key.width)
            fail("single pass: an incomplete candidate listing of " + o.name);
        const std::string word = o.fragments[key.fragment].substr(key.end + 1 - best, best);
        std::set<uint64_t> taxa;
        for (size_t i = 0; i < key.entries.size(); ++i) {
            const Entry & e = key.entries[i];
            if (key.row_widths[i] != key.width || !taxa.insert(e.taxid).second)
                fail("single pass: a candidate listing of " + o.name + " repeats a taxon or another width");
            if (e.taxid != pack.taxid(e.local))
                fail("single pass: a listed taxon of " + o.name + " is not its protein's");
            if (!tail_starts_with(pack.tail(e.local, e.pos), word))
                fail("listed occurrence does not hold the match: " + o.name);
            if (i && !listing.less(key.entries[i - 1], e))
                fail("single pass: a candidate listing of " + o.name + " is outside suffix order");
        }
    }
}

// The new part's object into the running state: lengths as fold does; candidates by M_p.
static void merge_single(SingleState & s, SingleObject & p, const Listing & listing) {
    if (p.x_best < s.best) return;  // this part cannot hold a final match
    if (p.x_best > s.best) { s.best = p.x_best; s.keys.clear(); }
    for (KeyRows & key : p.keys) {
        StateKey & target = s.keys[Key2{key.fragment, key.end}];
        target.width += key.width;
        std::vector<Entry> all = std::move(target.entries);
        all.insert(all.end(), key.entries.begin(), key.entries.end());
        target.entries = first_taxa(listing, std::move(all));
    }
}

static int cmd_single_fold(const Args & a) {
    Listing listing;
    listing.open(a);
    const uint32_t part = (uint32_t)number(a.get("part"), "part");
    if (part >= listing.packs.size()) fail("--part beyond --packs");
    const uint64_t min_length = number(a.get("min-length"), "minimum length");
    const uint64_t objects = number(a.get("objects"), "object count");
    std::ifstream file(a.get("pass1"));
    if (!file) fail("cannot read pass 1");
    std::unique_ptr<Reader> previous;
    if (!a.opt("state").empty()) previous.reset(new Reader(a.get("state"), SINGLE_PROTOCOL));
    Writer out(a.get("out"), SINGLE_PROTOCOL);
    uint64_t expected = 1, written = 0, max_pending = 0, listed = 0;
    std::map<uint64_t, SingleObject> pending;
    auto emit_ready = [&]() {
        while (!pending.empty() && pending.begin()->first == expected && pending.begin()->second.o.done) {
            SingleObject & p = pending.begin()->second;
            check_candidates(p, listing, part, min_length);
            SingleState s;
            if (previous) {
                if (!previous->more()) fail("state has fewer objects than this part");
                s = read_single(*previous);
                if (s.o.ordinal != p.o.ordinal || s.o.name != p.o.name || s.o.fragments != p.o.fragments)
                    fail("parts disagree on object or fragments: " + p.o.name);
                for (size_t f = 0; f < p.o.fragments.size(); ++f) {
                    // Global stop is the earliest local stop: keep the shorter list.
                    size_t n = std::min(p.o.lengths[f].size(), s.o.lengths[f].size());
                    s.o.lengths[f].resize(n);
                    for (size_t k = 0; k < n; ++k) s.o.lengths[f][k] = std::max(s.o.lengths[f][k], p.o.lengths[f][k]);
                }
            } else {
                s.o = p.o;
            }
            if (previous && p.x_best == s.best) {  // the ends both hold are ordered together
                std::vector<const std::vector<Entry> *> kept;
                for (const KeyRows & key : p.keys) {
                    auto found = s.keys.find(Key2{key.fragment, key.end});
                    if (found != s.keys.end()) kept.push_back(&found->second.entries);
                }
                read_kept_ahead(listing, kept);
                for (const std::vector<Entry> * entries : kept) listing.check(*entries);
            }
            merge_single(s, p, listing);
            write_single(out, s);
            ++written; ++expected;
            pending.erase(pending.begin());
        }
    };
    std::string line;
    AnswerRows rows{file, listing, part, {}, 0};
    while (rows.next(line)) {
        if (line.empty()) continue;
        std::vector<std::string> f = split(line);
        if (f.size() < 3) fail("short pass 1 row: " + line);
        uint64_t ord = ordinal_of(f[1]);
        if (ord < expected) fail("object repeated or out of range: " + f[1]);
        SingleObject & p = pending[ord];
        Object & o = p.o;
        if (o.done) fail("rows after terminal marker: " + f[1]);
        o.ordinal = ord; o.name = f[1];
        KeyRows * open = (!p.keys.empty() && !p.keys.back().closed) ? &p.keys.back() : nullptr;
        if (open && f[0] != "L" && f[0] != "Z") fail("single pass: a candidate listing is cut: " + line);
        if (f[0] == "O") {
            if (o.has_o || !o.fragments.empty()) fail("repeated O row: " + f[1]);
            o.has_o = true;
        } else if (f[0] == "F") {
            if (!o.has_o || p.has_x || !p.keys.empty() || f.size() != 4 || number(f[2], "fragment") != o.fragments.size())
                fail("bad F row: " + line);
            o.fragments.push_back(f[3]);
            o.lengths.emplace_back();
        } else if (f[0] == "M") {
            if (p.has_x || !p.keys.empty() || f.size() != 4) fail("bad M row: " + line);
            uint64_t fragment = number(f[2], "fragment");
            if (fragment >= o.fragments.size() || fragment + 1 != o.fragments.size() || !o.lengths[fragment].empty())
                fail("M out of place: " + line);
            if (!f[3].empty()) for (const std::string & v : split(f[3], ',')) o.lengths[fragment].push_back(number32(v, "length"));
        } else if (f[0] == "C") {
            if (!o.has_o || p.has_x || f.size() != 6) fail("bad C row: " + line);
            KeyRows key;
            key.fragment = number32(f[2], "fragment"); key.end = number32(f[3], "end");
            key.length = number(f[4], "length"); key.width = number(f[5], "interval width");
            p.keys.push_back(std::move(key));
        } else if (f[0] == "L") {
            if (!open || f.size() != 8 || number(f[2], "fragment") != open->fragment || number(f[3], "end") != open->end)
                fail("L row outside its candidate: " + line);
            Entry e;
            e.part = part; e.local = number(f[4], "local ordinal"); e.pos = number(f[5], "position");
            e.taxid = number(f[6], "taxid");
            listing.packs[part].tail(e.local, e.pos);  // checks the local ordinal and the position
            e.global = listing.packs[part].ord[e.local];
            open->entries.push_back(e);
            open->row_widths.push_back(number(f[7], "interval width"));
            ++listed;
        } else if (f[0] == "Z") {
            if (!open || f.size() != 6 || number(f[2], "fragment") != open->fragment || number(f[3], "end") != open->end)
                fail("Z row outside its candidate: " + line);
            open->count = number(f[4], "count");
            open->status = f[5];
            open->closed = true;
        } else if (f[0] == "X") {
            if (!o.has_o || p.has_x || f.size() != 4) fail("bad X row: " + line);
            p.has_x = true;
            p.x_best = number(f[2], "longest length");
            p.x_count = number(f[3], "candidate count");
        } else if (f[0] == "U") {
            // an object with O ends with X; one too short for fragments has Kaiju's own U only
            if (o.has_o != p.has_x) fail("single pass: object without its X row: " + line);
            o.done = true;
        } else {
            fail("unknown pass 1 row: " + line);
        }
        max_pending = std::max<uint64_t>(max_pending, pending.size());
        if (o.done) emit_ready();
    }
    read_whole(file, "pass 1");
    if (!pending.empty()) fail("pass 1 ended with incomplete or missing objects near " + std::to_string(expected));
    if (previous && previous->more()) fail("state has more objects than this part");
    if (written != objects) fail("pass 1 holds " + std::to_string(written) + " objects, the input " + std::to_string(objects));
    out.close();
    std::cerr << "single-fold: objects " << written << ", listed rows " << listed << ", largest reorder window "
              << max_pending << std::endl;
    PackReads::report();
    return 0;
}

static int cmd_single_decide(const Args & a) {
    Reader state(a.get("state"), SINGLE_PROTOCOL);
    Writer decisions(a.get("decisions")), listing(a.get("listing"));
    const uint32_t min_length = (uint32_t)number(a.get("min-length"), "minimum length");
    const uint64_t objects = number(a.get("objects"), "object count");
    uint64_t count = 0, matches = 0;
    while (state.more()) {
        SingleState s = read_single(state);
        auto [best, chosen] = replay(s.o, min_length);
        // The argument of the single pass, checked on every object: B is the largest M_p, and with
        // no final match no part had a local match of the minimum length.
        if (chosen.empty() ? s.best >= min_length : s.best != best)
            fail("single pass: the parts' longest local match differs from the global best: " + s.o.name);
        decisions.u(s.o.ordinal); decisions.s(s.o.name); decisions.u(best); decisions.u(chosen.size());
        for (const Key2 & c : chosen) {
            decisions.u(c.first); decisions.u(c.second);
            auto found = s.keys.find(c);
            if (found == s.keys.end()) fail("single pass: a final match of " + s.o.name + " was listed by no part");
            // Kaiju 1.10.3 keeps an interval's width in an int (alloc_SI): from 2^31 occurrences on, its
            // own listing differs, so the job is refused rather than answered otherwise.
            if (found->second.width > 0x7fffffffULL)
                fail("a final match of " + s.o.name + " has 2^31 or more occurrences: refused, as Kaiju 1.10.3 "
                     "cannot list them");
            write_entries(listing, found->second.entries);
        }
        ++count; matches += chosen.size();
    }
    if (count != objects) fail("the state holds " + std::to_string(count) + " objects, the input " + std::to_string(objects));
    decisions.close();
    listing.close();
    std::cerr << "single-decide: objects " << count << ", final matches " << matches << std::endl;
    return 0;
}

// ---------- answer ----------
static std::unordered_map<uint64_t, uint64_t> read_nodes(const std::string & path) {
    std::ifstream in(path);
    if (!in) fail("cannot read nodes.dmp");
    std::unordered_map<uint64_t, uint64_t> parents;
    std::string line;
    while (std::getline(in, line)) {
        std::vector<std::string> f = split(line, '|');
        if (f.size() < 2) continue;
        auto trim = [](std::string s) { s.erase(0, s.find_first_not_of(" \t")); s.erase(s.find_last_not_of(" \t") + 1); return s; };
        parents[std::stoull(trim(f[0]))] = std::stoull(trim(f[1]));
    }
    read_whole(in, "nodes.dmp");  // v7: with half the tree a common ancestor would be another one
    return parents;
}

// Kaiju util.cpp lca_from_ids: a single ID is returned as is; otherwise IDs
// missing from the tree are skipped and the deepest common node is returned.
static uint64_t lca(const std::set<uint64_t> & ids, const std::unordered_map<uint64_t, uint64_t> & parents) {
    if (ids.size() == 1) return *ids.begin();
    std::vector<std::vector<uint64_t>> paths;
    for (uint64_t id : ids) {
        if (!parents.count(id)) continue;
        std::vector<uint64_t> path{id};
        uint64_t node = id;
        while (parents.count(node) && parents.at(node) != node) {
            node = parents.at(node);
            path.push_back(node);
            if (path.size() > parents.size()) fail("a cycle in nodes.dmp at taxon " + std::to_string(id));  // v7
        }
        std::reverse(path.begin(), path.end());  // root first
        paths.push_back(path);
    }
    if (paths.empty()) return 0;
    size_t depth = 0;
    while (true) {
        bool same = true;
        for (const auto & p : paths) if (depth >= p.size() || p[depth] != paths[0][depth]) { same = false; break; }
        if (!same) break;
        ++depth;
    }
    return depth ? paths[0][depth - 1] : 0;
}

static int cmd_answer(const Args & a) {
    Reader decisions(a.get("decisions"));
    std::unique_ptr<Reader> listing;
    if (!a.opt("listing").empty()) listing.reset(new Reader(a.get("listing")));
    const auto parents = read_nodes(a.get("nodes"));
    std::ofstream out(a.get("out"));
    if (!out) fail("cannot write result");
    uint64_t classified = 0, total = 0;
    while (decisions.more()) {
        decisions.u();
        std::string name = decisions.s();
        uint64_t best = decisions.u(), n = decisions.u();
        std::set<uint64_t> ids;
        for (uint64_t c = 0; c < n; ++c) {
            decisions.u(); decisions.u();
            if (!listing) fail("listing required for classified objects");
            const std::vector<Entry> entries = read_entries(*listing);
            // v7: a match of two residues or more is in some part, which lists it. (One residue is
            // Kaiju's own shortest match, also of a letter no protein has.)
            if (entries.empty() && best > 1) fail("a final match of " + name + " was listed by no part");
            for (const Entry & e : entries) {
                if (ids.size() > MAX_MATCH_IDS) break;
                ids.insert(e.taxid);
            }
        }
        uint64_t taxid = ids.empty() ? 0 : lca(ids, parents);
        if (taxid > 0) { out << "C\t" << name << "\t" << taxid << "\t" << best << "\n"; ++classified; }
        else out << "U\t" << name << "\t0\n";
        ++total;
    }
    require_objects(a, total, "the decisions");
    if (listing && listing->more()) fail("listing has more keys than decisions");
    finish(out, "result");
    std::cerr << "answer: objects " << total << ", classified " << classified << std::endl;
    return 0;
}

// accfilter: rows of an accession-to-taxid table (uncompressed, stdin) whose
// accession.version is listed in --tokens, in the original order, written in the
// 4-column layout kaiju-convertNR reads (accession, accession.version, taxid, gi).
// --format standard: prot.accession2taxid (4 columns, header);
// --format full: prot.accession2taxid.FULL (accession.version, taxid; header).
// kaiju-convertNR keeps the first row of a repeated accession (emplace), so a
// subset keeping every matching row in order gives the same map for these keys.
static int cmd_accfilter(const Args & a) {
    std::unordered_set<std::string> tokens;
    {
        std::ifstream in(a.get("tokens"));
        if (!in) fail("cannot read tokens");
        std::string line;
        while (std::getline(in, line)) if (!line.empty()) tokens.insert(line);
        read_whole(in, "the tokens");
    }
    const bool full = a.get("format") == "full";
    if (!full && a.get("format") != "standard") fail("--format must be standard or full");
    std::ios::sync_with_stdio(false);
    std::string line;
    if (!std::getline(std::cin, line)) fail("empty accession table");
    std::cout << "accession\taccession.version\ttaxid\tgi\n";
    uint64_t rows = 0, kept = 0;
    std::unordered_set<std::string> found;
    while (std::getline(std::cin, line)) {
        ++rows;
        size_t t1 = line.find('\t');
        if (t1 == std::string::npos) fail("bad accession row");
        std::string key, taxid;
        if (full) {
            key = line.substr(0, t1);
            taxid = line.substr(t1 + 1);
            if (!taxid.empty() && taxid.back() == '\r') taxid.pop_back();
        } else {
            size_t t2 = line.find('\t', t1 + 1);
            if (t2 == std::string::npos) fail("bad accession row");
            key = line.substr(t1 + 1, t2 - t1 - 1);
            size_t t3 = line.find('\t', t2 + 1);
            taxid = line.substr(t2 + 1, t3 == std::string::npos ? std::string::npos : t3 - t2 - 1);
        }
        if (!tokens.count(key)) continue;
        size_t dot = key.rfind('.');
        std::cout << (dot == std::string::npos ? key : key.substr(0, dot)) << "\t" << key << "\t" << taxid << "\t0\n";
        ++kept;
        found.insert(key);
    }
    read_whole(std::cin, "the accession table");
    std::cout.flush();
    if (!std::cout) fail("write error: accession subset");
    std::cerr << "accfilter: rows " << rows << ", kept " << kept << ", tokens " << tokens.size()
              << ", tokens found " << found.size() << std::endl;
    return 0;
}

int main(int argc, char ** argv) {
    if (argc < 2) {
        std::cerr << "usage: mpmem pack|fold|decide|collect|answer|accfilter|single-fold|single-decide --option value ...\n"
                     "       mpmem --protocol\n";
        return 2;
    }
    std::string command = argv[1];
    if (command == "--protocol") { std::cout << PROTOCOL << "\n"; return 0; }
    // A damaged input (e.g. a nodes.dmp that stoull cannot read) is a readable
    // failure, not an abort without a message.
    try {
        Args args(argc, argv, 2);
        if (command == "pack") return cmd_pack(args);
        if (command == "fold") return cmd_fold(args);
        if (command == "decide") return cmd_decide(args);
        if (command == "collect") return cmd_collect(args);
        if (command == "answer") return cmd_answer(args);
        if (command == "accfilter") return cmd_accfilter(args);
        if (command == "single-fold") return cmd_single_fold(args);
        if (command == "single-decide") return cmd_single_decide(args);
    } catch (const std::exception & error) {
        fail(command + ": " + error.what());
    }
    fail("unknown command " + command);
}

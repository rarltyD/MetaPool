// mpfmi — read a Kaiju 1.10.3 index (.fmi) and restore its protein FASTA.
//
// A downloaded Kaiju database (e.g. kaiju_db_nr_euk.fmi) has no protein file;
// MetaPool needs the proteins to cut the database into parts. The FM index holds
// the whole text: Kaiju's own retrieve_seq (src/bwt/bwt.c) restores protein
// number s from row seqTermOrder[s] by seqlengths[s] LF steps (FMindexCurrent).
//
// Order: kaiju-mkbwt numbers proteins by sequence text (SortSeqs) but orders
// the terminator rows in file read order (readOrder + encodeOrder):
// seqTermOrder[s] is the read position of protein s. Records are written in
// that original order, so kaiju-mkbwt on the output rebuilds the same index.
// Check per protein: the LF step past its first letter meets a terminator whose
// FM rank (Kaiju counts terminators by protein starts) is s itself.
//
//   mpfmi info    --fmi F                     layout, counts and memory needs
//   mpfmi extract --fmi F --out OUT.faa [--threads N] [--first P --count K] [--skip-empty] [--mmap]
//                 (P, K: original file positions; default all, in file order)
//   mpfmi sample  --fmi F --proteins a,b | --spread N   restore a few proteins straight from the file
//   mpfmi selftest --fmi F                    LF of every row equals Kaiju's (small indexes)
//
// extract loads the BWT and the FM checkpoint tables into RAM (about 1.2 bytes
// per letter; 156 GB for nr_euk 2023); --mmap reads them from the file instead
// (only for spot checks of a few proteins: every step is a random read). The
// sampled suffix array is never loaded. Every protein must end exactly at a
// terminator after its stored length, with letters of the alphabet only.
//
// The LF function below is Kaiju's compactfmi.c FMindexCurrent with flat
// checkpoint arrays (Kaiju allocates one block per checkpoint); selftest
// compares both on every row when built with -DMPFMI_KAIJU (links Kaiju's code).
//
// Copyright 2026 MetaPool authors. GPL-3.0-or-later (same as Kaiju).
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <iostream>
#include <stdexcept>
#include <string>
#include <sys/mman.h>
#include <sys/stat.h>
#include <thread>
#include <unistd.h>
#include <vector>

#ifdef MPFMI_KAIJU
extern "C" {
#include "compactfmi.h"
}
#endif

[[noreturn]] static void fail(const std::string & message) { throw std::runtime_error(message); }

static const int EX1 = 16, EX2 = 8;  // compactfmi.c / fmicommon.h checkpoint exponents

struct File {
    int fd = -1; uint64_t size = 0;
    explicit File(const std::string & path) {
        fd = open(path.c_str(), O_RDONLY);
        if (fd < 0) fail("cannot open " + path);
        struct stat st;
        if (fstat(fd, &st)) fail("cannot read the size of " + path);
        size = (uint64_t)st.st_size;
    }
    void read_at(void * buffer, uint64_t length, uint64_t offset) const {
        char * out = (char *)buffer;
        while (length) {
            ssize_t n = pread(fd, out, std::min<uint64_t>(length, 1 << 30), (off_t)offset);
            if (n <= 0) fail("short read of the index");
            out += n; length -= (uint64_t)n; offset += (uint64_t)n;
        }
    }
    template <class T> T value(uint64_t & offset) const { T v; read_at(&v, sizeof v, offset); offset += sizeof v; return v; }
};

struct Index {
    // header facts
    int64_t length = 0;            // BWT length (letters + terminators)
    int nseq = 0, alen = 0;
    std::string alphabet;
    int64_t ncheck = 0; int nbytes = 0;
    uint64_t names_offset = 0, names_bytes = 0, sa_offset = 0, fmi_offset = 0;
    std::vector<uint8_t> name_lengths;
    std::vector<int32_t> term_order;   // seqTermOrder: start row of protein s
    std::vector<int64_t> lengths;      // seqlengths
    // FM index
    int64_t bwtlen = 0; int N1 = 0, N2 = 0;
    const uint8_t * bwt = nullptr;
    const uint8_t * index1 = nullptr;  // N1 x alen of int64_t \ right after the BWT, so at any address:
    const uint8_t * index2 = nullptr;  // N2 x alen of uint16_t / read by entry() (v2)
    uint8_t lcode[256] = {0}, ncode[256] = {0};
    std::vector<uint8_t> owned;        // loaded mode: bwt + index1 + index2 in one block
    void * mapped = nullptr; size_t mapped_size = 0;
    bool light = false;                // seqTermOrder/seqlengths read per protein
    const File * file = nullptr;
    uint64_t term_offset = 0, lengths_offset = 0;

    void parse(const File & f, bool light_tables = false) {
        light = light_tables;
        file = &f;
        uint64_t o = 0;
        length = f.value<int64_t>(o); nseq = f.value<int32_t>(o); alen = f.value<int32_t>(o);
        if (alen < 2 || alen > 64 || nseq < 1 || length < nseq) fail("not a Kaiju index (alphabet/count)");
        alphabet.resize((size_t)alen); f.read_at(&alphabet[0], (uint64_t)alen, o); o += (uint64_t)alen;
        int64_t sa_length = f.value<int64_t>(o); ncheck = f.value<int64_t>(o);
        o += 4; nbytes = f.value<int32_t>(o); o += 8;   // chpt_exp, nbytes, sbits, pbits
        o += 16;                                        // mask, check
        int sa_nseq = f.value<int32_t>(o);
        if (sa_length != length || sa_nseq != nseq || ncheck < 0 || ncheck > length || nbytes < 0 || nbytes > 16)
            fail("index header and suffix array disagree");
        names_offset = o;
        name_lengths.resize((size_t)nseq);
        std::vector<uint8_t> buffer(1 << 24);
        uint64_t have = 0, at = 0;  // buffer holds file bytes [o, o + have)
        for (int s = 0; s < nseq; ++s) {
            if (at + 256 > have) {  // v2: a file cut inside the names is refused, as `at` stays within `have`
                uint64_t keep = have - at;
                std::memmove(buffer.data(), buffer.data() + at, keep);
                uint64_t want = std::min<uint64_t>(buffer.size() - keep, f.size - (o + have));
                f.read_at(buffer.data() + keep, want, o + have);
                o += at; have = keep + want; at = 0;
            }
            if (at >= have) fail("the index ends inside its protein names");
            uint8_t l = buffer[at];
            name_lengths[(size_t)s] = l;
            at += 1 + l;
            if (at > have) fail("the index ends inside its protein names");
        }
        o += at;
        names_bytes = o - names_offset;
        term_offset = o;
        lengths_offset = o + (uint64_t)nseq * 4;
        int64_t total = 0;
        if (light) {  // tables stay in the file; read per protein (spot checks)
            std::vector<int64_t> chunk(1 << 20);
            for (uint64_t s = 0; s < (uint64_t)nseq; s += chunk.size()) {
                uint64_t n = std::min<uint64_t>(chunk.size(), (uint64_t)nseq - s);
                f.read_at(chunk.data(), n * 8, lengths_offset + s * 8);
                for (uint64_t i = 0; i < n; ++i) total = add_length(total, chunk[i]);
            }
        } else {
            term_order.resize((size_t)nseq); f.read_at(term_order.data(), (uint64_t)nseq * 4, o);
            lengths.resize((size_t)nseq); f.read_at(lengths.data(), (uint64_t)nseq * 8, lengths_offset);
            for (int64_t l : lengths) total = add_length(total, l);
        }
        o += (uint64_t)nseq * 12;
        sa_offset = o;
        o += (uint64_t)ncheck * (uint64_t)nbytes;
        fmi_offset = o;
        int fmi_alen = f.value<int32_t>(o); bwtlen = f.value<int64_t>(o); N1 = f.value<int32_t>(o); N2 = f.value<int32_t>(o);
        if (fmi_alen != alen || bwtlen != length || N1 < 1 || N2 < 1) fail("FM index disagrees with the header");
        uint64_t end = o + (uint64_t)bwtlen + (uint64_t)N1 * alen * 8 + (uint64_t)N2 * alen * 2 + (uint64_t)(alen + 1) * 4;
        if (end != f.size) fail("index file size differs from its layout");
        std::vector<int32_t> start((size_t)alen + 1);
        f.read_at(start.data(), (uint64_t)(alen + 1) * 4, end - (uint64_t)(alen + 1) * 4);
        // fmi_fill_codes
        for (int a = 0; a < alen; ++a)
            if (start[(size_t)a] < 0 || start[(size_t)a + 1] <= start[(size_t)a] || start[(size_t)a + 1] > 256)
                fail("the index's letter codes are damaged");
        for (int a = 0; a < alen; ++a) {
            int n = 0, k;
            for (k = start[(size_t)a]; k < start[(size_t)a + 1] - 1; ++k) { lcode[k] = (uint8_t)a; ncode[k] = (uint8_t)n++; }
            lcode[k] = (uint8_t)a; ncode[k] = 255;
        }
        if (total + nseq != length) fail("protein lengths do not add up to the BWT length");
    }

    int64_t add_length(int64_t total, int64_t l) const {
        if (l < 0 || l > length - total) fail("protein lengths do not add up to the BWT length");
        return total + l;
    }

    int64_t start_row(int s) const {
        if (!light) return term_order[(size_t)s];
        int32_t v; file->read_at(&v, 4, term_offset + (uint64_t)s * 4); return v;
    }
    int64_t length_of(int s) const {
        if (!light) return lengths[(size_t)s];
        int64_t v; file->read_at(&v, 8, lengths_offset + (uint64_t)s * 8); return v;
    }

    uint64_t fm_bytes() const { return (uint64_t)bwtlen + (uint64_t)N1 * alen * 8 + (uint64_t)N2 * alen * 2; }

    void load(const File & f, bool use_mmap) {
        uint64_t o = fmi_offset + 20;
        if (use_mmap) {
            long page = sysconf(_SC_PAGESIZE);
            uint64_t base = o / (uint64_t)page * (uint64_t)page;
            mapped_size = (size_t)(o - base + fm_bytes());
            mapped = mmap(nullptr, mapped_size, PROT_READ, MAP_SHARED, f.fd, (off_t)base);
            if (mapped == MAP_FAILED) fail("cannot map the index");
            bwt = (const uint8_t *)mapped + (o - base);
        } else {
            owned.resize(fm_bytes());
            f.read_at(owned.data(), owned.size(), o);
            bwt = owned.data();
        }
        index1 = bwt + bwtlen;
        index2 = index1 + (uint64_t)N1 * alen * 8;
    }

    template <class T> static T entry(const uint8_t * table, int64_t i) {
        T value;
        std::memcpy(&value, table + i * (int64_t)sizeof value, sizeof value);
        return value;
    }

    // compactfmi.c: fmi_direction, fmi_chpt_value_with_dir, fmi_bwt2number, FMindexHere, FMindexCurrent
    // v2: a letter's number is found on the way to its checkpoint, so never outside the block of k, and a row is
    // one of the index's; anything else is a damaged index, refused instead of read past its end.
    int64_t lf(int64_t k, uint8_t & c) const {
        int64_t p = k;
        c = lcode[bwt[p]];
        const int64_t block = k >> EX2;
        const int direction = (k & ((int64_t)1 << (EX2 - 1))) ? 1 : -1;
        const int64_t stop = direction < 0 ? (block << EX2) - 1 : std::min((block + 1) << EX2, bwtlen);
        int n, extra = 0;
        while ((n = ncode[bwt[p]]) == 255) {
            extra += 1;
            do {
                p += direction;
                if (p == stop) fail("the index's letters are damaged at row " + std::to_string(k));
            } while (lcode[bwt[p]] != c);
        }
        const int64_t number = direction < 0 ? n + extra : -n - extra - 1;
        const int64_t chpt2 = direction > 0 ? block + 1 : block, chpt1 = chpt2 >> (EX1 - EX2);
        if (chpt2 >= N2 || chpt1 >= N1) fail("the index has no checkpoint for row " + std::to_string(k));
        const int64_t before = entry<int64_t>(index1, chpt1 * alen + c), row = number + entry<uint16_t>(index2, chpt2 * alen + c);
        if (before < 0 || before > length || row + before < 0 || row + before >= length)
            fail("a checkpoint of the index is damaged at row " + std::to_string(k));
        return row + before;
    }

    // Kaiju retrieve_seq (start at terminator row seqTermOrder[s], seqlengths[s]
    // LF steps) plus checks: letters only inside, a terminator right before it.
    void protein(int s, std::string & out) const {
        int64_t l = length_of(s), k = start_row(s);
        if (k < 0 || k >= nseq) fail("protein start row outside the terminator rows");
        out.assign((size_t)l, '?');
        uint8_t c;
        for (int64_t i = l - 1; i >= 0; --i) {
            k = lf(k, c);
            if (c == 0 || c >= alen) fail("terminator inside protein " + std::to_string(s));
            out[(size_t)i] = alphabet[c];
        }
        // One more step: the letter before the first one is a terminator, and its
        // FM rank (Kaiju counts terminators by the sorted protein starts) is s.
        int64_t previous = lf(k, c);
        if (c != 0) fail("protein " + std::to_string(s) + " does not end at its stored length");
        if (previous != s)
            fail("protein " + std::to_string(s) + " is preceded by terminator row " + std::to_string(previous));
    }
};

static std::string option(int argc, char ** argv, const std::string & name, const std::string & fallback = "") {
    for (int i = 2; i + 1 < argc; ++i) if (argv[i] == "--" + name) return argv[i + 1];
    if (fallback.empty()) fail("missing --" + name);
    return fallback;
}

static bool flag(int argc, char ** argv, const std::string & name) {
    for (int i = 2; i < argc; ++i) if (argv[i] == "--" + name) return true;
    return false;
}

static int info(const Index & x, const File & f) {
    uint64_t sa = (uint64_t)x.ncheck * (uint64_t)x.nbytes;
    double gb = 1e9;
    std::printf("file_bytes\t%llu\nproteins\t%d\nletters\t%lld\nbwt_length\t%lld\nalphabet\t%s\n",
                (unsigned long long)f.size, x.nseq, (long long)(x.length - x.nseq), (long long)x.length, x.alphabet.c_str());
    std::printf("names_gb\t%.2f\nsuffix_array_gb\t%.2f\nbwt_gb\t%.2f\ncheckpoints_gb\t%.2f\n", x.names_bytes / gb, sa / gb,
                x.bwtlen / gb, (x.fm_bytes() - (uint64_t)x.bwtlen) / gb);
    // order + lengths + read-position map + name offsets + name lengths, and the names
    double tables = ((uint64_t)x.nseq * 25 + x.names_bytes) / gb;
    std::printf("extract_ram_gb\t%.1f\nkaiju_ram_gb_at_least\t%.1f\nfasta_gb\t%.1f\n", x.fm_bytes() / gb + tables,
                f.size / gb, (x.length - x.nseq + x.names_bytes + (uint64_t)x.nseq * 2) / gb);
    return 0;
}

static int extract(Index & x, const File & f, int argc, char ** argv) {
    std::string out_path = option(argc, argv, "out");
    int threads = std::stoi(option(argc, argv, "threads", "1"));
    int first = std::stoi(option(argc, argv, "first", "0"));   // read (FASTA) positions
    int count = std::stoi(option(argc, argv, "count", std::to_string(x.nseq)));
    if (first < 0 || count < 1 || (int64_t)first + count > x.nseq || threads < 1) fail("bad --first/--count/--threads");
    // File order: seqTermOrder[s] is the read position of protein s (mkbwt
    // readOrder); it must be a permutation.
    std::vector<int32_t> at_position((size_t)x.nseq, -1);
    for (int s = 0; s < x.nseq; ++s) {
        int32_t p = x.term_order[(size_t)s];
        if (p < 0 || p >= x.nseq || at_position[(size_t)p] != -1) fail("terminator order is not a permutation");
        at_position[(size_t)p] = s;
    }
    // Name of protein s: offset in the names block (full offsets for a whole
    // extraction, every 1024th otherwise) and its bytes (in RAM or read on demand).
    bool whole = count == x.nseq;
    std::vector<uint64_t> name_offset;
    const int sparse = whole ? 1 : 1024;
    uint64_t running = 0;
    for (int s = 0; s < x.nseq; ++s) {
        if (s % sparse == 0) name_offset.push_back(running);
        running += 1 + x.name_lengths[(size_t)s];
    }
    std::vector<char> names;
    if (whole) { names.resize(running); f.read_at(names.data(), running, x.names_offset); }
    auto name_of = [&](int s, std::string & out) {
        uint64_t o = name_offset[(size_t)(s / sparse)];
        for (int t = s / sparse * sparse; t < s; ++t) o += 1 + x.name_lengths[(size_t)t];
        uint8_t l = x.name_lengths[(size_t)s];
        out.resize(l);
        if (whole) std::memcpy(&out[0], &names[o + 1], l);
        else f.read_at(&out[0], l, x.names_offset + o + 1);
    };
    x.load(f, flag(argc, argv, "mmap"));
    // --skip-empty: Kaiju indexes may hold proteins without letters (nr_euk 2023
    // has some). They never match, do not count in Kaiju's database length
    // (bwt->len - nseq) and dropping them keeps the order of all the others.
    bool skip_empty = flag(argc, argv, "skip-empty");
    int empty = 0;
    std::vector<uint64_t> record_at((size_t)count + 1);
    uint64_t offset = 0;
    for (int i = 0; i < count; ++i) {
        int s = at_position[(size_t)(first + i)];
        record_at[(size_t)i] = offset;
        if (skip_empty && x.lengths[(size_t)s] == 0) { ++empty; continue; }  // no record at all
        offset += 1 + x.name_lengths[(size_t)s] + 1 + (uint64_t)x.lengths[(size_t)s] + 1;  // ">id\n" + sequence + "\n"
    }
    record_at[(size_t)count] = offset;
    int out = open(out_path.c_str(), O_WRONLY | O_CREAT | O_EXCL, 0644);
    if (out < 0) fail("cannot create " + out_path + " (it must not exist)");
    if (ftruncate(out, (off_t)offset)) fail("cannot size " + out_path);
    std::atomic<int> next{0}, done{0};
    std::atomic<bool> failed{false};
    std::string error;
    const int block = whole ? 4096 : 1;
    auto work = [&]() {
        try {
            std::string text, sequence, name;
            while (!failed) {
                int b = next.fetch_add(block);
                if (b >= count) return;
                int e = std::min(count, b + block);
                text.clear();
                for (int i = b; i < e; ++i) {
                    int s = at_position[(size_t)(first + i)];
                    x.protein(s, sequence);  // empty proteins are still checked
                    if (skip_empty && sequence.empty()) continue;
                    name_of(s, name);
                    text += '>'; text += name; text += '\n'; text += sequence; text += '\n';
                }
                if (text.size() != record_at[(size_t)e] - record_at[(size_t)b]) fail("record size mismatch");
                uint64_t written = 0;
                while (written < text.size()) {
                    ssize_t n = pwrite(out, text.data() + written, text.size() - written, (off_t)(record_at[(size_t)b] + written));
                    if (n <= 0) fail("cannot write " + out_path);
                    written += (uint64_t)n;
                }
                int finished = done.fetch_add(e - b) + (e - b);
                if (finished / 10000000 != (finished - (e - b)) / 10000000 || finished == count)
                    std::fprintf(stderr, "mpfmi: %d of %d proteins\n", finished, count);
            }
        } catch (const std::exception & ex) {
            if (!failed.exchange(true)) error = ex.what();
        }
    };
    std::vector<std::thread> pool;
    for (int t = 0; t < threads; ++t) pool.emplace_back(work);
    for (auto & t : pool) t.join();
    if (failed) { close(out); unlink(out_path.c_str()); fail(error); }
    if (fsync(out) || close(out)) fail("cannot finish " + out_path);
    int64_t letters = 0;
    for (int i = 0; i < count; ++i) letters += x.lengths[(size_t)at_position[(size_t)(first + i)]];
    std::printf("proteins\t%d\nletters\t%lld\nbytes\t%llu\nempty_skipped\t%d\n", count - empty, (long long)letters,
                (unsigned long long)offset, empty);
    return 0;
}

// Spot check without loading anything: restore a few proteins (numbers in the
// index's sorted order) straight from the file, with every protein check.
static int sample(Index & x, const File & f, int argc, char ** argv) {
    std::vector<int> picks;
    std::string list = option(argc, argv, "proteins", "-");
    int spread = std::stoi(option(argc, argv, "spread", "0"));
    if (list != "-") {
        size_t start = 0;
        while (start <= list.size()) {
            size_t comma = list.find(',', start);
            picks.push_back(std::stoi(list.substr(start, comma == std::string::npos ? std::string::npos : comma - start)));
            if (comma == std::string::npos) break;
            start = comma + 1;
        }
    }
    for (int i = 0; i < spread; ++i) picks.push_back(spread == 1 ? 0 : (int)((int64_t)i * (x.nseq - 1) / (spread - 1)));
    if (picks.empty()) fail("sample needs --proteins a,b,... or --spread N");
    x.load(f, true);
    std::string sequence, name;
    for (int s : picks) {
        if (s < 0 || s >= x.nseq) fail("protein number outside the index");
        uint64_t o = 0;
        for (int t = 0; t < s; ++t) o += 1 + x.name_lengths[(size_t)t];
        name.resize(x.name_lengths[(size_t)s]);
        f.read_at(&name[0], name.size(), x.names_offset + o + 1);
        auto started = std::chrono::steady_clock::now();
        x.protein(s, sequence);
        double seconds = std::chrono::duration<double>(std::chrono::steady_clock::now() - started).count();
        std::printf(">%s number=%d file_position=%lld length=%zu seconds=%.1f\n%s\n", name.c_str(), s,
                    (long long)x.start_row(s), sequence.size(), seconds, sequence.c_str());
        std::fflush(stdout);
    }
    return 0;
}

#ifdef MPFMI_KAIJU
static int selftest(Index & x, const std::string & path) {
    x.load(File(path), false);
    FILE * fp = std::fopen(path.c_str(), "rb");
    if (!fp || std::fseek(fp, (long)x.fmi_offset, SEEK_SET)) fail("cannot reopen index");
    FMI * kaiju = read_fmi(fp);
    std::fclose(fp);
    for (int64_t k = 0; k < x.bwtlen; ++k) {
        uint8_t mine_c, theirs_c;
        int64_t mine = x.lf(k, mine_c);
        int64_t theirs = FMindexCurrent(kaiju, &theirs_c, k);
        if (mine != theirs || mine_c != theirs_c) fail("LF differs from Kaiju at row " + std::to_string(k));
    }
    std::printf("rows\t%lld\nlf_equal_to_kaiju\tyes\n", (long long)x.bwtlen);
    return 0;
}
#endif

int main(int argc, char ** argv) {
    try {
        if (argc < 2) fail("usage: mpfmi info|extract|sample|selftest --fmi F ...");
        std::string command = argv[1];
        if (command == "--protocol") { std::printf("metapool-fmi-extract-1\n"); return 0; }
        std::string path = option(argc, argv, "fmi");
        File f(path);
        Index x;
        // info/sample read the protein tables per protein (no large allocations)
        x.parse(f, command == "info" || command == "sample");
        if (command == "info") return info(x, f);
        if (command == "extract") return extract(x, f, argc, argv);
        if (command == "sample") return sample(x, f, argc, argv);
#ifdef MPFMI_KAIJU
        if (command == "selftest") return selftest(x, path);
#endif
        fail("unknown command " + command);
    } catch (const std::exception & error) {
        std::fprintf(stderr, "mpfmi: %s\n", error.what());
        return 1;
    }
}

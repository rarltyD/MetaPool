// Packed residues for mpmem and mpgreedy (v4 builds): plain <part>.seq or
// 13-bit <part>.r13 (results/residue_codec.py). One copy for both tools: the build
// copies this file next to the tool's source (scripts/build_mpmem.py) and pins it.
//
// Codes 0..19 in ASCII order; letters 3g..3g+2 make the value c0*400 + c1*20 + c2 at
// bits 13g..13g+12 of a little-endian bit stream; 8 zero bytes follow the last group,
// so 4 bytes can be loaded at any group. Values from 8000 decode as '?' (never in a
// pinned pack). Code order is byte order, so decoded letters compare like plain bytes.
//
// Include after the tool's own fail(const std::string &) (it reports a bad part).
#pragma once

#include <algorithm>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <iostream>
#include <string>
#include <string_view>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <unistd.h>
#include <utility>
#include <vector>

// Four bytes per value (the last one 0): a group is copied as one 4-byte store.
struct TripleTable { unsigned char letter[8192][4]; };
static TripleTable make_triples() {
    static const char amino[] = "ACDEFGHIKLMNPQRSTVWY";
    TripleTable table{};
    for (unsigned v = 0; v < 8192; ++v) {
        unsigned codes[3] = {v / 400, v / 20 % 20, v % 20};
        for (int k = 0; k < 3; ++k) table.letter[v][k] = v < 8000 ? (unsigned char)amino[codes[k]] : (unsigned char)'?';
    }
    return table;
}
static const TripleTable TRIPLES = make_triples();

struct Residues {
    const unsigned char * data = nullptr;
    uint64_t letters = 0;
    bool packed = false;
    static uint64_t encoded_size(uint64_t letters) { return (13 * ((letters + 2) / 3) + 7) / 8 + 8; }
    const unsigned char * group(uint64_t g) const {
        uint64_t bit = 13 * g;
        uint32_t word;
        std::memcpy(&word, data + (bit >> 3), 4);
        return TRIPLES.letter[(word >> (bit & 7)) & 0x1FFF];
    }
    unsigned char at(uint64_t i) const { return packed ? group(i / 3)[i % 3] : data[i]; }
    // Letters i..i+n-1: a pointer into the plain file, or decoded into out (whole
    // groups, three letters per table look-up, one fixed 4-byte copy each; out holds
    // n + 6 bytes). The caller keeps i+n within the part.
    const unsigned char * letters_at(uint64_t i, size_t n, unsigned char * out) const {
        if (!packed) return data + i;
        uint64_t g = i / 3;
        size_t skip = (size_t)(i - 3 * g), groups = (skip + n + 2) / 3;
        for (size_t k = 0; k < groups; ++k) std::memcpy(out + 3 * k, group(g + k), 4);
        return out + skip;
    }
};

// Residues of a record from a position to its end (string_view of earlier packs).
struct Tail { Residues residues; uint64_t start = 0, length = 0; };

// Blocks grow from 16 to 256 letters: tails that differ early cost one small
// decode, long common prefixes are compared with memcmp a block at a time.
static const size_t FIRST_LETTERS = 4, FIRST_BLOCK = 16, LAST_BLOCK = 256;

// std::string_view::compare of two tails: the first differing letter, then the
// shorter one first (its terminator sorts first).
static int compare_tails(const Tail & a, const Tail & b) {
    uint64_t n = std::min(a.length, b.length);
    if (!a.residues.packed && !b.residues.packed) {
        int c = n ? std::memcmp(a.residues.data + a.start, b.residues.data + b.start, (size_t)n) : 0;
        if (c) return c < 0 ? -1 : 1;
    } else {
        // most tails of a sort differ in their first letters: those one at a time
        uint64_t i = 0;
        for (; i < n && i < FIRST_LETTERS; ++i) {
            unsigned char p = a.residues.at(a.start + i), q = b.residues.at(b.start + i);
            if (p != q) return p < q ? -1 : 1;
        }
        unsigned char x[LAST_BLOCK + 6], y[LAST_BLOCK + 6];
        size_t block = FIRST_BLOCK;
        for (; i < n; i += block, block = std::min(block * 2, LAST_BLOCK)) {
            size_t m = (size_t)std::min<uint64_t>(block, n - i);
            int c = std::memcmp(a.residues.letters_at(a.start + i, m, x), b.residues.letters_at(b.start + i, m, y), m);
            if (c) return c < 0 ? -1 : 1;
        }
    }
    return a.length < b.length ? -1 : (a.length > b.length ? 1 : 0);
}

static bool tail_starts_with(const Tail & t, std::string_view text) {
    if (t.length < text.size()) return false;
    if (!t.residues.packed) return std::memcmp(t.residues.data + t.start, text.data(), text.size()) == 0;
    unsigned char x[LAST_BLOCK + 6];
    for (size_t i = 0; i < text.size(); i += LAST_BLOCK) {
        size_t m = std::min(LAST_BLOCK, text.size() - i);
        if (std::memcmp(t.residues.letters_at(t.start + i, m, x), text.data() + i, m) != 0) return false;
    }
    return true;
}

// The residue file of a part: exactly one of <prefix>.seq and <prefix>.r13.
static std::string residue_path(const std::string & prefix, bool & packed) {
    struct stat st;
    bool plain = ::stat((prefix + ".seq").c_str(), &st) == 0, bits = ::stat((prefix + ".r13").c_str(), &st) == 0;
    if (plain == bits) fail("a packed part needs exactly one residue file (.seq or .r13): " + prefix);
    packed = bits;
    return prefix + (bits ? ".r13" : ".seq");
}

// The residue file holds exactly the letters its offsets count.
static bool residue_size_ok(const Residues & r, uint64_t size) {
    return size == (r.packed ? Residues::encoded_size(r.letters) : r.letters);
}

// ---------- how a pack is read from the disk ----------
// A replay reads a mapped pack at random: the occurrences of one word are neighbours in the suffix array, not in
// the proteins. For every page that is not cached the kernel reads the disk's whole read-ahead window around it,
// 8 MiB on WSL's disks. A pack that fits in memory is cached soonest that way ("windows"). One that
// does not (nr_euk: ~270 GB) is read over and over, the windows pushing each other out: a final Greedy
// replay waited 15 hours for the disk so. Such a pack is read page by page instead ("pages"): MADV_RANDOM, and
// the pages of the rows about to be read are asked for together, in the order they lie on the disk.
// All of this is advice to the kernel: a failed call is ignored, and what is read is the same either way.
class PackReads {
public:
    enum Mode { AUTOMATIC, WINDOWS, PAGES };
    static Mode mode_of(const std::string & value) {
        if (value == "auto") return AUTOMATIC;
        if (value == "windows") return WINDOWS;
        if (value == "pages") return PAGES;
        fail("--pack-reads takes auto, windows or pages");
    }
    void file(const void * data, size_t size) {
        if (size) { files_.push_back({data, size}); bytes_ += size; }
    }
    // Once every file of every part is mapped. One line for the tool's log.
    void begin(Mode mode) {
        const uint64_t free = available_memory();
        // three quarters: the tool's own memory and the level files are cached beside the pack
        pages_ = mode == PAGES || (mode == AUTOMATIC && free && bytes_ > free / 4 * 3);
        if (pages_) for (auto & f : files_) madvise(const_cast<void *>(f.first), f.second, MADV_RANDOM);
        std::cerr << "pack reads: " << (pages_ ? "pages" : "windows") << ", packed proteins " << (bytes_ >> 20)
                  << " MiB, memory available " << (free >> 20) << " MiB" << std::endl;
    }
    bool pages() const { return pages_; }
    // Bytes [at, at + n) of a mapped file will be read soon; whatever lies outside the file is left out.
    void want(const void * data, size_t size, uint64_t at, uint64_t n) {
        if (!n || at >= size) return;
        const uintptr_t start = (uintptr_t)data + (uintptr_t)at;
        wanted_.push_back({start, start + (uintptr_t)std::min<uint64_t>(n, size - at)});
    }
    // Asks for the wanted pages without waiting for them, neighbouring pages in one call.
    void ask() {
        const uintptr_t page = (uintptr_t)sysconf(_SC_PAGESIZE);
        std::sort(wanted_.begin(), wanted_.end());
        uintptr_t first = 0, last = 0;  // the open range, whole pages
        // one call reads at most the disk's read-ahead window (8 MiB on WSL's disks), so a long range takes several
        auto send = [&]() {
            for (; last > first; first += std::min<uintptr_t>(last - first, ASK_AT_ONCE))
                madvise((void *)first, std::min<uintptr_t>(last - first, ASK_AT_ONCE), MADV_WILLNEED);
        };
        for (auto & w : wanted_) {
            const uintptr_t a = w.first / page * page, b = (w.second + page - 1) / page * page;
            if (last > first && a <= last) { last = std::max(last, b); continue; }
            send();
            first = a; last = b;
        }
        send();
        wanted_.clear();
    }
    // What the process read, for the tool's log.
    static void report() {
        struct rusage usage {};
        getrusage(RUSAGE_SELF, &usage);
        std::string bytes = "unknown", name, value;
        std::ifstream io("/proc/self/io");
        while (io >> name >> value) if (name == "read_bytes:") bytes = value;
        std::cerr << "pack reads: " << usage.ru_majflt << " major faults, " << bytes << " bytes read from the disk"
                  << std::endl;
    }

private:
    static constexpr uintptr_t ASK_AT_ONCE = 4u << 20;
    std::vector<std::pair<const void *, size_t>> files_;
    std::vector<std::pair<uintptr_t, uintptr_t>> wanted_;
    uint64_t bytes_ = 0;
    bool pages_ = false;
    // MemAvailable in bytes: free memory and the cache that can be given back; 0 when it cannot be read.
    static uint64_t available_memory() {
        std::ifstream in("/proc/meminfo");
        std::string name, unit;
        uint64_t kib = 0;
        while (in >> name >> kib && std::getline(in, unit)) if (name == "MemAvailable:") return kib * 1024;
        return 0;
    }
};

// A decimal number of a row that is only read ahead for: false for anything else, never an error.
static bool plain_number(std::string_view text, uint64_t & value) {
    if (text.empty() || text.size() > 18) return false;
    value = 0;
    for (char c : text) {
        if (c < '0' || c > '9') return false;
        value = value * 10 + (uint64_t)(c - '0');
    }
    return true;
}

// The bytes of the residue file that hold letters i..i+n-1; none for letters it does not have (damaged offsets).
static std::pair<uint64_t, uint64_t> residue_bytes(const Residues & r, uint64_t i, uint64_t n) {
    if (i > r.letters || n > r.letters - i) return {0, 0};
    if (!r.packed) return {i, n};
    const uint64_t first = 13 * (i / 3) / 8, last = 13 * ((i + n + 2) / 3) / 8 + 4;
    return {first, last - first};
}

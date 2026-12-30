// mpgreedy — MetaPool Greedy coordinator over all database parts (frontier v3).
//
// A C++ port of src/metapool/results/greedy_replay.py (_Replay with the v3
// listing protocol, every part resident): the same requests per object, the
// same answer checks, the same queue/seed/variant/evaluation decisions and the
// same first <=21 taxa in global suffix order. Python stays the reference
// implementation and still prepares chunks, publishes results and checkpoints.
//
// One process serves a whole job ("session"):
//   - it starts one kaiju-frontier --session worker per part (each part index
//     is loaded once for the job) and prints a ready row;
//   - each stdin row "C<TAB>key<TAB>input.tsv" is one prepared chunk; it writes
//     one R row per object, a T row of counters and "Z<TAB>key";
//   - stdin EOF closes every worker; each must exit 0.
// Requests of up to --width objects are pipelined to every part at once; the
// parts compute in parallel. Any inconsistency stops the process (exit 1) with
// a message on stderr; nothing is guessed or truncated.
//
// Greedy by levels: plan, feed, fold and combine below. Since v7 a B stage
// writes the substitutions of one candidate as one row, CHUNK<TAB>b<TAB>LETTERS<TAB>SUFFIX
// (its fold: one 0/1 per letter) instead of one CHUNK<TAB>B<TAB>WORD row each; every reader
// expands it, in order, to exactly those rows. Rows of the plain form are read as well.
//
// Copyright 2026 MetaPool authors. GPL-3.0-or-later (same as Kaiju).
#include <algorithm>
#include <cerrno>
#include <cmath>
#include <coroutine>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <exception>
#include <fcntl.h>
#include <fstream>
#include <iostream>
#include <limits>
#include <memory>
#include <optional>
#include <poll.h>
#include <set>
#include <signal.h>
#include <stdexcept>
#include <sstream>
#include <string>
#include <string_view>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#include <unordered_map>
#include <unordered_set>
#include <unordered_map>
#include <utility>
#include <vector>

static const char * PROTOCOL = "metapool-greedy-coordinator-1";
static const char * READY = "R\tmetapool-greedy-coordinator-1\n";
static const char * FRONTIER_READY = "R\tkaiju-greedy-frontier-v3-session\n";
static const char * AMINO = "ACDEFGHIKLMNPQRSTVWY";
static const int64_t LISTING_MAX_PAGE = 4096;

struct Failure : std::runtime_error { using std::runtime_error::runtime_error; };
[[noreturn]] static void fail(const std::string & message) { throw Failure(message); }

static std::vector<std::string_view> split(std::string_view line, char sep = '\t') {
    std::vector<std::string_view> fields;
    size_t start = 0, pos;
    while ((pos = line.find(sep, start)) != std::string_view::npos) {
        fields.push_back(line.substr(start, pos - start));
        start = pos + 1;
    }
    fields.push_back(line.substr(start));
    return fields;
}

// Python _integer: ASCII digits only, at most 2^63-1.
static int64_t integer(std::string_view text, const char * what) {
    if (text.empty() || text.size() > 19) fail(std::string("Invalid ") + what);
    uint64_t value = 0;
    for (char c : text) {
        if (c < '0' || c > '9') fail(std::string("Invalid ") + what);
        value = value * 10 + (uint64_t)(c - '0');
    }
    if (value > 0x7fffffffffffffffULL) fail(std::string("Invalid/unsupported ") + what);
    return (int64_t)value;
}

static int64_t signed_integer(std::string_view text, const char * what) {
    bool negative = !text.empty() && text[0] == '-';
    int64_t value = integer(negative ? text.substr(1) : text, what);
    return negative ? -value : value;
}

// Python slice s[a:b] for 0 <= a, b (clamped, empty when b < a).
static std::string slice(const std::string & s, int64_t a, int64_t b) {
    int64_t n = (int64_t)s.size();
    a = std::min(std::max<int64_t>(a, 0), n);
    b = std::min(std::max<int64_t>(b, 0), n);
    return b > a ? s.substr((size_t)a, (size_t)(b - a)) : std::string();
}

// ---------- packed protein reference (results/packed_reference.py) ----------
// the letters of a compact B row (the substitutions of one candidate, which the planner
// never repeats): distinct capitals, at least one.
static void check_b_letters(const std::string & line, size_t begin, size_t end) {
    if (end <= begin) fail("Malformed B request row");
    uint32_t seen = 0;
    for (size_t i = begin; i < end; ++i) {
        char c = line[i];
        if (c < 'A' || c > 'Z' || ((seen >> (c - 'A')) & 1u)) fail("Malformed B request row");
        seen |= 1u << (c - 'A');
    }
}

// a compact B row's key ("b<TAB>LETTERS<TAB>SUFFIX") and its fold (one 0/1 per letter), as the
// B keys ("B<TAB>" + letter + SUFFIX) and answers they stand for, in order.
template <class Store>
static void expand_b_row(const std::string & key, const std::string & bits, Store && store) {
    size_t sep = key.find('\t', 2);
    if (key.size() < 3 || key[1] != '\t' || sep == std::string::npos) fail("Malformed B request row");
    check_b_letters(key, 2, sep);
    if (bits.size() != sep - 2) fail("Malformed B fold");
    for (size_t i = 2; i < sep; ++i) {
        char bit = bits[i - 2];
        if (bit != '0' && bit != '1') fail("Malformed B fold");
        std::string expanded = "B\t";
        expanded += key[i];
        expanded.append(key, sep + 1, std::string::npos);
        store(std::move(expanded), bit == '1');
    }
}

// The level tables of the planner (since v10) and of the oracle replay — hundreds of thousands of
// string keys a chunk, each looked up a few times — in one open-addressing table: the keys side by
// side in one buffer, a slot of 24 bytes per key (its hash, where its key is, which value), no
// allocation per key. It does what std::unordered_map's find and operator[] did for these tables
// (a key's last value written is the one found; a reference stays valid until the table goes), and
// nothing iterates over it, so no output depends on an order: v9's bytes exactly.
template <class Value>
struct LevelTable {
    struct Slot { uint64_t hash = 0; uint64_t offset = 0; uint32_t length = 0, value = 0; };  // value: index + 1
    std::vector<Slot> slots;
    std::string keys;
    std::deque<Value> values;  // a deque: a reference handed out stays valid while more keys come

    LevelTable() = default;
    // room for `expected` keys without growing (a chunk's tables: the size of the chunk before)
    explicit LevelTable(size_t expected) {
        size_t size = 1024;
        while (size < expected * 2 + 2) size *= 2;
        slots.resize(size);
    }

    size_t size() const { return values.size(); }
    bool empty() const { return values.empty(); }

    const Value * find(std::string_view key) const {
        if (slots.empty()) return nullptr;
        uint64_t hash = std::hash<std::string_view>{}(key);
        for (size_t mask = slots.size() - 1, i = hash & mask;; i = (i + 1) & mask) {
            const Slot & s = slots[i];
            if (!s.value) return nullptr;
            if (s.hash == hash && s.length == key.size() && std::memcmp(keys.data() + s.offset, key.data(), key.size()) == 0)
                return &values[s.value - 1];
        }
    }
    Value * find(std::string_view key) { return const_cast<Value *>(std::as_const(*this).find(key)); }

    // The key's value, a new default one if the key is new (operator[]).
    Value & operator[](std::string_view key) { return values[slot(key) - 1]; }
    // true if the key is new (unordered_set::insert(key).second)
    bool insert(std::string_view key) {
        size_t before = values.size();
        slot(key);
        return values.size() != before;
    }

private:
    uint32_t slot(std::string_view key) {
        if (key.size() > UINT32_MAX) fail("Level table key exceeds its bound");
        if ((values.size() + 1) * 2 > slots.size()) grow();
        uint64_t hash = std::hash<std::string_view>{}(key);
        for (size_t mask = slots.size() - 1, i = hash & mask;; i = (i + 1) & mask) {
            Slot & s = slots[i];
            if (!s.value) {
                if (values.size() >= UINT32_MAX) fail("Level table exceeds its bound");
                s.hash = hash; s.offset = keys.size(); s.length = (uint32_t)key.size();
                keys.append(key);
                values.emplace_back();
                s.value = (uint32_t)values.size();
                return s.value;
            }
            if (s.hash == hash && s.length == key.size() && std::memcmp(keys.data() + s.offset, key.data(), key.size()) == 0)
                return s.value;
        }
    }
    void grow() {
        std::vector<Slot> bigger(slots.empty() ? 1024 : slots.size() * 2);
        for (const Slot & s : slots) {
            if (!s.value) continue;
            for (size_t mask = bigger.size() - 1, i = s.hash & mask;; i = (i + 1) & mask)
                if (!bigger[i].value) { bigger[i] = s; break; }
        }
        slots.swap(bigger);
    }
};

// The next row of a level file. Each of its rows ends with a newline, so a last row without
// one is a file cut inside a number or a word, never a shorter answer.
static bool next_row(std::istream & in, std::string & row) {
    if (!std::getline(in, row)) return false;
    if (in.eof()) fail("A level file ends inside a row");
    return true;
}
// The same for a row that is passed by.
static bool skip_row(std::istream & in) {
    in.ignore(std::numeric_limits<std::streamsize>::max(), '\n');
    if (!in || in.gcount() == 0) return false;
    if (in.eof()) fail("A level file ends inside a row");
    return true;
}

struct Mapped {
    const void * data = nullptr; size_t size = 0;
    void open(const std::string & path) {
        int fd = ::open(path.c_str(), O_RDONLY);
        if (fd < 0) fail("cannot open " + path);
        struct stat st;
        if (fstat(fd, &st)) { ::close(fd); fail("cannot read the size of " + path); }
        size = (size_t)st.st_size;
        data = size ? mmap(nullptr, size, PROT_READ, MAP_SHARED, fd, 0) : nullptr;
        ::close(fd);
        if (size && data == MAP_FAILED) fail("cannot map " + path);
    }
};

// Packed residues (plain .seq or 13-bit .r13), shared with the other coordinator:
// native/common/packed_residues.hpp (the build copies it next to this file).
#include "packed_residues.hpp"

struct Pack {
    Mapped seq, off, ord, tax, names, noff;
    Residues text;
    int64_t records = 0, residues = 0;
    void open(const std::string & prefix) {
        seq.open(residue_path(prefix, text.packed)); off.open(prefix + ".off"); ord.open(prefix + ".ord");
        tax.open(prefix + ".tax"); names.open(prefix + ".names"); noff.open(prefix + ".noff");
        records = (int64_t)(ord.size / 8);
        if (off.size != (size_t)(records + 1) * 8 || tax.size != (size_t)records * 8 || noff.size != (size_t)(records + 1) * 8)
            fail("Packed part arrays disagree: " + prefix);
        text.data = (const unsigned char *)seq.data;
        text.letters = at(off, records);
        if (!residue_size_ok(text, seq.size)) fail("Packed part arrays disagree: " + prefix);
        residues = (int64_t)text.letters;
    }
    void files(PackReads & reads) const {
        for (const Mapped * m : {&seq, &off, &ord, &tax, &names, &noff}) reads.file(m->data, m->size);
    }
    static uint64_t at(const Mapped & m, int64_t i) { return ((const uint64_t *)m.data)[i]; }
    void check(int64_t local) const { if (local < 0 || local >= records) fail("Local record ordinal outside its packed part"); }
    uint64_t ordinal(int64_t local) const { return at(ord, local); }
    uint64_t taxid(int64_t local) const { return at(tax, local); }
    // Where a record's residues lie; a damaged offset is refused before anything is read by it.
    std::pair<uint64_t, uint64_t> span(int64_t local) const {
        check(local);
        const uint64_t start = at(off, local), end = at(off, local + 1);
        if (start > end || end > text.letters) fail("Packed part offsets are damaged");
        return {start, end};
    }
    int64_t length(int64_t local) const { auto [start, end] = span(local); return (int64_t)(end - start); }
    std::string_view token(int64_t local) const {
        check(local);
        const uint64_t a = at(noff, local), b = at(noff, local + 1);
        if (a >= b || b > names.size) fail("Packed part name offsets are damaged");
        return std::string_view((const char *)names.data + a, (size_t)(b - a - 1));
    }
    // Residues of a record from position to its end (packed_reference.text).
    Tail tail(int64_t local, int64_t position) const {
        auto [start, end] = span(local);
        if (position < 0 || (uint64_t)position > end - start) fail("Position outside its packed record");
        return Tail{text, start + (uint64_t)position, end - start - (uint64_t)position};
    }
};

// ---------- taxonomy (mem_replay._lineage) ----------
struct Taxonomy {
    std::unordered_map<uint64_t, uint64_t> parents;
    int64_t depth_limit = 4096;
    void load(const std::string & path) {
        std::ifstream in(path);
        if (!in) fail("cannot read taxonomy " + path);
        std::string line;
        while (std::getline(in, line)) {
            auto fields = split(line, '|');
            if (fields.size() < 2) fail("Invalid taxonomy row");
            auto trim = [](std::string_view s) {
                size_t a = s.find_first_not_of(" \t"), b = s.find_last_not_of(" \t\r\n");
                return a == std::string_view::npos ? std::string_view() : s.substr(a, b - a + 1);
            };
            uint64_t node = (uint64_t)integer(trim(fields[0]), "taxonomy node");
            uint64_t parent = (uint64_t)integer(trim(fields[1]), "taxonomy node");
            if (!parents.emplace(node, parent).second) fail("Invalid taxonomy: repeated node");
        }
        // a read error is not the end of the file; the taxa after it would be missing
        if (in.bad() || !in.eof()) fail("Taxonomy read failed: " + path);
    }
    std::vector<uint64_t> lineage(uint64_t taxid) const {
        std::vector<uint64_t> result;
        std::set<uint64_t> seen;
        for (int64_t step = 0; step < depth_limit; ++step) {
            if (!seen.insert(taxid).second) fail("Taxonomy cycle");
            result.push_back(taxid);
            auto it = parents.find(taxid);
            if (it == parents.end()) fail("Taxid " + std::to_string(taxid) + " absent from pinned taxonomy");
            if (it->second == taxid) {
                if (taxid != 1) fail("Disconnected taxonomy root");
                return result;
            }
            taxid = it->second;
        }
        fail("Taxonomy depth exceeds the supported bound");
    }
    // greedy_replay: fold the lowest common ancestor over the taxa (order-free).
    uint64_t lca(const std::set<uint64_t> & taxa) const {
        uint64_t taxid = *taxa.begin();
        for (uint64_t other : taxa) {
            auto first = lineage(taxid);
            std::set<uint64_t> line(first.begin(), first.end());
            bool found = false;
            for (uint64_t node : lineage(other)) if (line.count(node)) { taxid = node; found = true; break; }
            if (!found) fail("Taxa without a common ancestor");
        }
        return taxid;
    }
};

// ---------- configuration ----------
struct Limits {
    int64_t max_rounds = 250000, max_candidates = 500000, max_match_nodes = 1000000, max_traversal_depth = 4096;
    int64_t max_response_bytes = 256LL * 1024 * 1024, max_line_bytes = 2LL * 1024 * 1024;
};

struct Profile { int64_t min_length = 11, min_score = 65, mismatches = 3; std::string max_evalue; };

struct PartSpec { std::string id, index; int64_t records = 0, residues = 0; Pack pack; };

// ---------- frontier worker sessions ----------
struct Session {
    pid_t pid = -1;
    int in = -1, out = -1;
    std::string write_buffer, read_buffer;
    size_t write_pos = 0;
    bool eof = false;
};

static void nonblocking(int fd) { fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK); }

static Session spawn(const std::vector<std::string> & prefix, const std::string & index,
                     const std::string & cwd, const std::string & log) {
    int to_child[2], from_child[2];
    // Close-on-exec: a later worker must not inherit (and hold open) an earlier worker's pipes.
    if (pipe2(to_child, O_CLOEXEC) || pipe2(from_child, O_CLOEXEC)) fail("cannot create pipes");
    pid_t pid = fork();
    if (pid < 0) fail("cannot fork");
    if (pid == 0) {
        int err = ::open(log.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0644);
        if (err < 0 || dup2(to_child[0], 0) < 0 || dup2(from_child[1], 1) < 0 || dup2(err, 2) < 0) _exit(127);
        for (int fd : {to_child[0], to_child[1], from_child[0], from_child[1], err}) ::close(fd);
        if (!cwd.empty() && chdir(cwd.c_str())) _exit(127);
        std::vector<std::string> args(prefix);
        args.push_back("--session");
        args.push_back(index);
        std::vector<char *> argv;
        for (auto & a : args) argv.push_back(a.data());
        argv.push_back(nullptr);
        execv(argv[0], argv.data());
        _exit(127);
    }
    ::close(to_child[0]); ::close(from_child[1]);
    Session s;
    s.pid = pid; s.in = to_child[1]; s.out = from_child[0];
    nonblocking(s.in); nonblocking(s.out);
    return s;
}

// ---------- coordinator state (one chunk) ----------
struct Endpoint {
    int64_t endpoint, start, length, begin, stop;
    int64_t seen = 0, expected = 0, last_record = -1, last_position = -1, last_local = -1;
};

struct Key { Tail tail; int64_t local; };      // previous occurrence: (suffix, local ordinal)
static bool key_less(const Key & a, const Key & b) {
    int c = compare_tails(a.tail, b.tail);
    return c < 0 || (c == 0 && a.local < b.local);
}
struct Order { Tail tail; uint64_t record; };   // global suffix order: (suffix, global ordinal)
static bool order_less(const Order & a, const Order & b) {
    int c = compare_tails(a.tail, b.tail);
    return c < 0 || (c == 0 && a.record < b.record);
}

struct Occurrence { int part; int64_t local, position; uint64_t record; };

struct PartAnswer {
    std::vector<Endpoint> endpoints;
    bool complete = false, terminal = false, ack = false;
    int64_t next_endpoint = 0;
    int64_t bytes = 0;
    std::string bitscore, evalue, decision;
    double bitscore_value = 0, evalue_value = 0;
    std::optional<Key> previous;  // L: running previous key of this part
};

struct Round {
    char kind;
    std::string key, sequence;
    int64_t offset = 0, count = 0;
    std::vector<PartAnswer> parts;
    std::vector<Occurrence> occurrences;
    std::vector<std::optional<Key>> * previous = nullptr;  // L: per part, the last listed key of this listing
};

struct Node { int round; int64_t endpoint, start, length; int64_t samelen = -1, next = -1; };

struct Candidate {
    int64_t id, priority; std::string sequence; int64_t num_mm, diff, last_mm, matchlen; bool checked; int64_t fragment;
};
struct CandidateOrder {  // ORDER BY priority DESC, id
    bool operator()(const Candidate & a, const Candidate & b) const {
        return a.priority != b.priority ? a.priority > b.priority : a.id < b.id;
    }
};

struct Fragment { int64_t ordinal, score; std::string sequence; std::vector<std::pair<int64_t, int64_t>> masks; };

struct Object {
    int64_t ordinal = 0;
    std::string id, query_length;  // query_length: native text, empty for short objects
    int64_t diagonal[256] = {0};
    std::vector<std::pair<char, int64_t>> substitutions[256];
    std::vector<Fragment> fragments;
    std::set<Candidate, CandidateOrder> queue;
    std::vector<int> rounds;
    std::vector<int> pending;  // the rounds this object waits for (v5: several B requests at once)
};

struct Result {
    std::string status = "U"; uint64_t taxid = 0; int64_t metric = 0, latent = 0, interval_count = 0;
    std::string bitscore = "-", evalue = "-";
    std::vector<std::string> words;  // --defer-listing: words whose occurrences are still to be listed
};

// A minimal coroutine: an object's search suspends at each request and resumes
// after every part answered it (greedy_replay._Replay.object as a generator).
struct Task {
    struct promise_type {
        Result result;
        std::exception_ptr error;
        Task get_return_object() { return Task{std::coroutine_handle<promise_type>::from_promise(*this)}; }
        std::suspend_always initial_suspend() noexcept { return {}; }
        std::suspend_always final_suspend() noexcept { return {}; }
        void return_value(Result value) { result = std::move(value); }
        void unhandled_exception() { error = std::current_exception(); }
    };
    std::coroutine_handle<promise_type> handle;
    Task(Task && other) noexcept : handle(std::exchange(other.handle, {})) {}
    explicit Task(std::coroutine_handle<promise_type> h) : handle(h) {}
    ~Task() { if (handle) handle.destroy(); }
};

struct Ask {
    Object & object; int round;
    bool await_ready() const noexcept { return false; }
    void await_suspend(std::coroutine_handle<>) const { object.pending.assign(1, round); }
    int await_resume() const noexcept { return round; }
};

// v5: several requests whose answers decide nothing between them (the B checks of
// one popped candidate) wait together, so they reach the parts in one batch instead of
// one round trip each. Each part still gets the same requests in the same order.
struct AskAll {
    Object & object; std::vector<int> rounds;
    bool await_ready() const noexcept { return false; }
    void await_suspend(std::coroutine_handle<>) { object.pending = std::move(rounds); }
    void await_resume() const noexcept {}
};

struct Coordinator {
    std::vector<PartSpec> parts;
    std::vector<Session> sessions;
    Taxonomy taxonomy;
    Limits limits;
    Profile profile;
    int64_t listing_page = 64, width = 256, db_length = 0;
    // Greedy by levels: a per-object floor b0 <= b* under the cutoff. Kaiju
    // 1.10.3 processes exactly the candidates with key >= b*, so a cutoff of
    // max(best, b0) gives the same answers (docs/greedy_low_memory_design.md)
    // while every request stays inside the precomputed level tables.
    std::unordered_map<std::string, int64_t> floors;
    bool defer_listing = false;
    // Oracle mode (Greedy by levels): no part sessions. A/B/T are answered from the
    // all-parts folds of the level passes (one virtual part: longest per endpoint,
    // "exists in any part"), L from each part's own listing rows, N/V computed here
    // exactly as the worker does. Every synthesized row still goes through
    // ingest_line, so all answer checks stay in force.
    bool oracle = false;
    std::vector<std::pair<std::string, std::string>> level_files;  // (requests, fold) of A/B/T passes
    std::vector<std::string> listing_requests_files;               // L requests; rows per part: FILE.<part>
    LevelTable<std::string> oracle_values;                         // "A\tseq" -> "l0,l1,..."; B -> 0/1; T -> length
    std::unordered_map<std::string, std::vector<std::string>> oracle_listings;  // "L\tw\tskip\tcount" -> rows per part
    // chunk counters
    std::vector<Round> rounds;
    std::vector<Node> nodes;
    int64_t candidates = 0, listing_requests = 0, listed_occurrences = 0, insertion = 0;

    // --- requests ---------------------------------------------------------------
    Ask ask(Object & o, char kind, const std::string & sequence, int64_t offset = 0, int64_t count = 0,
            std::vector<std::optional<Key>> * previous = nullptr) {
        return Ask{o, open_round(o, kind, sequence, offset, count, previous)};
    }

    // One request of the object, answered by the next pump (ask, or AskAll for several).
    int open_round(Object & o, char kind, const std::string & sequence, int64_t offset = 0, int64_t count = 0,
                   std::vector<std::optional<Key>> * previous = nullptr) {
        if ((int64_t)rounds.size() >= limits.max_rounds) fail("Greedy request limit exceeded; search was not truncated");
        char key[16];
        std::snprintf(key, sizeof key, "q%08zu", rounds.size());
        Round r;
        r.kind = kind; r.key = key; r.sequence = sequence; r.offset = offset; r.count = count; r.previous = previous;
        r.parts.resize(oracle && kind != 'L' ? 1 : parts.size());
        for (auto & p : r.parts) p.next_endpoint = (int64_t)sequence.size() - 1;
        if (kind == 'L') {
            ++listing_requests;
            for (size_t p = 0; p < parts.size(); ++p) r.parts[p].previous = (*previous)[p];
        }
        rounds.push_back(std::move(r));
        o.rounds.push_back((int)rounds.size() - 1);
        return (int)rounds.size() - 1;
    }

    std::string request_line(const Round & r, const Object & o) const {
        std::string line(1, r.kind);
        line += '\t'; line += r.key; line += '\t'; line += r.sequence;
        if (r.kind == 'T') line += "\t" + std::to_string(r.offset);
        else if (r.kind == 'L') line += "\t" + std::to_string(r.offset) + "\t" + std::to_string(r.count);
        else if (r.kind == 'V') line += "\t" + o.query_length + "\t" + std::to_string(db_length) + "\t" + profile.max_evalue;
        return line + "\n";
    }

    // --- answers (greedy_replay._Replay.ingest, v3) ------------------------------
    // The open endpoint closes at the next E or Z row (endpoint_complete).
    static void close_endpoint(Round & r, int part) {
        PartAnswer & a = r.parts[(size_t)part];
        if (a.endpoints.empty()) return;
        const Endpoint & e = a.endpoints.back();
        if (e.seen != e.expected) fail("Incomplete native suffix interval");
        if (r.kind == 'L') (*r.previous)[(size_t)part] = a.previous;
    }

    void ingest_line(int part, Round & r, std::string_view raw) {
        PartAnswer & a = r.parts[part];
        for (char c : raw) if ((unsigned char)c > 127) fail("non-ASCII native answer row");
        std::string_view line = raw;
        while (!line.empty() && (line.back() == '\n' || line.back() == '\r')) line.remove_suffix(1);
        auto f = split(line);
        if (f.size() < 2 || f[1] != r.key || a.terminal) fail("Unknown response or rows after native completion");
        const Pack & pack = parts[part].pack;
        int64_t bwt_length = parts[part].residues + parts[part].records;
        int64_t length = (int64_t)r.sequence.size();
        if (f[0] == "Z") {
            if (f.size() != 2) fail("Malformed native completion");
            close_endpoint(r, part);
            a.terminal = true;
            if ((r.kind == 'N' || r.kind == 'V') && !a.complete) fail("Missing explicit native response/endpoint/completion");
            if ((r.kind == 'A' || r.kind == 'B' || r.kind == 'T' || r.kind == 'L') && a.next_endpoint != -1)
                fail("Missing explicit native response/endpoint/completion");
        } else if (f[0] == "N") {
            if (r.kind != 'N' || f.size() != 2 || a.complete) fail("Malformed/repeated object acknowledgement");
            a.ack = a.complete = true;
        } else if (f[0] == "V") {
            if (r.kind != 'V' || f.size() != 5 || a.complete || (f[4] != "accept" && f[4] != "reject"))
                fail("Malformed/repeated native E-value result");
            std::string b(f[2]), e(f[3]);
            char * end = nullptr;
            a.bitscore_value = std::strtod(b.c_str(), &end);
            if (b.empty() || *end) fail("Invalid native E-value");
            a.evalue_value = std::strtod(e.c_str(), &end);
            if (e.empty() || *end) fail("Invalid native E-value");
            if (!std::isfinite(a.bitscore_value) || !std::isfinite(a.evalue_value) || a.evalue_value < 0) fail("Invalid native E-value");
            a.bitscore = b; a.evalue = e; a.decision = std::string(f[4]);
            a.complete = true;
        } else if (f[0] == "E") {
            if ((r.kind != 'A' && r.kind != 'B' && r.kind != 'T' && r.kind != 'L') || f.size() != 7) fail("Malformed native endpoint");
            close_endpoint(r, part);
            Endpoint e{};
            e.endpoint = integer(f[2], "frontier endpoint"); e.start = integer(f[3], "frontier endpoint");
            e.length = integer(f[4], "frontier endpoint"); e.begin = integer(f[5], "frontier endpoint");
            e.stop = integer(f[6], "frontier endpoint");
            if (e.endpoint != a.next_endpoint || e.start + e.length != e.endpoint + 1 || e.start > e.endpoint + 1
                || !(0 <= e.begin && e.begin <= e.stop && e.stop <= bwt_length) || (e.length == 0 && e.begin != e.stop))
                fail("Invalid/nonsequential native endpoint or interval");
            if (r.kind == 'A' && !e.length) fail("Stock exhaustive endpoint has positive nominal length");
            if (((r.kind == 'B' || r.kind == 'L') && e.length != 0 && e.length != length)
                || (r.kind == 'T' && e.length && e.length < r.offset))
                fail("Native seed offset/length differs");
            int64_t rows = 0;  // v3: A/B/T list no occurrences; L lists exactly the requested page
            if (r.kind == 'L') rows = std::max<int64_t>(0, std::min(r.count, e.stop - e.begin - r.offset));
            e.expected = rows;
            if (r.kind != 'L') a.previous.reset();  // only an L listing continues earlier pages
            a.endpoints.push_back(e);
            a.next_endpoint = r.kind == 'A' ? a.next_endpoint - 1 : -1;
        } else if (f[0] == "S") {
            if ((r.kind != 'A' && r.kind != 'B' && r.kind != 'T' && r.kind != 'L') || f.size() != 6) fail("Malformed native suffix occurrence");
            int64_t endpoint = integer(f[2], "frontier suffix"), local = integer(f[3], "frontier suffix"),
                    position = integer(f[4], "frontier suffix");
            if (a.endpoints.empty() || endpoint != a.endpoints.back().endpoint) fail("Suffix outside its current native interval");
            Endpoint & e = a.endpoints.back();
            if (local < 0 || local >= pack.records) fail("Suffix ordinal/header/content differs from prepared provenance");
            Tail suffix;
            {
                auto [start, end] = pack.span(local);
                if ((uint64_t)position > end - start) fail("Suffix ordinal/header/content differs from prepared provenance");
                suffix = Tail{pack.text, start + (uint64_t)position, end - start - (uint64_t)position};
            }
            // the first e.length letters of the suffix are the seed (position + e.length fits the record)
            if (e.seen >= e.expected || f[5] != pack.token(local) || position + e.length > pack.length(local)
                || [&] {
                       std::string_view seed = std::string_view(r.sequence).substr((size_t)e.start, (size_t)(endpoint + 1 - e.start));
                       return (size_t)e.length != seed.size() || !tail_starts_with(suffix, seed);
                   }())
                fail("Suffix ordinal/header/content differs from prepared provenance");
            Key key{suffix, local};
            // each occurrence once: the next one is larger, never the same again
            if (a.previous && !key_less(*a.previous, key)) fail("Native local suffix stream is outside stock order");
            uint64_t ordinal = pack.ordinal(local);
            r.occurrences.push_back(Occurrence{part, local, position, ordinal});
            ++e.seen;
            e.last_record = (int64_t)ordinal; e.last_position = position; e.last_local = local;
            a.previous = key;
            if (r.kind == 'L') ++listed_occurrences;
        } else {
            fail("Unsupported native Greedy response row");
        }
    }

    // Send the batch's requests to every part in one write each; read and check
    // every answer (parts in parallel, each in request order).
    void pump(const std::vector<std::pair<int, const Object *>> & batch) {
        std::string lines;
        for (auto & [round, object] : batch) lines += request_line(rounds[round], *object);
        std::vector<size_t> next(sessions.size(), 0);  // index in batch of the answer being read
        for (auto & s : sessions) { s.write_buffer = lines; s.write_pos = 0; }
        size_t open = sessions.size();
        std::vector<pollfd> fds;
        char buffer[1 << 16];
        while (open) {
            fds.clear();
            std::vector<std::pair<int, bool>> owners;  // (part, is_write)
            for (size_t p = 0; p < sessions.size(); ++p) {
                Session & s = sessions[p];
                if (s.write_pos < s.write_buffer.size()) { fds.push_back({s.in, POLLOUT, 0}); owners.push_back({(int)p, true}); }
                if (next[p] < batch.size()) { fds.push_back({s.out, POLLIN, 0}); owners.push_back({(int)p, false}); }
            }
            if (poll(fds.data(), fds.size(), -1) < 0) {
                if (errno == EINTR) continue;
                fail("poll failed");
            }
            for (size_t i = 0; i < fds.size(); ++i) {
                if (!fds[i].revents) continue;
                int p = owners[i].first;
                Session & s = sessions[(size_t)p];
                if (owners[i].second) {
                    ssize_t n = write(s.in, s.write_buffer.data() + s.write_pos, s.write_buffer.size() - s.write_pos);
                    if (n < 0 && errno != EAGAIN && errno != EINTR) fail("Session engine stopped accepting requests");
                    if (n > 0) s.write_pos += (size_t)n;
                    continue;
                }
                ssize_t n = read(s.out, buffer, sizeof buffer);
                if (n < 0) {
                    if (errno == EAGAIN || errno == EINTR) continue;
                    fail("cannot read a frontier session");
                }
                if (n == 0) fail("Session engine closed its output before a complete answer (part " + parts[(size_t)p].id + ")");
                s.read_buffer.append(buffer, (size_t)n);
                size_t start = 0, end;
                while ((end = s.read_buffer.find('\n', start)) != std::string::npos) {
                    if ((int64_t)(end + 1 - start) > limits.max_line_bytes) fail("Session engine line exceeds its explicit limit");
                    if (next[p] >= batch.size()) fail("Session engine wrote data after its completion row");
                    Round & r = rounds[batch[next[p]].first];
                    PartAnswer & a = r.parts[(size_t)p];
                    a.bytes += (int64_t)(end + 1 - start);
                    if (a.bytes > limits.max_response_bytes) fail("Native Greedy response exceeds explicit byte limit; no truncation");
                    ingest_line(p, r, std::string_view(s.read_buffer).substr(start, end + 1 - start));
                    start = end + 1;
                    if (a.terminal && ++next[p] == batch.size()) --open;
                }
                s.read_buffer.erase(0, start);
                if ((int64_t)s.read_buffer.size() > limits.max_line_bytes) fail("Session engine line exceeds its explicit limit");
                if (next[p] >= batch.size() && !s.read_buffer.empty()) fail("Session engine wrote data after its completion row");
            }
        }
    }

    // --- oracle answers (Greedy by levels) ----------------------------------------
    // Level files are written chunk by chunk in the order the chunks are replayed, so
    // one forward cursor per file reads each chunk's block once (no re-reading).
    struct Cursor {
        std::ifstream requests;
        std::vector<std::ifstream> values;  // fold, or one row file per part (listing)
        std::string line;                   // the next unread request row, CHUNK<TAB>KEY
        size_t tab = 0;
        bool done = false;
        std::string_view chunk() const { return std::string_view(line).substr(0, tab); }
        std::string key() const { return line.substr(tab + 1); }
        void advance() {
            if (!next_row(requests, line)) {
                // the end of the file ends the rows, a read error fails
                if (requests.bad() || !requests.eof()) fail("Level request read failed");
                done = true;
                return;
            }
            tab = line.find('\t');
            if (tab == std::string::npos) fail("Malformed level request row");
        }
        void open(const std::string & path, const std::vector<std::string> & value_paths) {
            requests.open(path);
            if (!requests) fail("cannot read level requests " + path);
            for (auto & v : value_paths) {
                values.emplace_back(v);
                if (!values.back()) fail("cannot read level values " + v);
            }
            advance();
        }
    };
    std::vector<std::unique_ptr<Cursor>> level_cursors, listing_cursors;
    std::string last_chunk;

    PackReads pack_reads;

    // The pages of the pack this chunk's listed occurrences are checked and ordered by, first the arrays a
    // record's number points into, then the residues and the name they lead to. Only advice: a row it cannot read
    // is left out here, and ingest_line refuses it when the replay asks for it. A chunk that lists very many is read
    // ahead LISTED_AT_ONCE at a time, so what is noted here stays within a few tens of MiB.
    static constexpr size_t LISTED_AT_ONCE = 1u << 18;
    void read_listed_ahead() {
        std::vector<std::vector<std::pair<uint64_t, uint64_t>>> listed(parts.size());  // local record, position
        size_t noted = 0;
        for (auto & entry : oracle_listings)
            for (size_t p = 0; p < parts.size() && p < entry.second.size(); ++p) {
                std::string_view rows = entry.second[p];
                while (!rows.empty()) {
                    size_t end = rows.find('\x1e');
                    std::string_view row = rows.substr(0, end), f[3];
                    rows.remove_prefix(end == std::string_view::npos ? rows.size() : end + 1);
                    if (row.empty() || row[0] != 'S') continue;  // S, endpoint, local record, position, name
                    size_t from = 0, n = 0;
                    for (; n < 3; ++n) {
                        size_t tab = row.find('\t', from);
                        if (tab == std::string_view::npos) break;
                        size_t next = row.find('\t', tab + 1);
                        f[n] = row.substr(tab + 1, (next == std::string_view::npos ? row.size() : next) - tab - 1);
                        from = tab + 1;
                    }
                    uint64_t local = 0, position = 0;
                    if (n < 3 || !plain_number(f[1], local) || !plain_number(f[2], position)) continue;
                    if (local >= (uint64_t)parts[p].pack.records) continue;
                    listed[p].push_back({local, position});
                    if (++noted == LISTED_AT_ONCE) {
                        ask_listed(listed);
                        for (auto & places : listed) places.clear();
                        noted = 0;
                    }
                }
            }
        ask_listed(listed);
    }
    void ask_listed(const std::vector<std::vector<std::pair<uint64_t, uint64_t>>> & listed) {
        for (size_t p = 0; p < parts.size(); ++p) {
            const Pack & k = parts[p].pack;
            for (auto & [local, position] : listed[p]) {
                pack_reads.want(k.off.data, k.off.size, 8 * local, 16);
                pack_reads.want(k.noff.data, k.noff.size, 8 * local, 16);
                pack_reads.want(k.ord.data, k.ord.size, 8 * local, 8);
                pack_reads.want(k.tax.data, k.tax.size, 8 * local, 8);
            }
        }
        pack_reads.ask();
        for (size_t p = 0; p < parts.size(); ++p) {
            const Pack & k = parts[p].pack;
            for (auto & [local, position] : listed[p]) {
                const uint64_t start = Pack::at(k.off, (int64_t)local), end = Pack::at(k.off, (int64_t)local + 1),
                               name = Pack::at(k.noff, (int64_t)local), name_end = Pack::at(k.noff, (int64_t)local + 1);
                if (end >= start && position <= end - start) {
                    auto [at, n] = residue_bytes(k.text, start + position, std::min<uint64_t>(end - start - position, LAST_BLOCK));
                    pack_reads.want(k.seq.data, k.seq.size, at, n);
                }
                if (name_end > name) pack_reads.want(k.names.data, k.names.size, name, name_end - name);
            }
        }
        pack_reads.ask();
    }

    void load_oracle(const std::string & chunk) {
        if (!last_chunk.empty() && chunk <= last_chunk) fail("Oracle chunks must arrive in level-file order");
        last_chunk = chunk;
        if (level_cursors.empty() && listing_cursors.empty()) {
            for (auto & [requests, fold] : level_files) {
                level_cursors.push_back(std::make_unique<Cursor>());
                level_cursors.back()->open(requests, {fold});
            }
            for (auto & requests : listing_requests_files) {
                std::vector<std::string> rows;
                for (auto & part : parts) rows.push_back(requests + "." + part.id);
                listing_cursors.push_back(std::make_unique<Cursor>());
                listing_cursors.back()->open(requests, rows);
            }
        }
        // given back, not only emptied (a large chunk's bucket array stayed otherwise)
        const size_t expected = oracle_values.size();  // sized as the chunk before
        oracle_values = LevelTable<std::string>();     // given back before the next one is allocated
        oracle_values = LevelTable<std::string>(expected);
        std::unordered_map<std::string, std::vector<std::string>>().swap(oracle_listings);
        auto take = [&](Cursor & c, auto && store) {
            while (!c.done && c.chunk() <= chunk) {
                if (c.chunk() == chunk) {
                    std::vector<std::string> values(c.values.size());
                    for (size_t i = 0; i < c.values.size(); ++i)
                        if (!next_row(c.values[i], values[i])) fail("Level values are shorter than their requests");
                    store(c.key(), std::move(values));
                } else {
                    // a row of an earlier chunk (a session that replays a later range of
                    // chunks passes all of theirs) is skipped without copying it; ignore()
                    // fails exactly where getline() would (nothing left to read, a read error)
                    for (auto & v : c.values) if (!skip_row(v)) fail("Level values are shorter than their requests");
                }
                c.advance();
            }
        };
        for (auto & c : level_cursors)
            take(*c, [&](const std::string & key, std::vector<std::string> values) {
                if (key[0] == 'b') {   // one row per candidate, one 0/1 per substitution
                    expand_b_row(key, values[0], [&](std::string expanded, bool exists) {
                        oracle_values[std::move(expanded)] = exists ? "1" : "0";
                    });
                } else oracle_values[key] = std::move(values[0]);
            });
        for (auto & c : listing_cursors)
            take(*c, [&](const std::string & key, std::vector<std::string> values) { oracle_listings[key] = std::move(values); });
        if (pack_reads.pages() && !oracle_listings.empty()) read_listed_ahead();
    }

    const std::string & oracle_value(const std::string & key) const {
        const std::string * found = oracle_values.find(key);
        if (!found) fail("Greedy request outside the level tables: " + key.substr(0, 80));
        return *found;
    }

    void pump_oracle(const std::vector<std::pair<int, const Object *>> & batch) {
        for (auto & [round, object] : batch) {
            Round & r = rounds[(size_t)round];
            const Object & o = *object;
            std::vector<std::string> rows;  // per virtual/real part, newline-separated rows
            int64_t length = (int64_t)r.sequence.size(), last = length - 1;
            auto e_row = [&](int64_t endpoint, int64_t start, int64_t len) {
                return "E\t" + r.key + "\t" + std::to_string(endpoint) + "\t" + std::to_string(start) + "\t"
                       + std::to_string(len) + "\t0\t" + (len ? "1" : "0") + "\n";
            };
            if (r.kind == 'N') {
                ingest_line(0, r, "N\t" + r.key + "\n");
            } else if (r.kind == 'V') {
                // worker.cpp: the same constants, operations and default stream formatting
                unsigned int score = (unsigned int)std::stoul(r.sequence);
                double query_len = std::stod(o.query_length), length_db = std::stod(std::to_string(db_length)),
                       threshold = std::stod(profile.max_evalue);
                double bitscore = (0.3176 * score - (-2.009915479)) / 0.6931471805;
                double evalue = length_db * query_len * pow(2, -1 * bitscore);
                std::ostringstream out;
                out << "V\t" << r.key << '\t' << bitscore << '\t' << evalue << '\t'
                    << (evalue > threshold ? "reject" : "accept") << '\n';
                ingest_line(0, r, out.str());
            } else if (r.kind == 'A') {
                const std::string & value = oracle_value("A\t" + r.sequence);
                std::vector<int64_t> lengths;
                for (auto field : split(value, ',')) lengths.push_back(integer(field, "fold length"));
                if ((int64_t)lengths.size() != length) fail("Level fold has another fragment length");
                for (int64_t j = last; j >= 0; --j) ingest_line(0, r, e_row(j, j - lengths[(size_t)j] + 1, lengths[(size_t)j]));
            } else if (r.kind == 'B') {
                const std::string & value = oracle_value("B\t" + r.sequence);
                bool exists = value == "1";
                if (!exists && value != "0") fail("Malformed B fold");
                ingest_line(0, r, exists ? e_row(last, 0, length) : e_row(last, last + 1, 0));
            } else if (r.kind == 'T') {
                const std::string & value = oracle_value("T\t" + r.sequence + "\t" + std::to_string(r.offset));
                int64_t len = integer(value, "fold length");
                ingest_line(0, r, len ? e_row(last, last - len + 1, len) : e_row(last, last + 1, 0));
            } else if (r.kind == 'L') {
                std::string key = "L\t" + r.sequence + "\t" + std::to_string(r.offset) + "\t" + std::to_string(r.count);
                auto found = oracle_listings.find(key);
                if (found == oracle_listings.end()) fail("Greedy listing outside the level tables: " + key.substr(0, 80));
                for (size_t p = 0; p < parts.size(); ++p) {
                    for (auto row : split(found->second[p], '\x1e')) {
                        if (row.empty()) continue;
                        std::string line(1, row[0]);
                        line += "\t" + r.key;
                        line += std::string(row.substr(1));
                        line += "\n";
                        ingest_line((int)p, r, line);
                    }
                    ingest_line((int)p, r, "Z\t" + r.key + "\n");
                }
                continue;
            } else {
                fail("Unsupported oracle request");
            }
            ingest_line(0, r, "Z\t" + r.key + "\n");
        }
    }

    // --- decisions (greedy_replay._Replay) ---------------------------------------
    std::pair<int64_t, int64_t> interval(int round, int64_t endpoint) const {
        const Round & r = rounds[(size_t)round];
        int64_t longest = -1;
        for (const PartAnswer & a : r.parts) {
            const Endpoint * found = nullptr;
            size_t index = r.kind == 'A' ? (size_t)((int64_t)r.sequence.size() - 1 - endpoint) : 0;
            if (index < a.endpoints.size() && a.endpoints[index].endpoint == endpoint) found = &a.endpoints[index];
            if (!found) fail("A global endpoint lacks a selected part");
            longest = std::max(longest, found->length);
        }
        return {endpoint - longest + 1, longest};
    }

    int64_t node(int round, int64_t endpoint, int64_t start, int64_t length) {
        if ((int64_t)nodes.size() >= limits.max_match_nodes) fail("Greedy match-node limit exceeded; no intervals were dropped");
        nodes.push_back(Node{round, endpoint, start, length});
        return (int64_t)nodes.size() - 1;
    }

    int64_t insert(int64_t base, int64_t added) {
        int64_t length = nodes[(size_t)added].length;
        if (base < 0) return added;
        if (nodes[(size_t)base].length < length) { nodes[(size_t)added].next = base; return added; }
        int64_t current = base;
        while (true) {
            const Node & row = nodes[(size_t)current];
            if (row.next >= 0 && nodes[(size_t)row.next].length >= length) current = row.next;
            else break;
        }
        Node & row = nodes[(size_t)current];
        if (row.length == length) {
            nodes[(size_t)added].samelen = row.samelen;
            nodes[(size_t)current].samelen = added;
        } else {
            nodes[(size_t)added].next = row.next;
            nodes[(size_t)current].next = added;
        }
        return base;
    }

    int64_t seeds(int round, int64_t length) {
        int64_t first = -1;
        std::optional<int64_t> current_start;
        for (int64_t endpoint = length - 1; endpoint > 5; --endpoint) {  // fixed seed length = 7
            auto [start, match_length] = interval(round, endpoint);
            if (match_length >= 7 && (!current_start || start < *current_start)) {
                first = insert(first, node(round, endpoint, start, match_length));
                current_start = start;
            }
            if (start <= 1) break;
        }
        return first;
    }

    void add(Object & o, int64_t priority, const std::string & sequence, int64_t num_mm = 0, int64_t diff = 0,
             int64_t last_mm = -1, int64_t matchlen = 0, bool checked = false, int64_t fragment = -1) {
        if (candidates >= limits.max_candidates) fail("Greedy candidate limit exceeded; queue was not truncated");
        o.queue.insert(Candidate{insertion++, priority, sequence, num_mm, diff, last_mm, matchlen, checked, fragment});
        ++candidates;
    }

    std::optional<Candidate> pop(Object & o, int64_t best) {
        if (o.queue.empty() || o.queue.begin()->priority < best) return std::nullopt;
        Candidate c = *o.queue.begin();
        o.queue.erase(o.queue.begin());
        return c;
    }

    static int64_t score(const Object & o, const std::string & sequence, int64_t diff = 0) {
        int64_t total = 0;
        for (char c : sequence) total += o.diagonal[(unsigned char)c];
        return std::max<int64_t>(0, total + diff);
    }

    bool any_interval(int round) const {  // v3: some part reports a non-empty interval
        for (const PartAnswer & a : rounds[(size_t)round].parts)
            for (const Endpoint & e : a.endpoints) if (e.stop > e.begin) return true;
        return false;
    }

    Task search(Object & o);
};

Task Coordinator::search(Object & o) {
    co_await ask(o, 'N', o.id);
    Result result;
    if (o.query_length.empty()) co_return result;
    int64_t floor = 0;
    if (!floors.empty()) {
        auto found = floors.find(o.id);
        if (found == floors.end()) fail("Greedy level floor missing for object " + o.id);
        floor = found->second;
    }
    for (const Fragment & fragment : o.fragments) add(o, fragment.score, fragment.sequence, 0, 0, -1, 0, false, fragment.ordinal);
    int64_t best = 0;
    std::vector<int64_t> chosen;
    while (true) {
        auto candidate = pop(o, std::max(best, floor));
        if (!candidate) break;
        while (!candidate->checked && candidate->fragment >= 0) {
            const Fragment * fragment = nullptr;
            for (const Fragment & f : o.fragments) if (f.ordinal == candidate->fragment) fragment = &f;
            if (!fragment) fail("Queue candidate of an unknown fragment");
            int64_t start = 0;
            bool masked = false;
            for (auto [left, right] : fragment->masks) {
                masked = true;
                std::string piece = slice(candidate->sequence, start, left);
                if ((int64_t)piece.size() > profile.min_length && score(o, piece) >= profile.min_score)
                    add(o, score(o, piece), piece, 0, 0, -1, 0, true);
                start = right + 1;
            }
            if (!masked) break;
            std::string piece = slice(candidate->sequence, start, (int64_t)candidate->sequence.size());
            if ((int64_t)piece.size() > profile.min_length && score(o, piece) >= profile.min_score)
                add(o, score(o, piece), piece, 0, 0, -1, 0, true);
            candidate = pop(o, std::max(best, floor));
            if (!candidate) break;
        }
        if (!candidate) break;
        const std::string sequence = candidate->sequence;
        const int64_t num_mm = candidate->num_mm, diff = candidate->diff, last_mm = candidate->last_mm,
                      matchlen = candidate->matchlen;
        int64_t first = -1;
        if (num_mm) {
            int round = co_await ask(o, 'T', sequence, matchlen);
            auto [start, length] = interval(round, (int64_t)sequence.size() - 1);
            int64_t minimum = num_mm == profile.mismatches ? profile.min_length : matchlen;
            if (length >= minimum) first = node(round, (int64_t)sequence.size() - 1, start, length);
        } else {
            int round = co_await ask(o, 'A', sequence);
            first = seeds(round, (int64_t)sequence.size());
        }
        if (first < 0) continue;
        if (profile.mismatches > 0 && num_mm < profile.mismatches) {
            // v5: every B check of this candidate is known before any of its answers: the
            // chain of nodes, the substitution order, best and floor do not change until the
            // evaluations below. So they are sent together and their answers taken in the same
            // order, giving the same queue (ids, priorities) as one round trip per check.
            // A variant keeps where it differs, not its text: the prefix is cut again only for a positive answer
            // (holding every modified prefix of a long fragment could take gigabytes).
            struct Variant { int round; int32_t value; int64_t prefix, position, child_diff, matchlen; char replacement; };
            std::vector<Variant> variants;
            for (int64_t current = first; current >= 0;) {
                const Node row = nodes[(size_t)current];
                if (!(row.start <= 0 || row.endpoint + 1 < profile.min_length)) {
                    int64_t position = row.start - 1;
                    if (last_mm >= 0 && position >= last_mm) fail("Mismatch order differs from pinned native source");
                    std::string prefix = sequence.substr(0, (size_t)(row.endpoint + 1));
                    char original = sequence[(size_t)position];
                    uint32_t unsigned_score = (uint32_t)(score(o, prefix, diff) - o.diagonal[(unsigned char)original]);
                    for (auto [replacement, substitution] : o.substitutions[(unsigned char)original]) {
                        int32_t value = (int32_t)(uint32_t)(unsigned_score + (uint32_t)substitution);
                        if (value < std::max(best, floor) || value < profile.min_score) break;
                        // the request is the modified prefix from the mismatch on: prefix[position..] with its
                        // first letter replaced
                        std::string request = prefix.substr((size_t)position);
                        request[0] = replacement;
                        int child = open_round(o, 'B', request);
                        int64_t child_diff = diff + substitution - o.diagonal[(unsigned char)replacement];
                        variants.push_back(Variant{child, value, (int64_t)prefix.size(), position, child_diff, row.length + 1,
                                                   replacement});
                    }
                }
                const Node & again = nodes[(size_t)current];
                current = again.samelen >= 0 ? again.samelen : again.next;
            }
            if (!variants.empty()) {
                std::vector<int> waiting;
                waiting.reserve(variants.size());
                for (const Variant & v : variants) waiting.push_back(v.round);
                co_await AskAll{o, std::move(waiting)};
                for (const Variant & v : variants)
                    if (any_interval(v.round)) {
                        std::string modified = sequence.substr(0, (size_t)v.prefix);
                        modified[(size_t)v.position] = v.replacement;
                        add(o, v.value, modified, num_mm + 1, v.child_diff, v.position, v.matchlen, true);
                    }
            }
        }
        if (nodes[(size_t)first].length < profile.min_length) continue;
        // evaluations: post-order over the match tree (stack as in Python)
        std::vector<std::pair<int64_t, bool>> stack{{first, false}};
        while (!stack.empty()) {
            if ((int64_t)stack.size() > limits.max_traversal_depth)
                fail("Greedy evaluation traversal depth exceeded; no matches were dropped");
            auto [current, visited] = stack.back();
            stack.pop_back();
            const Node row = nodes[(size_t)current];
            if (!visited) {
                stack.push_back({current, true});
                if (row.next >= 0 && nodes[(size_t)row.next].length >= profile.min_length) stack.push_back({row.next, false});
                if (row.samelen >= 0) stack.push_back({row.samelen, false});
                continue;
            }
            int64_t value = score(o, slice(sequence, row.start, row.start + row.length), diff);
            if (value < profile.min_score) continue;
            if (value > best) { best = value; chosen.clear(); }
            if (value == best && chosen.size() < 20) chosen.push_back(current);
        }
    }
    // The floor is the score of a match of this object (greedy_levels), so the best one cannot be below it. If it is,
    // the floor is another object's or a damaged one, and candidates that count were left unsearched.
    if (best < floor) fail("Greedy level floor above the best match of object " + o.id);
    result.latent = best;
    result.interval_count = (int64_t)chosen.size();
    if (chosen.empty()) co_return result;
    int evalue_round = co_await ask(o, 'V', std::to_string(best));
    const Round & v = rounds[(size_t)evalue_round];
    for (const PartAnswer & a : v.parts)
        if (a.bitscore_value != v.parts[0].bitscore_value || a.evalue_value != v.parts[0].evalue_value || a.decision != v.parts[0].decision)
            fail("Native E-value answers differ between parts");
    result.bitscore = v.parts[0].bitscore;
    result.evalue = v.parts[0].evalue;
    if (v.parts[0].decision == "reject") co_return result;
    if (defer_listing) {
        for (int64_t chosen_node : chosen) {
            const Node m = nodes[(size_t)chosen_node];
            result.words.push_back(slice(rounds[(size_t)m.round].sequence, m.start, m.start + m.length));
        }
        result.status = "P";
        co_return result;
    }
    // listed_taxa: the first <=21 distinct taxa of the chosen matches in global suffix order
    std::set<uint64_t> taxids;
    bool capped = false;
    for (int64_t chosen_node : chosen) {
        if (capped || taxids.size() > 20) break;
        const Node m = nodes[(size_t)chosen_node];
        std::string word = slice(rounds[(size_t)m.round].sequence, m.start, m.start + m.length);
        std::vector<std::pair<int64_t, int64_t>> answered(parts.size(), {0, 0});
        if (!oracle)
            for (size_t p = 0; p < parts.size(); ++p)
                for (const Endpoint & e : rounds[(size_t)m.round].parts[p].endpoints)
                    if (e.endpoint == m.endpoint && e.length == m.length) answered[p] = {e.begin, e.stop};
        auto previous = std::make_unique<std::vector<std::optional<Key>>>(parts.size());
        std::vector<int> pages;
        std::optional<Order> cursor;
        int64_t skip = 0, count = listing_page;
        while (true) {
            int page = co_await ask(o, 'L', word, skip, count, previous.get());
            pages.push_back(page);
            std::optional<Order> bound;
            int64_t width = 0;
            for (size_t p = 0; p < parts.size(); ++p) {
                const Endpoint & e = rounds[(size_t)page].parts[p].endpoints.at(0);
                if (oracle && pages.size() == 1) answered[p] = {e.begin, e.stop};  // later pages must agree
                if (std::make_pair(e.begin, e.stop) != answered[p])
                    fail("Listed occurrences disagree with the part's interval answer");
                width += e.stop - e.begin;
                if (skip + e.seen < e.stop - e.begin) {
                    Order candidate{parts[p].pack.tail(e.last_local, e.last_position), (uint64_t)e.last_record};
                    if (!bound || order_less(candidate, *bound)) bound = candidate;
                }
            }
            // Kaiju 1.10.3 keeps an interval's width in an int: from 2^31 occurrences on, its own listing differs,
            // so the job is refused rather than answered otherwise (MEM's single pass does the same).
            if (width > std::numeric_limits<int32_t>::max())
                fail("a final match of object " + o.id + " has 2^31 or more occurrences: refused, as Kaiju 1.10.3 "
                     "cannot list them");
            std::vector<std::pair<Order, uint64_t>> listed;
            for (int listed_page : pages)
                for (const Occurrence & occ : rounds[(size_t)listed_page].occurrences) {
                    Order order{parts[(size_t)occ.part].pack.tail(occ.local, occ.position), occ.record};
                    if ((!cursor || order_less(*cursor, order)) && (!bound || !order_less(*bound, order)))
                        listed.push_back({order, parts[(size_t)occ.part].pack.taxid(occ.local)});
                }
            std::stable_sort(listed.begin(), listed.end(),
                             [](const auto & a, const auto & b) { return order_less(a.first, b.first); });
            for (auto & [order, taxid] : listed) {
                if (taxids.size() > 20) { capped = true; break; }
                taxids.insert(taxid);
                cursor = order;
            }
            if (capped || !bound) break;
            skip += count;
            count = std::min(count * 2, LISTING_MAX_PAGE);
        }
    }
    if (taxids.empty()) co_return result;
    result.status = "C";
    result.taxid = taxonomy.lca(taxids);
    result.metric = best;
    co_return result;
}

// ---------- chunk input (written by Python from the validated preparation) ----------
// v6: an object's score tables may be one of a chunk's numbered score sets — a TD
// row and twenty TS rows, written once, before the first object that names the set with
// its T row. They are the same for every object of one profile and were 2.2 KB of each
// object's 3.3 KB of input, which Greedy by levels holds for the whole job. The writer
// interns sets by their exact ordered contents, so objects whose tables differ name
// different sets; an object never has both its own D/S rows and a T row.
struct ScoreSet {
    int64_t diagonal[256] = {0};
    std::vector<std::pair<char, int64_t>> substitutions[256];
    bool has_diagonal = false;
    bool seen[256] = {false};
    int substitution_rows = 0;
};

static std::vector<std::unique_ptr<Object>> read_chunk(const std::string & path) {
    std::ifstream in(path);
    if (!in) fail("cannot read chunk input " + path);
    std::vector<std::unique_ptr<Object>> objects;
    std::unordered_map<int64_t, ScoreSet> sets;
    bool own_tables = false, named_set = false;  // of objects.back()
    std::string line;
    while (std::getline(in, line)) {
        if (in.eof()) fail("Chunk input ends inside a row: " + path);
        auto f = split(line);
        if (f[0] == "TD") {
            if (f.size() != 22) fail("Malformed chunk score-set diagonal row");
            ScoreSet & s = sets[integer(f[1], "score set")];
            if (s.has_diagonal) fail("Repeated chunk score-set diagonal row");
            for (int i = 0; i < 20; ++i) s.diagonal[(unsigned char)AMINO[i]] = signed_integer(f[(size_t)i + 2], "diagonal");
            s.has_diagonal = true;
            continue;
        }
        if (f[0] == "TS") {
            if (f.size() != 22 || f[2].size() != 1) fail("Malformed chunk score-set substitution row");
            ScoreSet & s = sets[integer(f[1], "score set")];
            const unsigned char aa = (unsigned char)f[2][0];
            if (s.seen[aa]) fail("Repeated chunk score-set substitution row");
            s.seen[aa] = true;
            auto & list = s.substitutions[aa];
            for (size_t i = 3; i < f.size(); ++i) {
                auto pair = split(f[i], ':');
                if (pair.size() != 2 || pair[0].size() != 1) fail("Malformed chunk substitution");
                list.push_back({pair[0][0], signed_integer(pair[1], "substitution")});
            }
            ++s.substitution_rows;
            continue;
        }
        if (f[0] == "O") {
            if (f.size() != 4) fail("Malformed chunk object row");
            auto o = std::make_unique<Object>();
            o->ordinal = integer(f[1], "object ordinal"); o->id = std::string(f[2]); o->query_length = std::string(f[3]);
            objects.push_back(std::move(o));
            own_tables = named_set = false;
            continue;
        }
        if (objects.empty()) fail("Chunk row before its object");
        Object & o = *objects.back();
        if (f[0] == "T") {
            if (f.size() != 3) fail("Malformed chunk score-set reference");
            if (f[1] != o.id) fail("Chunk score-set reference of another object");
            if (own_tables || named_set) fail("Chunk object with two score tables");
            auto it = sets.find(integer(f[2], "score set"));
            if (it == sets.end() || !it->second.has_diagonal || it->second.substitution_rows != 20)
                fail("Chunk object names an incomplete score set");
            std::copy(std::begin(it->second.diagonal), std::end(it->second.diagonal), std::begin(o.diagonal));
            for (int c = 0; c < 256; ++c) o.substitutions[c] = it->second.substitutions[c];
            named_set = true;
        } else if (f[0] == "D") {
            if (named_set) fail("Chunk object with two score tables");
            own_tables = true;
            if (f.size() != 22) fail("Malformed chunk diagonal row");
            for (int i = 0; i < 20; ++i) o.diagonal[(unsigned char)AMINO[i]] = signed_integer(f[(size_t)i + 2], "diagonal");
            if (f[1] != o.id) fail("Chunk diagonal of another object");
        } else if (f[0] == "S") {
            if (named_set) fail("Chunk object with two score tables");
            own_tables = true;
            if (f.size() != 22 || f[1].size() != 1) fail("Malformed chunk substitution row");
            auto & list = o.substitutions[(unsigned char)f[1][0]];
            for (size_t i = 3; i < f.size(); ++i) {
                auto pair = split(f[i], ':');
                if (pair.size() != 2 || pair[0].size() != 1) fail("Malformed chunk substitution");
                list.push_back({pair[0][0], signed_integer(pair[1], "substitution")});
            }
            if (f[2] != o.id) fail("Chunk substitutions of another object");
        } else if (f[0] == "F") {
            if (f.size() != 4) fail("Malformed chunk fragment row");
            o.fragments.push_back(Fragment{integer(f[1], "fragment"), signed_integer(f[2], "fragment score"), std::string(f[3]), {}});
        } else if (f[0] == "M") {
            if (f.size() != 4 || o.fragments.empty() || integer(f[1], "fragment") != o.fragments.back().ordinal)
                fail("Malformed chunk mask row");
            o.fragments.back().masks.push_back({integer(f[2], "mask"), integer(f[3], "mask")});
        } else {
            fail("Unsupported chunk input row");
        }
    }
    // a read error cut the last object short; its search would miss rows
    if (in.bad() || !in.eof()) fail("Chunk read failed: " + path);
    return objects;
}

static void write_all(int fd, const std::string & data) {
    size_t done = 0;
    while (done < data.size()) {
        ssize_t n = write(fd, data.data() + done, data.size() - done);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) fail("cannot write output");
        done += (size_t)n;
    }
}

static std::string run_chunk(Coordinator & c, const std::string & key, const std::string & path) {
    // the last chunk's state goes before this chunk's reads and level rows
    // come in, so a session holds one chunk's at a time; a replay (oracle) gives its memory back
    c.rounds.clear(); c.nodes.clear();
    if (c.oracle) {
        std::vector<Round>().swap(c.rounds);
        std::vector<Node>().swap(c.nodes);
    }
    auto objects = read_chunk(path);
    if (c.oracle) c.load_oracle(key);
    c.candidates = c.listing_requests = c.listed_occurrences = c.insertion = 0;
    std::vector<Result> results(objects.size());
    std::vector<std::unique_ptr<Task>> tasks(objects.size());
    std::deque<size_t> pending;
    for (size_t i = 0; i < objects.size(); ++i) pending.push_back(i);
    std::vector<size_t> active;
    auto finish = [&](size_t i) -> bool {  // true when the object finished its search
        auto & handle = tasks[i]->handle;
        if (handle.promise().error) std::rethrow_exception(handle.promise().error);
        if (!handle.done()) return false;
        results[i] = handle.promise().result;
        for (int r : objects[i]->rounds) { c.rounds[(size_t)r].parts.clear(); c.rounds[(size_t)r].occurrences.clear(); }
        tasks[i].reset();
        return true;
    };
    while (!pending.empty() || !active.empty()) {
        while (!pending.empty() && (int64_t)active.size() < c.width) {
            size_t i = pending.front();
            pending.pop_front();
            tasks[i] = std::make_unique<Task>(c.search(*objects[i]));
            tasks[i]->handle.resume();
            if (!finish(i)) active.push_back(i);
        }
        std::vector<std::pair<int, const Object *>> batch;
        for (size_t i : active)
            for (int round : objects[i]->pending) batch.push_back({round, objects[i].get()});
        if (c.oracle) c.pump_oracle(batch); else c.pump(batch);
        std::vector<size_t> still;
        for (size_t i : active) {
            tasks[i]->handle.resume();
            if (!finish(i)) still.push_back(i);
        }
        active.swap(still);
    }
    std::string out;
    for (size_t i = 0; i < objects.size(); ++i) {
        const Object & o = *objects[i];
        const Result & r = results[i];
        out += "R\t" + std::to_string(o.ordinal) + "\t" + o.id + "\t" + r.status + "\t" + std::to_string(r.taxid) + "\t"
             + std::to_string(r.metric) + "\t" + std::to_string(r.latent) + "\t" + r.bitscore + "\t" + r.evalue + "\t"
             + std::to_string(r.interval_count) + "\t" + std::to_string(o.rounds.size()) + "\n";
        for (const std::string & word : r.words) out += "W\t" + o.id + "\t" + word + "\n";
    }
    out += "T\t" + key + "\t" + std::to_string(c.rounds.size()) + "\t" + std::to_string(c.rounds.size() * c.parts.size()) + "\t"
         + std::to_string(c.candidates) + "\t" + std::to_string(c.listing_requests) + "\t" + std::to_string(c.listed_occurrences) + "\n";
    out += "Z\t" + key + "\n";
    return out;
}

static void read_ready(Session & s, const std::string & part) {
    std::string line;
    char ch;
    while (line.size() < 1024) {
        struct pollfd fd{s.out, POLLIN, 0};
        if (poll(&fd, 1, -1) < 0) { if (errno == EINTR) continue; fail("poll failed"); }
        ssize_t n = read(s.out, &ch, 1);
        if (n < 0 && (errno == EAGAIN || errno == EINTR)) continue;
        if (n <= 0) fail("Frontier session of part " + part + " exited before it was ready");
        line += ch;
        if (ch == '\n') break;
    }
    if (line != FRONTIER_READY) fail("Frontier session of part " + part + " did not report readiness");
}

static void close_session(Session & s, const std::string & part) {
    ::close(s.in);
    char buffer[256];
    while (true) {
        struct pollfd fd{s.out, POLLIN, 0};
        if (poll(&fd, 1, -1) < 0) { if (errno == EINTR) continue; fail("poll failed"); }
        ssize_t n = read(s.out, buffer, sizeof buffer);
        if (n < 0 && (errno == EAGAIN || errno == EINTR)) continue;
        if (n > 0) fail("Frontier session of part " + part + " wrote data after its last answer");
        break;
    }
    ::close(s.out);
    int status = 0;
    while (waitpid(s.pid, &status, 0) < 0 && errno == EINTR) {}
    if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) fail("Frontier session of part " + part + " did not exit cleanly");
}

static int session_main(int argc, char ** argv) {
    Coordinator c;
    std::vector<std::string> prefix;
    std::string packed, nodes, cwd, logs;
    PackReads::Mode reads = PackReads::AUTOMATIC;
    for (int i = 2; i < argc; ++i) {
        std::string option = argv[i];
        if (i + 1 >= argc) fail("missing value for " + option);
        std::string value = argv[++i];
        if (option == "--packed") packed = value;
        else if (option == "--nodes") nodes = value;
        else if (option == "--frontier") prefix.push_back(value);  // repeated: argv prefix of the worker
        else if (option == "--frontier-cwd") cwd = value;
        else if (option == "--log-dir") logs = value;
        else if (option == "--pack-reads") reads = PackReads::mode_of(value);  // auto unless a check says so
        else if (option == "--part") {  // ID:RECORDS:RESIDUES:INDEX
            auto f = split(value, ':');
            if (f.size() < 4) fail("--part needs ID:RECORDS:RESIDUES:INDEX");
            PartSpec p;
            p.id = std::string(f[0]); p.records = integer(f[1], "records"); p.residues = integer(f[2], "residues");
            p.index = value.substr(f[0].size() + f[1].size() + f[2].size() + 3);
            c.parts.push_back(std::move(p));
        }
        else if (option == "--db-length") c.db_length = integer(value, "db length");
        else if (option == "--min-length") c.profile.min_length = integer(value, "min length");
        else if (option == "--min-score") c.profile.min_score = integer(value, "min score");
        else if (option == "--mismatches") c.profile.mismatches = integer(value, "mismatches");
        else if (option == "--max-evalue") c.profile.max_evalue = value;
        else if (option == "--listing-page") c.listing_page = integer(value, "listing page");
        else if (option == "--thresholds") {  // ID<TAB>FLOOR per object (Greedy by levels)
            std::ifstream in(value);
            if (!in) fail("cannot read thresholds " + value);
            std::string line;
            while (next_row(in, line)) {
                auto f = split(line);
                if (f.size() != 2) fail("Malformed threshold row");
                c.floors[std::string(f[0])] = signed_integer(f[1], "threshold");
            }
            if (in.bad() || !in.eof()) fail("Threshold read failed");
        }
        else if (option == "--defer-listing") c.defer_listing = integer(value, "defer listing") != 0;
        else if (option == "--level") {  // REQUESTS:FOLD of an A/B/T pass (oracle mode)
            size_t colon = value.rfind(':');
            if (colon == std::string::npos) fail("--level needs REQUESTS:FOLD");
            c.oracle = true;
            c.level_files.push_back({value.substr(0, colon), value.substr(colon + 1)});
        }
        else if (option == "--listing") { c.oracle = true; c.listing_requests_files.push_back(value); }
        else if (option == "--width") c.width = integer(value, "width");
        else if (option == "--max-rounds") c.limits.max_rounds = integer(value, "limit");
        else if (option == "--max-candidates") c.limits.max_candidates = integer(value, "limit");
        else if (option == "--max-match-nodes") c.limits.max_match_nodes = integer(value, "limit");
        else if (option == "--max-traversal-depth") c.limits.max_traversal_depth = integer(value, "limit");
        else if (option == "--max-response-bytes") c.limits.max_response_bytes = integer(value, "limit");
        else if (option == "--max-line-bytes") c.limits.max_line_bytes = integer(value, "limit");
        else if (option == "--max-taxonomy-depth") c.taxonomy.depth_limit = integer(value, "limit");
        else fail("unknown option " + option);
    }
    if (packed.empty() || nodes.empty() || (prefix.empty() && !c.oracle) || logs.empty() || c.parts.empty() || c.db_length <= 0
        || c.profile.max_evalue.empty() || c.width < 1 || c.listing_page < 1 || c.listing_page > LISTING_MAX_PAGE)
        fail("session needs --packed --nodes --frontier --log-dir --part --db-length --max-evalue");
    signal(SIGPIPE, SIG_IGN);
    c.taxonomy.load(nodes);
    for (auto & p : c.parts) {
        p.pack.open(packed + "/" + p.id);
        if (p.pack.records != p.records || p.pack.residues != p.residues) fail("Packed part " + p.id + " disagrees with its counts");
        p.pack.files(c.pack_reads);
    }
    c.pack_reads.begin(reads);
    if (!c.oracle) {
        for (auto & p : c.parts) c.sessions.push_back(spawn(prefix, p.index, cwd, logs + "/" + p.id + ".stderr.log"));
        for (size_t p = 0; p < c.parts.size(); ++p) read_ready(c.sessions[p], c.parts[p].id);
    }
    write_all(1, READY);
    std::string line;
    while (std::getline(std::cin, line)) {
        auto f = split(line);
        if (f.size() != 3 || f[0] != "C" || f[1].empty()) fail("Malformed coordinator request");
        write_all(1, run_chunk(c, std::string(f[1]), std::string(f[2])));
    }
    for (size_t p = 0; p < c.sessions.size(); ++p) close_session(c.sessions[p], c.parts[p].id);
    PackReads::report();
    return 0;
}

// ---------- Greedy by levels: pass helpers ----------
// feed: a pass's request file (CHUNK<TAB>KIND<TAB>PAYLOAD...) as worker request lines.
static int feed_main(const std::string & requests) {
    std::ifstream in(requests);
    if (!in) fail("cannot read requests " + requests);
    std::string line, out;
    int64_t n = 0;
    while (next_row(in, line)) {
        size_t tab = line.find('\t');
        if (tab == std::string::npos || tab + 2 >= line.size() || line[tab + 2] != '\t') fail("Malformed level request row");
        if (line[tab + 1] == 'b') {  // the B request of every letter, in order
            size_t sep = line.find('\t', tab + 3);
            if (sep == std::string::npos) fail("Malformed level request row");
            check_b_letters(line, tab + 3, sep);
            for (size_t i = tab + 3; i < sep; ++i) {
                out += "B\tq" + std::to_string(n++) + "\t";
                out += line[i];
                out.append(line, sep + 1, std::string::npos);
                out += '\n';
            }
        } else {
            out += line[tab + 1];
            out += "\tq" + std::to_string(n++) + line.substr(tab + 2) + "\n";
        }
        if (out.size() > (1 << 20)) { write_all(1, out); out.clear(); }
    }
    if (in.bad() || !in.eof()) fail("Could not read all level requests");
    write_all(1, out);
    return 0;
}

// fold reads a part's answers as strictly as the lockstep coordinator's
// ingest_line does, as far as fold can know them (not the part's BWT length): the endpoints of a
// request in order (every position from the last down for A, the last alone for B and T), each
// interval well formed, and Z only after the last of them. Taken as it is, a missing or repeated E row
// would be a valid answer (a B word "absent", a T seed of length 0) and could drop a candidate unseen.
struct LevelEndpoint { int64_t endpoint, length, begin, stop; };

// split()'s fields of an answer row without a vector per row. Empty fields are kept,
// a trailing tab included; 8 means more than 7 fields.
static size_t answer_fields(std::string_view row, std::string_view (&f)[7]) {
    for (size_t i = 0; i < 7; ++i) {
        size_t tab = row.find('\t');
        f[i] = row.substr(0, tab);
        if (tab == std::string_view::npos) return i + 1;
        row.remove_prefix(tab + 1);
    }
    return 8;
}

template <class Use>
static void read_level_answer(const std::string & id, char kind, int64_t size, int64_t offset, Use && use) {
    static std::string answer;  // fold is single-threaded: one buffer for every row
    int64_t next = size - 1;
    while (true) {
        if (!std::getline(std::cin, answer)) fail("Part worker stopped before all answers");
        std::string_view f[7];
        const size_t count = answer_fields(answer, f);
        if (count < 2 || f[1] != id) fail("Part answer out of order");
        if (f[0] == "Z") {
            if (count != 2 || next != -1) fail("Missing explicit native response/endpoint/completion");
            return;
        }
        if (f[0] != "E" || count != 7) fail("Unexpected part answer row");
        int64_t start = integer(f[3], "endpoint");
        LevelEndpoint e{integer(f[2], "endpoint"), integer(f[4], "length"),
                        integer(f[5], "interval"), integer(f[6], "interval")};
        // e.endpoint == next (a small number) is tested first, so e.endpoint + 1 cannot overflow, and
        // the length is compared without adding two numbers of the row
        if (e.endpoint != next || start > e.endpoint + 1 || e.length != e.endpoint + 1 - start
            || e.begin > e.stop || (e.length == 0 && e.begin != e.stop))
            fail("Invalid/nonsequential native endpoint or interval");
        if (kind == 'A' && !e.length) fail("Stock exhaustive endpoint has positive nominal length");
        if ((kind == 'B' && e.length != 0 && e.length != size) || (kind == 'T' && e.length && e.length < offset))
            fail("Native seed offset/length differs");
        use(e);
        next = kind == 'A' ? next - 1 : -1;
    }
}

// fold: one part's answers (worker stdout, after its ready line) to the pass's fold:
// A -> longest per endpoint "l0,l1,..", B -> 1 if the word exists, T -> longest.
// With --state, the previous fold of the same requests is combined (max / or), so the
// parts fold in any order. L passes keep each part's rows (one line per request).
static int fold_main(int argc, char ** argv) {
    // the answers come through a pipe in large blocks; C stdio synchronization made every
    // character of std::cin a call of its own (the coordinator, feed and combine keep theirs)
    std::ios::sync_with_stdio(false);
    std::cin.tie(nullptr);
    std::string requests, state, out_path;
    for (int i = 2; i + 1 < argc; i += 2) {
        std::string option = argv[i], value = argv[i + 1];
        if (option == "--requests") requests = value;
        else if (option == "--state") state = value;
        else if (option == "--out") out_path = value;
        else fail("unknown fold option " + option);
    }
    std::ifstream req(requests);
    if (!req) fail("cannot read requests " + requests);
    std::ifstream previous;
    if (!state.empty()) { previous.open(state); if (!previous) fail("cannot read fold state " + state); }
    std::ofstream out(out_path);
    if (!out) fail("cannot write fold " + out_path);
    std::string answer;
    if (!std::getline(std::cin, answer) || answer + "\n" != FRONTIER_READY) fail("Part worker did not report readiness");
    std::string line, before;
    int64_t n = 0;
    while (next_row(req, line)) {
        size_t tab = line.find('\t');
        if (tab == std::string::npos || tab + 1 >= line.size()) fail("Malformed level request row");
        char kind = line[tab + 1];
        if (kind == 'b') {  // the answers of every letter, as a B request each
            if (tab + 2 >= line.size() || line[tab + 2] != '\t') fail("Malformed level request row");
            size_t sep = line.find('\t', tab + 3);
            if (sep == std::string::npos) fail("Malformed level request row");
            check_b_letters(line, tab + 3, sep);
            std::string bits;
            int64_t size = (int64_t)(line.size() - sep);  // the letter and the suffix
            for (size_t i = tab + 3; i < sep; ++i) {
                bool exists = false;
                read_level_answer("q" + std::to_string(n++), 'B', size, size,
                                  [&](const LevelEndpoint & e) { exists = e.stop > e.begin; });
                bits += exists ? '1' : '0';
            }
            if (!state.empty()) {
                if (!next_row(previous, before)) fail("Fold state is shorter than its requests");
                if (before.size() != bits.size()) fail("Fold state of another B row");
                for (size_t i = 0; i < bits.size(); ++i) {
                    if (before[i] != '0' && before[i] != '1') fail("Malformed B fold");
                    if (before[i] == '1') bits[i] = '1';
                }
            }
            out << bits << '\n';
            continue;
        }
        if (kind != 'A' && kind != 'B' && kind != 'T' && kind != 'L') fail("Unsupported level request kind");
        if (tab + 2 >= line.size() || line[tab + 2] != '\t') fail("Malformed level request row");
        size_t end = line.find('\t', tab + 3);
        std::string payload = line.substr(tab + 3, end == std::string::npos ? std::string::npos : end - tab - 3);
        std::string id = "q" + std::to_string(n++);
        if (kind == 'L') {  // each part's rows as they came, for the listing
            if (!state.empty()) fail("An L pass keeps each part's rows: it has no fold state");
            std::string rows;
            while (true) {
                if (!std::getline(std::cin, answer)) fail("Part worker stopped before all answers");
                std::string_view f[7];
                const size_t count = answer_fields(answer, f);
                if (count < 2 || f[1] != id) fail("Part answer out of order");
                if (f[0] == "Z") break;
                if (!rows.empty()) rows += '\x1e';
                rows += answer.substr(0, 1) + answer.substr(2 + id.size());
            }
            out << rows << '\n';
            continue;
        }
        int64_t offset = (int64_t)payload.size();
        if (kind == 'T') {
            if (end == std::string::npos) fail("Malformed level request row");
            offset = integer(std::string_view(line).substr(end + 1), "seed offset");
        }
        std::vector<int64_t> longest;
        if (kind == 'A') longest.assign(payload.size(), 0);
        int64_t best = 0;
        bool exists = false;
        read_level_answer(id, kind, (int64_t)payload.size(), offset, [&](const LevelEndpoint & e) {
            if (kind == 'A') longest[(size_t)e.endpoint] = e.length;
            else if (kind == 'B') exists = e.stop > e.begin;
            else best = e.length;
        });
        if (!state.empty() && !next_row(previous, before)) fail("Fold state is shorter than its requests");
        if (kind == 'A') {
            if (!state.empty()) {
                auto f = split(before, ',');
                if (f.size() != longest.size()) fail("Fold state of another fragment");
                for (size_t i = 0; i < f.size(); ++i) longest[i] = std::max(longest[i], integer(f[i], "fold"));
            }
            for (size_t i = 0; i < longest.size(); ++i) { if (i) out << ','; out << longest[i]; }
            out << '\n';
        } else if (kind == 'B') {
            if (!state.empty() && before != "0" && before != "1") fail("Malformed B fold");
            out << ((exists || (!state.empty() && before == "1")) ? "1" : "0") << '\n';
        } else {
            if (!state.empty()) best = std::max(best, integer(before, "fold"));
            out << best << '\n';
        }
    }
    // a read error is not the end of a file
    if (req.bad() || !req.eof()) fail("Could not read all level requests");
    if (!state.empty() && std::getline(previous, before)) fail("Fold state is longer than its requests");
    if (!state.empty() && (previous.bad() || !previous.eof())) fail("Could not read all fold state");
    if (std::getline(std::cin, answer)) fail("Part worker wrote more answers than requests");
    if (std::cin.bad() || !std::cin.eof()) fail("Part answer stream failed");
    out.close();
    if (!out) fail("cannot write fold " + out_path);
    return 0;
}

// ---------- Greedy by levels: planner (mirrors results/greedy_levels.py) ----------
struct LevelValue { std::vector<int64_t> lengths; int64_t number = 0; bool exists = false; };
struct PlanCandidate { std::string seq; int64_t priority, num_mm, diff, matchlen; };
struct PlanNode { int64_t endpoint, start, length; };

static std::vector<PlanNode> plan_seeds(const std::vector<int64_t> & lengths) {
    std::vector<PlanNode> nodes;
    std::optional<int64_t> current;
    for (int64_t endpoint = (int64_t)lengths.size() - 1; endpoint > 5; --endpoint) {
        int64_t longest = lengths[(size_t)endpoint], start = endpoint - longest + 1;
        if (longest >= 7 && (!current || start < *current)) { nodes.push_back({endpoint, start, longest}); current = start; }
        if (start <= 1) break;
    }
    return nodes;
}

static std::vector<PlanNode> plan_chain(const std::vector<PlanNode> & nodes) {
    std::vector<int64_t> lengths;
    for (auto & n : nodes) if (std::find(lengths.begin(), lengths.end(), n.length) == lengths.end()) lengths.push_back(n.length);
    std::sort(lengths.rbegin(), lengths.rend());
    std::vector<PlanNode> visited;
    for (int64_t length : lengths) {
        std::vector<PlanNode> group;
        for (auto & n : nodes) if (n.length == length) group.push_back(n);
        visited.push_back(group[0]);
        for (size_t i = group.size(); i-- > 1;) visited.push_back(group[i]);
        if (group.size() > 1) break;
    }
    return visited;
}

static int64_t plan_score(const Object & o, std::string_view seq, int64_t diff = 0) {
    int64_t total = 0;
    for (char c : seq) total += o.diagonal[(unsigned char)c];
    return std::max<int64_t>(0, total + diff);
}

struct PlanProfile { int64_t min_length = 11, min_score = 65, mismatches = 3; };

static std::vector<std::pair<std::string, int64_t>> plan_level0(const Object & o, const PlanProfile & profile) {
    std::vector<std::pair<std::string, int64_t>> out;
    for (const Fragment & f : o.fragments) {
        if (f.masks.empty()) { out.push_back({f.sequence, f.score}); continue; }
        int64_t start = 0;
        auto masks = f.masks;
        masks.push_back({(int64_t)f.sequence.size(), -1});
        for (auto [left, right] : masks) {
            std::string piece = slice(f.sequence, start, left);
            if ((int64_t)piece.size() > profile.min_length && plan_score(o, piece) >= profile.min_score)
                out.push_back({piece, plan_score(o, piece)});
            if (right >= 0) start = right + 1;
        }
    }
    return out;
}

struct PlanChild { PlanCandidate c; std::string b_key, t_key; };

static std::vector<PlanChild> plan_children(const Object & o, const PlanCandidate & cand, const std::vector<PlanNode> & nodes,
                                            int64_t floor, const PlanProfile & profile) {
    std::vector<PlanChild> out;
    auto walk = cand.num_mm == 0 ? plan_chain(nodes) : nodes;
    for (auto & n : walk) {
        if (n.start <= 0 || n.endpoint + 1 < profile.min_length) continue;
        int64_t position = n.start - 1;
        std::string prefix = cand.seq.substr(0, (size_t)(n.endpoint + 1));
        char original = cand.seq[(size_t)position];
        uint32_t unsigned_score = (uint32_t)(plan_score(o, prefix, cand.diff) - o.diagonal[(unsigned char)original]);
        for (auto [replacement, substitution] : o.substitutions[(unsigned char)original]) {
            int32_t value = (int32_t)(uint32_t)(unsigned_score + (uint32_t)substitution);
            if (value < floor || value < profile.min_score) break;
            std::string modified = prefix;
            modified[(size_t)position] = replacement;
            PlanChild child{{modified, value, cand.num_mm + 1, cand.diff + substitution - o.diagonal[(unsigned char)replacement],
                             n.length + 1}, "B\t" + modified.substr((size_t)position),
                            "T\t" + modified + "\t" + std::to_string(n.length + 1)};
            out.push_back(std::move(child));
        }
    }
    return out;
}

static const LevelValue & plan_value(const LevelTable<LevelValue> & values, const std::string & key) {
    const LevelValue * found = values.find(key);
    if (!found) fail("Level planner lacks an earlier answer: " + key.substr(0, 80));
    return *found;
}

// Keys of `stage` for one object (and its floor), from the earlier stages' folds.
static std::vector<std::string> plan_object(const Object & o, const PlanProfile & profile,
                                            const LevelTable<LevelValue> & values,
                                            const std::string & stage, int64_t & floor) {
    std::vector<std::string> keys;
    auto zero = plan_level0(o, profile);
    if (stage == "A") { for (auto & [seq, _] : zero) keys.push_back("A\t" + seq); return keys; }
    int64_t best = 0;
    std::vector<std::pair<PlanCandidate, std::vector<PlanNode>>> level;
    for (auto & [seq, priority] : zero) {
        auto nodes = plan_seeds(plan_value(values, "A\t" + seq).lengths);
        for (auto & n : nodes)
            if (n.length >= profile.min_length) {
                int64_t value = plan_score(o, std::string_view(seq).substr((size_t)n.start, (size_t)n.length));
                if (value >= profile.min_score) best = std::max(best, value);
            }
        level.push_back({PlanCandidate{seq, priority, 0, 0, 0}, std::move(nodes)});
    }
    floor = best;
    if (stage == "F") return keys;
    int64_t target = integer(stage.substr(0, stage.size() - 1), "stage");
    char kind = stage.back();
    for (int64_t depth = 1; depth <= target; ++depth) {
        std::vector<PlanChild> pending;
        for (auto & [cand, nodes] : level)
            if (cand.priority >= floor)
                for (auto & child : plan_children(o, cand, nodes, floor, profile)) pending.push_back(std::move(child));
        if (depth == target && kind == 'B') { for (auto & c : pending) keys.push_back(c.b_key); return keys; }
        std::vector<PlanChild> valid;
        for (auto & c : pending) if (plan_value(values, c.b_key).exists) valid.push_back(std::move(c));
        if (depth == target) { for (auto & c : valid) keys.push_back(c.t_key); return keys; }
        level.clear();
        for (auto & c : valid) {
            int64_t longest = plan_value(values, c.t_key).number;
            int64_t minimum = c.c.num_mm == profile.mismatches ? profile.min_length : c.c.matchlen;
            int64_t last = (int64_t)c.c.seq.size() - 1;
            if (longest > last + 1) fail("Level fold length outside its sequence");
            std::vector<PlanNode> nodes;
            if (longest >= minimum) nodes.push_back({last, last - longest + 1, longest});
            level.push_back({c.c, std::move(nodes)});
        }
    }
    fail("Unknown Greedy level stage " + stage);
}

struct PlanCursor {
    std::ifstream requests, fold;
    std::string line;  // the next unread request row, CHUNK<TAB>KEY
    size_t tab = 0;
    bool done = false;
    std::string_view chunk() const { return std::string_view(line).substr(0, tab); }
    void advance() {
        if (!next_row(requests, line)) {
            if (requests.bad() || !requests.eof()) fail("Level request read failed");
            done = true;
            return;
        }
        tab = line.find('\t');
        if (tab == std::string::npos) fail("Malformed level request row");
    }
    void block(const std::string & name, LevelTable<LevelValue> & out) {
        std::string value;
        while (!done && chunk() <= name) {
            if (chunk() != name) {
                // a row of an earlier chunk (a planner of a later range of chunks passes
                // all of theirs), skipped without copying it, as in the session's cursors
                if (!skip_row(fold)) fail("Level fold is shorter than its requests");
                advance();
                continue;
            }
            if (!next_row(fold, value)) fail("Level fold is shorter than its requests");
            std::string key = line.substr(tab + 1);
            if (key[0] == 'b') {
                expand_b_row(key, value, [&](std::string expanded, bool exists) {
                    LevelValue v;
                    v.exists = exists;
                    out[std::move(expanded)] = std::move(v);
                });
            } else {
                LevelValue v;
                if (key[0] == 'A') {
                    for (auto f : split(value, ',')) v.lengths.push_back(integer(f, "fold"));
                    // one length per residue of the fragment, none longer than what ends there
                    if (v.lengths.size() + 2 != key.size()) fail("Level fold has another fragment length");
                    for (size_t i = 0; i < v.lengths.size(); ++i)
                        if (v.lengths[i] < 1 || v.lengths[i] > (int64_t)i + 1) fail("Level fold length outside its fragment");
                }
                else if (key[0] == 'B') { if (value != "0" && value != "1") fail("Malformed B fold"); v.exists = value == "1"; }
                else v.number = integer(value, "fold");
                out[key] = std::move(v);
            }
            advance();
        }
    }
};

static int plan_main(int argc, char ** argv) {
    std::string stage, chunks_path, folder, out_path, floors_path;
    PlanProfile profile;
    for (int i = 2; i + 1 < argc; i += 2) {
        std::string option = argv[i], value = argv[i + 1];
        if (option == "--stage") stage = value;
        else if (option == "--chunks") chunks_path = value;
        else if (option == "--folder") folder = value;
        else if (option == "--out") out_path = value;
        else if (option == "--floors") floors_path = value;
        else if (option == "--min-length") profile.min_length = integer(value, "min length");
        else if (option == "--min-score") profile.min_score = integer(value, "min score");
        else if (option == "--mismatches") profile.mismatches = integer(value, "mismatches");
        else fail("unknown plan option " + option);
    }
    std::vector<std::string> stages{"A"};
    for (int64_t k = 1; k <= profile.mismatches; ++k) { stages.push_back(std::to_string(k) + "B"); stages.push_back(std::to_string(k) + "T"); }
    std::vector<std::string> previous;
    for (auto & s : stages) { if (s == stage) break; previous.push_back(s); }
    if (stage != "F" && previous.size() == stages.size()) fail("Unknown Greedy level stage " + stage);
    std::vector<std::unique_ptr<PlanCursor>> cursors;
    for (auto & s : previous) {
        auto c = std::make_unique<PlanCursor>();
        c->requests.open(folder + "/" + s + ".requests");
        c->fold.open(folder + "/" + s + ".fold");
        if (!c->requests || !c->fold) fail("cannot read stage " + s);
        c->advance();
        cursors.push_back(std::move(c));
    }
    std::ifstream chunks(chunks_path);
    if (!chunks) fail("cannot read chunk list " + chunks_path);
    std::ofstream out(out_path), floors;
    if (!out) fail("cannot write " + out_path);
    if (!floors_path.empty()) { floors.open(floors_path); if (!floors) fail("cannot write " + floors_path); }
    std::string line, buffer;
    size_t last_values = 0, last_seen = 0;  // each chunk's tables sized as the chunk before
    while (next_row(chunks, line)) {
        size_t tab = line.find('\t');
        if (tab == std::string::npos) fail("Malformed chunk list row");
        std::string name = line.substr(0, tab);
        auto objects = read_chunk(line.substr(tab + 1));
        LevelTable<LevelValue> values(last_values);
        for (auto & c : cursors) c->block(name, values);
        LevelTable<char> seen(last_seen);
        // B keys that differ only in their first letter (the substitutions of one candidate)
        // are written as one row "b<TAB>LETTERS<TAB>SUFFIX", in the order they come
        // (results/greedy_levels.compact_rows, byte for byte)
        std::string letters, suffix;
        auto flush = [&]() {
            if (letters.empty()) return;
            buffer += name; buffer += "\tb\t"; buffer += letters; buffer += '\t'; buffer += suffix; buffer += '\n';
            letters.clear();
        };
        for (auto & o : objects) {
            if (o->query_length.empty()) continue;
            int64_t floor = 0;
            for (auto & key : plan_object(*o, profile, values, stage, floor)) {
                if (!seen.insert(key)) continue;
                if (key.size() >= 3 && key[0] == 'B' && key[1] == '\t') {
                    if (letters.empty() || key.compare(3, std::string::npos, suffix) != 0) {
                        flush();
                        suffix.assign(key, 3, std::string::npos);
                    }
                    letters += key[2];
                } else {
                    flush();
                    buffer += name; buffer += '\t'; buffer += key; buffer += '\n';
                }
            }
            if (floors.is_open() && stage != "A") floors << o->id << '\t' << floor << '\n';
            if (buffer.size() > (1 << 20)) { out << buffer; buffer.clear(); }
        }
        flush();
        last_values = values.size();
        last_seen = seen.size();
    }
    if (chunks.bad() || !chunks.eof()) fail("Chunk list read failed");
    if (floors.is_open()) {
        floors.close();
        if (!floors) fail("cannot write " + floors_path);
    }
    out << buffer;
    out.close();
    if (!out) fail("cannot write " + out_path);
    return 0;
}

// combine: two folds of the same A/B/b/T requests, element by element (max / or); the
// parts of a pass fold separately (in parallel) and are combined in any order.
static int combine_main(int argc, char ** argv) {
    std::string requests, first, second, out_path;
    for (int i = 2; i + 1 < argc; i += 2) {
        std::string option = argv[i], value = argv[i + 1];
        if (option == "--requests") requests = value;
        else if (option == "--a") first = value;
        else if (option == "--b") second = value;
        else if (option == "--out") out_path = value;
        else fail("unknown combine option " + option);
    }
    std::ifstream req(requests), a(first), b(second);
    if (!req || !a || !b) fail("cannot read combine inputs");
    std::ofstream out(out_path);
    if (!out) fail("cannot write " + out_path);
    std::string line, x, y;
    while (next_row(req, line)) {
        size_t tab = line.find('\t');
        if (tab == std::string::npos || tab + 1 >= line.size()) fail("Malformed level request row");
        char kind = line[tab + 1];
        if (!next_row(a, x) || !next_row(b, y)) fail("Fold is shorter than its requests");
        if (kind == 'A') {
            auto f = split(x, ','), g = split(y, ',');
            if (f.size() != g.size()) fail("Folds of another fragment");
            for (size_t i = 0; i < f.size(); ++i) {
                if (i) out << ',';
                out << std::max(integer(f[i], "fold"), integer(g[i], "fold"));
            }
            out << '\n';
        } else if (kind == 'B') {
            if ((x != "0" && x != "1") || (y != "0" && y != "1")) fail("Malformed B fold");
            out << ((x == "1" || y == "1") ? "1" : "0") << '\n';
        } else if (kind == 'b') {  // one 0/1 per letter of the row
            if (tab + 2 >= line.size() || line[tab + 2] != '\t') fail("Malformed level request row");
            size_t sep = line.find('\t', tab + 3);
            if (sep == std::string::npos) fail("Malformed level request row");
            check_b_letters(line, tab + 3, sep);
            if (x.size() != sep - tab - 3 || y.size() != x.size()) fail("Folds of another B row");
            for (size_t i = 0; i < x.size(); ++i) {
                if ((x[i] != '0' && x[i] != '1') || (y[i] != '0' && y[i] != '1')) fail("Malformed B fold");
                out << ((x[i] == '1' || y[i] == '1') ? '1' : '0');
            }
            out << '\n';
        } else if (kind == 'T') {
            out << std::max(integer(x, "fold"), integer(y, "fold")) << '\n';
        } else fail("Only A/B/T folds combine");
    }
    if (req.bad() || !req.eof()) fail("Could not read all level requests");  // as in fold
    if (std::getline(a, x) || std::getline(b, y)) fail("Fold is longer than its requests");
    if (a.bad() || !a.eof() || b.bad() || !b.eof()) fail("Could not read all of a fold");
    out.close();
    if (!out) fail("cannot write " + out_path);
    return 0;
}

// ---------- chunk preparation (v9) ----------
// Kaiju's -P rows of one chunk straight into this tool's chunk input. It accepts only rows that
// results/greedy_replay.prepare_greedy accepts, and writes from them the bytes that
// results/greedy_native.NativeCoordinator._write_input writes from prepare_greedy's SQLite.
// Its rules are the Python's, a few of them narrower: the query length only in the forms an
// ostream writes (digits, a point, an exponent), whole numbers of at most 19 digits. Any row it does
// not accept is refused (exit 1, nothing written); the job then reads that preparation with
// prepare_greedy, which accepts it under its own wider rules or refuses it with its own message.
struct AminoTable {
    int8_t index[256];
    AminoTable() { std::fill(std::begin(index), std::end(index), (int8_t)-1); for (int a = 0; a < 20; ++a) index[(unsigned char)AMINO[a]] = (int8_t)a; }
};
static const AminoTable AMINO_TABLE;
static int8_t amino_of(char c) { return AMINO_TABLE.index[(unsigned char)c]; }
static int8_t amino_index(std::string_view text) { return text.size() == 1 ? amino_of(text[0]) : (int8_t)-1; }

// Python _signed: [-]digits, a C int. At most 19 digits here (the Python takes more, leading zeros).
static int64_t prep_signed(std::string_view text, const char * what) {
    int64_t value = signed_integer(text, what);
    if (value < -2147483648LL || value > 2147483647LL) fail(std::string("Unsupported ") + what);
    return value;
}

// The query length as Kaiju's ostream writes a double: digits[.digits][e[+-]digits]; finite, > 0.
static void prep_query_length(std::string_view text) {
    size_t i = 0, n = text.size();
    auto digits = [&]() { size_t start = i; while (i < n && text[i] >= '0' && text[i] <= '9') ++i; return i > start; };
    bool ok = digits();
    if (ok && i < n && text[i] == '.') { ++i; ok = digits(); }
    if (ok && i < n && (text[i] == 'e' || text[i] == 'E')) {
        ++i;
        if (i < n && (text[i] == '+' || text[i] == '-')) ++i;
        ok = digits();
    }
    if (!ok || i != n) fail("Invalid native query length");
    std::string copy(text);
    char * end = nullptr;
    double value = std::strtod(copy.c_str(), &end);
    if (end != copy.c_str() + copy.size() || !std::isfinite(value) || !(value > 0)) fail("Invalid native query length");
}

struct PrepFragment { int64_t score; std::string_view sequence; std::vector<std::pair<int64_t, int64_t>> masks; };
struct PrepObject {
    std::string id;
    bool has_q = false, terminal = false;
    std::string_view q;
    int64_t diagonal[20] = {0};
    uint32_t diagonal_seen = 0, substituted = 0;
    std::string pairs[20];  // "\tX:value" x 19, in Kaiju's order
    std::vector<PrepFragment> fragments;
};

static int prepare_main(int argc, char ** argv) {
    std::string input, output;
    int64_t first = -1, count = -1, min_length = -1, min_score = -1, seg = -1, sets = -1;
    int64_t max_fragment = -1, max_line = -1, max_objects = -1;
    for (int i = 2; i < argc; i += 2) {
        if (i + 1 >= argc) fail("prepare option without its value");
        std::string option = argv[i], value = argv[i + 1];
        if (option == "--input") input = value;
        else if (option == "--output") output = value;
        else if (option == "--first") first = integer(value, "first object");
        else if (option == "--count") count = integer(value, "object count");
        else if (option == "--min-length") min_length = integer(value, "min length");
        else if (option == "--min-score") min_score = integer(value, "min score");
        else if (option == "--seg") seg = integer(value, "seg");
        else if (option == "--score-sets") sets = integer(value, "score sets");
        else if (option == "--max-fragment-residues") max_fragment = integer(value, "max fragment residues");
        else if (option == "--max-line-bytes") max_line = integer(value, "max line bytes");
        else if (option == "--max-objects") max_objects = integer(value, "max objects");
        else fail("unknown prepare option " + option);
    }
    if (input.empty() || output.empty() || first < 1 || count < 1 || min_length < 0 || min_score < 0
            || (seg != 0 && seg != 1) || (sets != 0 && sets != 1) || max_fragment < 1 || max_line < 1 || max_objects < 1)
        fail("prepare needs --input --output --first --count --min-length --min-score --seg --score-sets "
             "--max-fragment-residues --max-line-bytes --max-objects");
    // prepare_greedy: at most max_objects objects, none at all is an error
    if (count > max_objects) fail("Chunk object count/ID exceeds supported bounds");
    if (first + count - 1 > 999999999999LL) fail("Chunk object IDs need more than 12 digits");
    std::vector<PrepObject> objects((size_t)count);
    for (int64_t k = 0; k < count; ++k) {
        char id[32];
        std::snprintf(id, sizeof id, "mp%012lld", (long long)(first + k));  // greedy_jobs' f"mp{ordinal:012d}"
        objects[(size_t)k].id = id;
    }
    auto lookup = [&](std::string_view id) -> PrepObject * {
        if (id.size() != 14 || id[0] != 'm' || id[1] != 'p') return nullptr;
        int64_t value = 0;
        for (size_t i = 2; i < 14; ++i) {
            if (id[i] < '0' || id[i] > '9') return nullptr;
            value = value * 10 + (id[i] - '0');
        }
        return value >= first && value < first + count ? &objects[(size_t)(value - first)] : nullptr;
    };

    // the whole preparation (one chunk's, about 4 KB a read pair) held while it is read
    std::string data;
    {
        int fd = open(input.c_str(), O_RDONLY | O_CLOEXEC);
        if (fd < 0) fail("cannot read preparation " + input);
        struct stat st{};
        if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode)) { close(fd); fail("preparation is not a regular file"); }
        data.resize((size_t)st.st_size);
        size_t done = 0;
        while (done < data.size()) {
            ssize_t got = read(fd, data.data() + done, data.size() - done);
            if (got < 0 && errno == EINTR) continue;
            if (got <= 0) { close(fd); fail("preparation read failed"); }
            done += (size_t)got;
        }
        char extra;
        ssize_t more;
        do more = read(fd, &extra, 1); while (more < 0 && errno == EINTR);
        close(fd);
        if (more != 0) fail("preparation changed while it was read");
    }

    std::vector<std::string_view> f;
    f.reserve(24);
    size_t start = 0;
    for (int64_t number = 1; start < data.size(); ++number) {
        size_t end = data.find('\n', start);
        if (end == std::string::npos) fail("line " + std::to_string(number) + ": truncated final line");
        if ((int64_t)(end + 1 - start) > max_line) fail("line " + std::to_string(number) + ": line exceeds the supported bound");
        std::string_view line(data.data() + start, end - start);
        start = end + 1;
        try {
            for (char c : line) if ((unsigned char)c >= 0x80) fail("not ASCII");
            while (!line.empty() && line.back() == '\r') line.remove_suffix(1);  // Python's rstrip("\r\n")
            f.clear();
            size_t from = 0, tab;
            while ((tab = line.find('\t', from)) != std::string_view::npos) { f.push_back(line.substr(from, tab - from)); from = tab + 1; }
            f.push_back(line.substr(from));
            if (f.size() < 2) fail("Malformed native preparation row");
            PrepObject * o = lookup(f[1]);
            if (o == nullptr || o->terminal) fail("Unknown object or rows after native preparation completion");
            std::string_view kind = f[0];
            if (kind == "U") {
                if (f.size() != 3 || f[2] != "0") fail("Malformed preparation terminal");
                o->terminal = true;
            } else if (kind == "Q") {
                if (f.size() != 3 || o->has_q || !o->fragments.empty()) fail("Duplicate/malformed query length");
                prep_query_length(f[2]);
                o->q = f[2];
                o->has_q = true;
            } else if (kind == "D") {
                int8_t aa = f.size() == 4 ? amino_index(f[2]) : -1;
                if (aa < 0 || !o->has_q || !o->fragments.empty()) fail("Malformed native diagonal");
                if ((o->diagonal_seen >> aa) & 1u) fail("UNIQUE constraint failed: diagonal.object, diagonal.aa");
                o->diagonal[aa] = prep_signed(f[3], "diagonal");
                o->diagonal_seen |= 1u << aa;
            } else if (kind == "B") {
                int8_t aa = f.size() == 22 ? amino_index(f[2]) : -1;
                if (aa < 0 || !o->has_q || !o->fragments.empty()) fail("Malformed native substitutions");
                if ((o->substituted >> aa) & 1u) fail("UNIQUE constraint failed: substitutions.object, substitutions.aa, "
                                                      "substitutions.ordering");
                std::string text;
                uint32_t seen = 0;
                int64_t previous = 0;
                for (size_t i = 3; i < 22; ++i) {
                    size_t colon = f[i].find(':');
                    if (colon == std::string_view::npos || f[i].find(':', colon + 1) != std::string_view::npos)
                        fail("Malformed native substitution pair");
                    int8_t replacement = amino_index(f[i].substr(0, colon));
                    int64_t value = prep_signed(f[i].substr(colon + 1), "substitution score");
                    if (replacement < 0 || replacement == aa || ((seen >> replacement) & 1u) || (i > 3 && value > previous))
                        fail("Native substitution alphabet/order differs");
                    seen |= 1u << replacement;
                    previous = value;
                    text += '\t';
                    text += AMINO[replacement];
                    text += ':';
                    text += std::to_string(value);
                }
                o->pairs[aa] = std::move(text);
                o->substituted |= 1u << aa;
            } else if (kind == "F") {
                if (f.size() != 5 || !o->has_q || integer(f[2], "fragment ordinal") != (int64_t)o->fragments.size())
                    fail("Malformed/sequential native fragment");
                int64_t score = integer(f[3], "fragment score");
                std::string_view sequence = f[4];
                bool residues = true;
                for (char c : sequence) if (amino_of(c) < 0) { residues = false; break; }
                if ((int64_t)sequence.size() < min_length || (int64_t)sequence.size() > max_fragment || score < min_score || !residues)
                    fail("Native fragment outside selected profile or resource bounds");
                if (o->diagonal_seen != 0xFFFFFu) fail("Native fragment score differs from native diagonal");
                int64_t sum = 0;
                for (char c : sequence) sum += o->diagonal[amino_of(c)];
                if (sum != score) fail("Native fragment score differs from native diagonal");
                if (!o->fragments.empty() && o->fragments.back().score < score) fail("Native parent queue order differs");
                o->fragments.push_back(PrepFragment{score, sequence, {}});
            } else if (kind == "M") {
                if (f.size() != 5 || !seg) fail("Malformed/unselected SEG mask");
                int64_t fragment = integer(f[2], "SEG region"), left = integer(f[3], "SEG region"), right = integer(f[4], "SEG region");
                // two regions of one fragment may overlap; only both ends rising is required
                if (o->fragments.empty() || fragment != (int64_t)o->fragments.size() - 1) fail("Invalid SEG mask ordinal/order");
                PrepFragment & row = o->fragments.back();
                if (!(left <= right && right < (int64_t)row.sequence.size())
                        || (!row.masks.empty() && (left <= row.masks.back().first || right <= row.masks.back().second)))
                    fail("Invalid SEG mask ordinal/order");
                row.masks.push_back({left, right});
            } else {
                fail("Unsupported native Greedy preparation row");
            }
        } catch (const Failure & error) {
            fail(input + ":" + std::to_string(number) + ": " + error.what());
        }
    }
    for (auto & o : objects) {
        if (!o.terminal) fail("Missing native preparation terminal for every expected object");
        if (o.has_q && (o.diagonal_seen != 0xFFFFFu || o.substituted != 0xFFFFFu)) fail("Incomplete native score tables");
    }

    // NativeCoordinator._write_input, byte for byte
    std::string out;
    out.reserve(data.size() + 4096);
    std::unordered_map<std::string, int64_t> numbers;  // score set text -> its number, in first-use order
    for (size_t k = 0; k < objects.size(); ++k) {
        PrepObject & o = objects[k];
        out += "O\t"; out += std::to_string(k + 1); out += '\t'; out += o.id; out += '\t'; out.append(o.q); out += '\n';
        if (!o.has_q) continue;
        std::string diagonal;
        for (int a = 0; a < 20; ++a) { diagonal += '\t'; diagonal += std::to_string(o.diagonal[a]); }
        if (sets) {
            std::string content = diagonal;
            for (int a = 0; a < 20; ++a) { content += '\n'; content += o.pairs[a]; }
            auto found = numbers.find(content);
            int64_t number;
            if (found == numbers.end()) {
                number = (int64_t)numbers.size();
                numbers.emplace(std::move(content), number);
                out += "TD\t"; out += std::to_string(number); out += diagonal; out += '\n';
                for (int a = 0; a < 20; ++a) {
                    out += "TS\t"; out += std::to_string(number); out += '\t'; out += AMINO[a]; out += o.pairs[a]; out += '\n';
                }
            } else {
                number = found->second;
            }
            out += "T\t"; out += o.id; out += '\t'; out += std::to_string(number); out += '\n';
        } else {
            out += "D\t"; out += o.id; out += diagonal; out += '\n';
            for (int a = 0; a < 20; ++a) {
                out += "S\t"; out += AMINO[a]; out += '\t'; out += o.id; out += o.pairs[a]; out += '\n';
            }
        }
        for (size_t j = 0; j < o.fragments.size(); ++j) {
            const PrepFragment & fr = o.fragments[j];
            out += "F\t"; out += std::to_string(j); out += '\t'; out += std::to_string(fr.score); out += '\t';
            out.append(fr.sequence); out += '\n';
            for (auto & m : fr.masks) {
                out += "M\t"; out += std::to_string(j); out += '\t'; out += std::to_string(m.first); out += '\t';
                out += std::to_string(m.second); out += '\n';
            }
        }
    }
    int fd = open(output.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0644);  // Python's open("x")
    if (fd < 0) fail("cannot create " + output);
    try {
        write_all(fd, out);
    } catch (...) {
        close(fd);
        unlink(output.c_str());
        throw;
    }
    if (close(fd) != 0) { unlink(output.c_str()); fail("cannot write " + output); }
    std::cout << "P\t" << count << "\t" << numbers.size() << "\t" << out.size() << "\n";
    return 0;
}

int main(int argc, char ** argv) {
    if (argc >= 2 && std::string(argv[1]) == "--protocol") { std::cout << PROTOCOL << "\n"; return 0; }
    if (argc < 2 || (std::string(argv[1]) != "session" && std::string(argv[1]) != "feed" && std::string(argv[1]) != "fold"
                      && std::string(argv[1]) != "combine" && std::string(argv[1]) != "plan"
                      && std::string(argv[1]) != "prepare")) {
        std::cerr << "usage: mpgreedy session --packed DIR --nodes nodes.dmp --frontier EXE [--frontier ARG]... "
                     "--log-dir DIR --part ID:RECORDS:RESIDUES:INDEX... --db-length N --max-evalue TEXT ...\n"
                     "       mpgreedy prepare --input PREPARATION --output INPUT --first N --count N ...\n"
                     "       mpgreedy --protocol\n";
        return 2;
    }
    try {
        if (argc >= 2 && std::string(argv[1]) == "prepare") return prepare_main(argc, argv);
        if (argc >= 3 && std::string(argv[1]) == "feed") return feed_main(argv[2]);
        if (argc >= 2 && std::string(argv[1]) == "fold") return fold_main(argc, argv);
        if (argc >= 2 && std::string(argv[1]) == "combine") return combine_main(argc, argv);
        if (argc >= 2 && std::string(argv[1]) == "plan") return plan_main(argc, argv);
        return session_main(argc, argv);
    } catch (const std::exception & error) {
        std::cerr << "mpgreedy: " << error.what() << std::endl;
        return 1;
    }
}

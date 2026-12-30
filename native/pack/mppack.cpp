// mppack: MetaPool's packed proteins (pack v2, 13-bit residues) written and read in native code.
//
//   mppack split --fasta FASTA --known TAXIDS --pack FOLDER --ids ID,ID,... --facts JSON --taxa TSV
//   mppack fasta --pack FOLDER --part ID --out FILE
//   mppack restore --pack FOLDER --ids ID,ID,... --out FILE
//   mppack --protocol
//
// split: the rule and the files of database/manager._split_canonical with results/packed_reference.PackWriter
// and results/residue_codec: every record goes to the part with the smallest residue total (the lowest number on
// a tie); per part <id>.r13, .off, .ord, .tax, .names and .noff, byte for byte as the Python writes them; the
// SHA-256 of the records each part's FASTA would hold; the SHA-256 of the whole input as it was read. The taxa
// met (taxid, first record, its name) go to TSV for the lineage check in Python. TAXIDS (v2) is the
// pinned taxonomy's set of taxids, one decimal number per line, as the Python read nodes.dmp.
// fasta: one part's records as prepared FASTA again (packed_reference.write_part_fasta).
// restore: the whole prepared FASTA in file order (packed_reference.restore_prepared_fasta).
// fasta and restore print {"sha256": ..., "records": ..., "bytes": ...}. An error ends with exit 2 and one line
// "<Kind>: <message>" on stderr, Kind being PreparedFormatError, ValueError or PackError.
#include <algorithm>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fcntl.h>
#include <condition_variable>
#include <deque>
#include <map>
#include <mutex>
#include <memory>
#include <stdexcept>
#include <string>
#include <string_view>
#include <sys/mman.h>
#include <sys/stat.h>
#include <thread>
#include <unistd.h>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include "sha256.hpp"  // native/common, next to this file in a package build

namespace {

const char PROTOCOL[] = "metapool-pack-2";  // v2: --known instead of --nodes

struct Failure : std::runtime_error {
    std::string kind;
    Failure(std::string kind_, const std::string& message) : std::runtime_error(message), kind(std::move(kind_)) {}
};

[[noreturn]] void fail(const std::string& kind, const std::string& message) { throw Failure(kind, message); }

const char ALPHABET[] = "ACDEFGHIKLMNPQRSTVWY";
constexpr uint64_t PADDING = 8;

int code_of(unsigned char letter) {
    static int table[256];
    static bool ready = false;
    if (!ready) {
        for (int& value : table) value = -1;
        for (int code = 0; code < 20; ++code) table[static_cast<unsigned char>(ALPHABET[code])] = code;
        ready = true;
    }
    return table[letter];
}

uint64_t encoded_size(uint64_t letters) { return (13 * ((letters + 2) / 3) + 7) / 8 + PADDING; }

// ---------------------------------------------------------------- files

void write_all(int fd, const void* data, size_t size, const std::string& path) {
    const char* bytes = static_cast<const char*>(data);
    while (size) {
        ssize_t written = ::write(fd, bytes, size);
        if (written < 0) {
            if (errno == EINTR) continue;
            fail("PackError", "cannot write " + path + ": " + std::strerror(errno));
        }
        bytes += written;
        size -= static_cast<size_t>(written);
    }
}

void append_file(const std::string& path, const std::string& data) {
    if (data.empty()) return;
    int fd = ::open(path.c_str(), O_WRONLY | O_APPEND | O_CREAT, 0644);
    if (fd < 0) fail("PackError", "cannot open " + path + ": " + std::strerror(errno));
    write_all(fd, data.data(), data.size(), path);
    if (::close(fd) != 0) fail("PackError", "cannot close " + path + ": " + std::strerror(errno));
}

void create_file(const std::string& path, const std::string& data) {
    int fd = ::open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (fd < 0) fail("PackError", "cannot create " + path + ": " + std::strerror(errno));
    write_all(fd, data.data(), data.size(), path);
    if (::close(fd) != 0) fail("PackError", "cannot close " + path + ": " + std::strerror(errno));
}

class Mapped {
public:
    explicit Mapped(const std::string& path) : path_(path) {
        fd_ = ::open(path.c_str(), O_RDONLY);
        if (fd_ < 0) fail("PackError", "cannot open " + path + ": " + std::strerror(errno));
        struct stat status {};
        if (::fstat(fd_, &status) != 0) fail("PackError", "cannot stat " + path);
        size_ = static_cast<uint64_t>(status.st_size);
        if (size_) {
            void* view = ::mmap(nullptr, size_, PROT_READ, MAP_PRIVATE, fd_, 0);
            if (view == MAP_FAILED) fail("PackError", "cannot map " + path + ": " + std::strerror(errno));
            data_ = static_cast<const uint8_t*>(view);
            ::madvise(view, size_, MADV_SEQUENTIAL);
        }
    }
    ~Mapped() {
        if (data_) ::munmap(const_cast<uint8_t*>(data_), size_);
        if (fd_ >= 0) ::close(fd_);
    }
    Mapped(const Mapped&) = delete;
    Mapped& operator=(const Mapped&) = delete;
    const uint8_t* data() const { return data_; }
    uint64_t size() const { return size_; }
    const std::string& path() const { return path_; }

private:
    std::string path_;
    int fd_ = -1;
    const uint8_t* data_ = nullptr;
    uint64_t size_ = 0;
};

uint64_t le64(const uint8_t* bytes) {
    uint64_t value = 0;
    for (int i = 7; i >= 0; --i) value = (value << 8) | bytes[i];
    return value;
}

void put64(std::string& out, uint64_t value) {
    char bytes[8];
    for (int i = 0; i < 8; ++i) bytes[i] = static_cast<char>((value >> (8 * i)) & 0xFF);
    out.append(bytes, 8);
}

// ---------------------------------------------------------------- 13-bit residues (residue_codec.py)

// Groups of three codes c0*400 + c1*20 + c2 take bits 13g..13g+12 of a little-endian bit stream; the last group
// is completed with code 0, the last byte with zero bits, and PADDING zero bytes follow.
class Encoder {
public:
    void put(int code, std::string& out) {
        codes_[pending_++] = code;
        if (pending_ == 3) {
            emit(static_cast<uint32_t>(codes_[0] * 400 + codes_[1] * 20 + codes_[2]), out);
            pending_ = 0;
        }
    }
    void close(std::string& out) {
        if (pending_) {
            while (pending_ < 3) codes_[pending_++] = 0;
            emit(static_cast<uint32_t>(codes_[0] * 400 + codes_[1] * 20 + codes_[2]), out);
            pending_ = 0;
        }
        if (bits_) {
            out.push_back(static_cast<char>(accumulator_ & 0xFF));
            accumulator_ = 0;
            bits_ = 0;
        }
        out.append(PADDING, '\0');
    }

private:
    void emit(uint32_t group, std::string& out) {
        accumulator_ |= static_cast<uint64_t>(group) << bits_;
        bits_ += 13;
        while (bits_ >= 8) {
            out.push_back(static_cast<char>(accumulator_ & 0xFF));
            accumulator_ >>= 8;
            bits_ -= 8;
        }
    }
    int codes_[3] = {0, 0, 0};
    int pending_ = 0;
    uint64_t accumulator_ = 0;
    int bits_ = 0;
};

// Letters of one part, read in order.
class Decoder {
public:
    Decoder(const uint8_t* data, uint64_t size, uint64_t letters) : data_(data), size_(size), letters_(letters) {}
    void append(uint64_t start, uint64_t end, std::string& out) {
        if (end < start || end > letters_) fail("PackError", "letter range outside the packed residues");
        for (uint64_t letter = start; letter < end; ++letter) {
            uint64_t group = letter / 3;
            if (group != group_) load(group);
            out.push_back(ALPHABET[codes_[letter % 3]]);
        }
    }

private:
    void load(uint64_t group) {
        uint64_t bit = 13 * group, byte = bit >> 3;
        if (byte + 3 > size_) fail("PackError", "packed residues are shorter than their letters");
        uint32_t window = uint32_t(data_[byte]) | (uint32_t(data_[byte + 1]) << 8) | (uint32_t(data_[byte + 2]) << 16);
        uint32_t value = (window >> (bit & 7)) & 0x1FFF;
        if (value >= 8000) fail("PackError", "Packed residues are damaged (a group value of 8000 or more)");
        codes_[0] = static_cast<int>(value / 400);
        codes_[1] = static_cast<int>((value / 20) % 20);
        codes_[2] = static_cast<int>(value % 20);
        group_ = group;
    }
    const uint8_t* data_;
    uint64_t size_, letters_;
    uint64_t group_ = UINT64_MAX;
    int codes_[3] = {0, 0, 0};
};

// ---------------------------------------------------------------- arguments

std::string option(int argc, char** argv, const std::string& name) {
    for (int i = 2; i + 1 < argc; ++i)
        if (argv[i] == "--" + name) return argv[i + 1];
    fail("ValueError", "missing --" + name);
}

std::vector<std::string> ids_of(const std::string& text) {
    std::vector<std::string> ids;
    size_t start = 0;
    while (start <= text.size()) {
        size_t comma = text.find(',', start);
        std::string id = text.substr(start, comma == std::string::npos ? std::string::npos : comma - start);
        if (id.empty() || id.find('/') != std::string::npos) fail("ValueError", "bad part id list: " + text);
        ids.push_back(id);
        if (comma == std::string::npos) break;
        start = comma + 1;
    }
    if (ids.empty() || ids.size() > 256) fail("ValueError", "part count must be 1 to 256");
    return ids;
}

std::string json_escape(const std::string& text) {
    std::string out;
    for (unsigned char c : text) {
        if (c == '"' || c == '\\') { out.push_back('\\'); out.push_back(static_cast<char>(c)); }
        else if (c < 0x20) { char code[8]; std::snprintf(code, sizeof code, "\\u%04x", c); out += code; }
        else out.push_back(static_cast<char>(c));
    }
    return out;
}

// ---------------------------------------------------------------- split

// SHA-256 off the main thread: blocks are hashed in the order they are given, each into its own digest (the
// input's, or one part's), so parsing and encoding do not wait for the hashing.
class Hasher {
public:
    explicit Hasher(size_t digests) : digests_(digests), worker_([this] { run(); }) {}
    ~Hasher() { if (worker_.joinable()) finish(); }
    void give(size_t which, std::string&& data) {
        if (data.empty()) return;
        std::unique_lock<std::mutex> lock(mutex_);
        room_.wait(lock, [this] { return queued_ < (256u << 20) || failed_; });
        queued_ += data.size();
        queue_.emplace_back(which, std::move(data));
        ready_.notify_one();
    }
    // Every digest, once all blocks are hashed.
    std::vector<std::string> finish() {
        {
            std::lock_guard<std::mutex> lock(mutex_);
            done_ = true;
        }
        ready_.notify_one();
        worker_.join();
        std::vector<std::string> out;
        for (metapool::Sha256& digest : digests_) out.push_back(digest.hex());
        return out;
    }

private:
    void run() {
        for (;;) {
            std::pair<size_t, std::string> item;
            {
                std::unique_lock<std::mutex> lock(mutex_);
                ready_.wait(lock, [this] { return !queue_.empty() || done_; });
                if (queue_.empty()) return;
                item = std::move(queue_.front());
                queue_.pop_front();
            }
            digests_[item.first].update(item.second.data(), item.second.size());
            {
                std::lock_guard<std::mutex> lock(mutex_);
                queued_ -= item.second.size();
            }
            room_.notify_one();
        }
    }
    std::vector<metapool::Sha256> digests_;
    std::mutex mutex_;
    std::condition_variable ready_, room_;
    std::deque<std::pair<size_t, std::string>> queue_;
    size_t queued_ = 0;
    bool done_ = false, failed_ = false;
    std::thread worker_;
};

// The input's lines, read in large blocks; every block read is handed to the hasher (digest 0).
class Lines {
public:
    Lines(const std::string& path, Hasher& digest) : path_(path), digest_(digest) {
        fd_ = ::open(path.c_str(), O_RDONLY);
        if (fd_ < 0) fail("PackError", "cannot open " + path + ": " + std::strerror(errno));
        ::posix_fadvise(fd_, 0, 0, POSIX_FADV_SEQUENTIAL);
        buffer_.resize(64u << 20);
    }
    ~Lines() { if (fd_ >= 0) ::close(fd_); }
    // One line with its '\n' (the last may lack it); false at the end. The view lasts until the next call.
    bool next(std::string_view& line) {
        for (;;) {
            const char* begin = buffer_.data() + start_;
            const void* found = std::memchr(begin, '\n', end_ - start_);
            if (found) {
                size_t length = static_cast<const char*>(found) - begin + 1;
                line = std::string_view(begin, length);
                start_ += length;
                return true;
            }
            if (eof_) {
                if (start_ == end_) return false;
                line = std::string_view(begin, end_ - start_);
                start_ = end_;
                return true;
            }
            if (start_ > 0) {  // keep the partial line at the front
                std::memmove(buffer_.data(), begin, end_ - start_);
                end_ -= start_;
                start_ = 0;
            }
            if (end_ == buffer_.size()) buffer_.resize(buffer_.size() * 2);  // a line longer than the buffer
            ssize_t got = ::read(fd_, buffer_.data() + end_, buffer_.size() - end_);
            if (got < 0) {
                if (errno == EINTR) continue;
                fail("PackError", "cannot read " + path_ + ": " + std::strerror(errno));
            }
            if (got == 0) eof_ = true;
            else {
                digest_.give(0, std::string(buffer_.data() + end_, static_cast<size_t>(got)));
                end_ += static_cast<size_t>(got);
            }
        }
    }

private:
    std::string path_;
    Hasher& digest_;
    int fd_ = -1;
    std::vector<char> buffer_;
    size_t start_ = 0, end_ = 0;
    bool eof_ = false;
};

// The taxids of the pinned taxonomy as MetaPool's Python read them from nodes.dmp: database/native_pack.py writes
// them, one decimal number per line (v2, a scan of nodes.dmp here accepted less than Python's int()).
struct KnownTaxa {
    static constexpr uint64_t SMALL = 100000000;
    std::vector<bool> small;  // the taxids below SMALL
    std::unordered_set<uint64_t> large;
    bool contains(uint64_t taxid) const {
        return taxid < SMALL ? taxid < small.size() && small[taxid] : large.count(taxid) > 0;
    }
};

KnownTaxa known_taxa(const std::string& path) {
    KnownTaxa known;
    FILE* stream = std::fopen(path.c_str(), "rb");
    if (!stream) fail("PackError", "cannot open " + path);
    std::vector<char> line(64);
    while (std::fgets(line.data(), static_cast<int>(line.size()), stream)) {
        uint64_t taxid = 0;
        size_t digits = 0;
        const char* p = line.data();
        for (; *p >= '0' && *p <= '9'; ++p, ++digits) {
            if (digits >= 19) fail("PackError", "a known taxid is too large in " + path);
            taxid = taxid * 10 + static_cast<uint64_t>(*p - '0');
        }
        if (!digits || *p != '\n') fail("PackError", "a malformed line in " + path);
        if (taxid < KnownTaxa::SMALL) {
            if (taxid >= known.small.size()) known.small.resize(taxid + 1 + (taxid >> 2), false);
            known.small[taxid] = true;
        } else {
            known.large.insert(taxid);
        }
    }
    const bool bad = std::ferror(stream) != 0;
    std::fclose(stream);
    if (bad) fail("PackError", "cannot read " + path);
    return known;
}

struct Part {
    std::string base;
    size_t index = 0;
    uint64_t records = 0, residues = 0, names = 0;
    Encoder encoder;
    std::string raw;  // the records as the part's FASTA would hold them, for its SHA-256
    std::string seq, name_bytes, off, noff, ord, tax;
    size_t pending() const {
        return raw.size() + seq.size() + name_bytes.size() + off.size() + noff.size() + ord.size() + tax.size();
    }
    void flush(Hasher& digests) {
        digests.give(index, std::move(raw));
        raw.clear();
        append_file(base + ".r13", seq);
        append_file(base + ".names", name_bytes);
        append_file(base + ".off", off);
        append_file(base + ".noff", noff);
        append_file(base + ".ord", ord);
        append_file(base + ".tax", tax);
        for (std::string* buffer : {&seq, &name_bytes, &off, &noff, &ord, &tax}) buffer->clear();
    }
};

[[noreturn]] void not_prepared(uint64_t record, std::string_view header) {
    std::string shown(header.substr(0, 80));
    while (!shown.empty() && (shown.back() == '\n' || shown.back() == '\r')) shown.pop_back();
    for (char& c : shown)
        if (static_cast<unsigned char>(c) >= 0x80) c = '?';
    fail("PreparedFormatError",
         "Protein record " + std::to_string(record) + " (" + shown + ") is not in Kaiju's prepared form: one line "
         "'>accession_taxid' without a description and one line of the 20 amino acids in upper case. Prepare the "
         "FASTA with kaiju-convertNR or kaiju-makedb");
}

int split(int argc, char** argv) {
    const std::string fasta = option(argc, argv, "fasta"), known = option(argc, argv, "known");
    const std::string folder = option(argc, argv, "pack"), facts_path = option(argc, argv, "facts");
    const std::string taxa_path = option(argc, argv, "taxa");
    const std::vector<std::string> ids = ids_of(option(argc, argv, "ids"));
    const KnownTaxa taxonomy = known_taxa(known);
    std::vector<Part> parts(ids.size());
    const size_t budget = std::max<size_t>(1u << 20, std::min<size_t>(16u << 20, (512u << 20) / ids.size()));
    for (size_t i = 0; i < ids.size(); ++i) {
        parts[i].base = folder + "/" + ids[i];
        parts[i].index = i;
        for (const char* suffix : {".r13", ".names", ".ord", ".tax"}) create_file(parts[i].base + suffix, "");
        create_file(parts[i].base + ".off", std::string(8, '\0'));
        create_file(parts[i].base + ".noff", std::string(8, '\0'));
    }
    Hasher source(1), digests(ids.size());  // two threads: the input's digest and the parts' digests
    Lines lines(fasta, source);
    std::unordered_map<uint64_t, std::pair<uint64_t, std::string>> taxa;  // taxid -> first record, its name
    uint64_t number = 0, longest = 0, largest = 0;
    std::string header;
    std::string_view line;
    while (lines.next(line)) {
        header.assign(line);
        std::string_view sequence;
        if (!lines.next(sequence)) sequence = std::string_view();
        const uint64_t record = number + 1;
        // '>accession_taxid\n' (rb">[!-~]+_([0-9]+)\n" in full), at most 257 bytes with '>' and '\n'
        size_t size = header.size();
        bool good = size >= 5 && size <= 257 && header[0] == '>' && header[size - 1] == '\n';
        size_t underscore = good ? header.rfind('_', size - 2) : std::string::npos;
        if (good) {
            for (size_t i = 1; i + 1 < size && good; ++i) good = header[i] >= '!' && header[i] <= '~';
            good = good && underscore != std::string::npos && underscore >= 2 && underscore + 2 < size;
            for (size_t i = underscore + 1; good && i + 1 < size; ++i) good = header[i] >= '0' && header[i] <= '9';
        }
        uint64_t length = sequence.empty() ? 0 : sequence.size() - 1;
        if (!good || sequence.size() < 2 || sequence.back() != '\n') not_prepared(record, header);
        for (size_t i = 0; i < length; ++i)
            if (code_of(static_cast<unsigned char>(sequence[i])) < 0) not_prepared(record, header);
        std::string token = header.substr(1, size - 2);
        uint64_t taxid = 0;
        size_t first = underscore + 1;
        while (first + 1 < size - 1 && header[first] == '0') ++first;  // leading zeros, as int() reads them
        // the messages of Python's split (the int() of the digits, then taxonomy.lineage)
        if (size - 1 - first > 19)  // more digits than any taxid of the known set
            fail("ValueError", "Taxid " + header.substr(first, size - 1 - first) + " absent from pinned taxonomy");
        for (size_t i = first; i + 1 < size; ++i) taxid = taxid * 10 + static_cast<uint64_t>(header[i] - '0');
        if (taxid < 1) fail("ValueError", "Invalid taxid in prepared protein " + token);
        if (!taxonomy.contains(taxid))
            fail("ValueError", "Taxid " + std::to_string(taxid) + " absent from pinned taxonomy");
        auto known = taxa.find(taxid);
        if (known == taxa.end()) taxa.emplace(taxid, std::make_pair(record, token));
        size_t chosen = 0;  // the smallest residue total, the lowest number on a tie
        for (size_t i = 1; i < parts.size(); ++i)
            if (parts[i].residues < parts[chosen].residues) chosen = i;
        Part& part = parts[chosen];
        number = record;
        part.records += 1;
        part.residues += length;
        part.names += size - 1;
        for (size_t i = 0; i < length; ++i) part.encoder.put(code_of(static_cast<unsigned char>(sequence[i])), part.seq);
        part.name_bytes.append(header, 1, size - 1);
        part.raw.append(header);
        part.raw.append(sequence.data(), sequence.size());
        put64(part.off, part.residues);
        put64(part.noff, part.names);
        put64(part.ord, number);
        put64(part.tax, taxid);
        longest = std::max(longest, length);
        largest = std::max<uint64_t>(largest, size + length + 1);
        if (part.pending() >= budget) part.flush(digests);
    }
    for (Part& part : parts) {
        part.encoder.close(part.seq);
        part.flush(digests);
    }
    const std::string source_sha256 = source.finish()[0];
    const std::vector<std::string> prepared = digests.finish();
    std::vector<std::pair<uint64_t, std::pair<uint64_t, std::string>>> sorted(taxa.begin(), taxa.end());
    std::sort(sorted.begin(), sorted.end(), [](const auto& a, const auto& b) { return a.first < b.first; });
    std::string taxa_text;
    for (const auto& [taxid, first_seen] : sorted)
        taxa_text += std::to_string(taxid) + "\t" + std::to_string(first_seen.first) + "\t" + first_seen.second + "\n";
    create_file(taxa_path, taxa_text);
    std::string json = "{\"schema_version\": 1, \"records\": " + std::to_string(number) +
                       ", \"max_residues\": " + std::to_string(longest) +
                       ", \"max_record_bytes\": " + std::to_string(largest) +
                       ", \"source_sha256\": \"" + source_sha256 + "\", \"taxa\": " + std::to_string(sorted.size()) +
                       ", \"parts\": [";
    for (size_t i = 0; i < parts.size(); ++i) {
        json += std::string(i ? ", " : "") + "{\"id\": \"" + json_escape(ids[i]) + "\", \"record_count\": " +
                std::to_string(parts[i].records) + ", \"protein_residues\": " + std::to_string(parts[i].residues) +
                ", \"names_bytes\": " + std::to_string(parts[i].names) + ", \"prepared_sha256\": \"" +
                prepared[i] + "\"}";
    }
    json += "]}\n";
    create_file(facts_path, json);
    return 0;
}

// ---------------------------------------------------------------- fasta, restore

struct View {
    std::string id;
    Mapped seq, names, off, noff, ord;
    uint64_t records, letters;
    View(const std::string& folder, const std::string& id_)
        : id(id_), seq(folder + "/" + id_ + ".r13"), names(folder + "/" + id_ + ".names"),
          off(folder + "/" + id_ + ".off"), noff(folder + "/" + id_ + ".noff"), ord(folder + "/" + id_ + ".ord") {
        if (off.size() < 8 || off.size() % 8 || noff.size() != off.size() || ord.size() + 8 != off.size())
            fail("PackError", "the packed files of " + id + " disagree in their record counts");
        records = off.size() / 8 - 1;
        letters = offset(records);
        if (offset(0) != 0 || name_offset(0) != 0 || name_offset(records) != names.size() ||
            seq.size() != encoded_size(letters))
            fail("PackError", "the packed files of " + id + " disagree in their sizes");
    }
    uint64_t offset(uint64_t i) const { return le64(off.data() + 8 * i); }
    uint64_t name_offset(uint64_t i) const { return le64(noff.data() + 8 * i); }
    uint64_t ordinal(uint64_t i) const { return le64(ord.data() + 8 * i); }
};

class Output {
public:
    explicit Output(const std::string& path) : path_(path) {
        fd_ = ::open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0644);
        if (fd_ < 0) fail("PackError", "cannot create " + path + ": " + std::strerror(errno));
        buffer_.reserve(17u << 20);
    }
    std::string& buffer() { return buffer_; }
    void spill(bool force = false) {
        if (buffer_.size() < (16u << 20) && !force) return;
        digest_.update(buffer_.data(), buffer_.size());
        write_all(fd_, buffer_.data(), buffer_.size(), path_);
        bytes_ += buffer_.size();
        buffer_.clear();
    }
    std::string finish(uint64_t records) {
        spill(true);
        if (::close(fd_) != 0) fail("PackError", "cannot close " + path_);
        fd_ = -1;
        return "{\"sha256\": \"" + digest_.hex() + "\", \"records\": " + std::to_string(records) +
               ", \"bytes\": " + std::to_string(bytes_) + "}";
    }
    ~Output() { if (fd_ >= 0) ::close(fd_); }

private:
    std::string path_;
    int fd_ = -1;
    std::string buffer_;
    metapool::Sha256 digest_;
    uint64_t bytes_ = 0;
};

void record_out(const View& view, Decoder& decoder, uint64_t i, std::string& out) {
    uint64_t name_start = view.name_offset(i), name_end = view.name_offset(i + 1);
    uint64_t start = view.offset(i), end = view.offset(i + 1);
    // every offset inside its file before anything is read (a damaged middle .noff entry)
    if (name_end <= name_start || name_end > view.names.size() || end < start || end > view.letters ||
        view.names.data()[name_end - 1] != '\n')
        fail("PackError", "record " + std::to_string(i) + " of " + view.id + " is damaged");
    out.push_back('>');
    out.append(reinterpret_cast<const char*>(view.names.data()) + name_start, name_end - name_start);
    decoder.append(start, end, out);
    out.push_back('\n');
}

int fasta(int argc, char** argv) {
    View view(option(argc, argv, "pack"), option(argc, argv, "part"));
    Decoder decoder(view.seq.data(), view.seq.size(), view.letters);
    Output output(option(argc, argv, "out"));
    for (uint64_t i = 0; i < view.records; ++i) {
        record_out(view, decoder, i, output.buffer());
        output.spill();
    }
    std::printf("%s\n", output.finish(view.records).c_str());
    return 0;
}

int restore(int argc, char** argv) {
    const std::string folder = option(argc, argv, "pack");
    std::vector<std::unique_ptr<View>> views;
    std::vector<Decoder> decoders;
    for (const std::string& id : ids_of(option(argc, argv, "ids"))) {
        views.push_back(std::make_unique<View>(folder, id));
        decoders.emplace_back(views.back()->seq.data(), views.back()->seq.size(), views.back()->letters);
    }
    std::vector<uint64_t> totals(views.size(), 0), cursors(views.size(), 0);
    uint64_t remaining = 0, ordinal = 0;
    for (const auto& view : views) remaining += view->records;
    Output output(option(argc, argv, "out"));
    while (remaining) {
        size_t part = 0;  // the split's rule replayed: the smallest residue total, the lowest number on a tie
        for (size_t i = 1; i < views.size(); ++i)
            if (totals[i] < totals[part]) part = i;
        const View& view = *views[part];
        uint64_t local = cursors[part];
        ordinal += 1;
        if (local >= view.records || view.ordinal(local) != ordinal)
            fail("PackError", "Packed proteins are not in the split order at record " + std::to_string(ordinal));
        record_out(view, decoders[part], local, output.buffer());
        totals[part] += view.offset(local + 1) - view.offset(local);
        cursors[part] += 1;
        remaining -= 1;
        output.spill();
    }
    std::printf("%s\n", output.finish(ordinal).c_str());
    return 0;
}

}  // namespace

int main(int argc, char** argv) {
    try {
        std::string command = argc > 1 ? argv[1] : "";
        if (command == "--protocol") { std::puts(PROTOCOL); return 0; }
        if (command == "split") return split(argc, argv);
        if (command == "fasta") return fasta(argc, argv);
        if (command == "restore") return restore(argc, argv);
        std::fprintf(stderr, "usage: mppack split|fasta|restore ... (see the source's first lines)\n");
        return 2;
    } catch (const Failure& failure) {
        std::fprintf(stderr, "%s: %s\n", failure.kind.c_str(), failure.what());
        return 2;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "PackError: %s\n", error.what());
        return 2;
    }
}

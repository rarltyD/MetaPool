/* MetaPool experimental Kaiju FMI worker v7, GPLv3+, pinned upstream 1.10.3.
 * This is an observation protocol, not an independent classifier.
 *
 * v7 = v6 with two corrections; every other answer row and the ready line are v6's (v3's):
 *  - The patched get_suffix (src/bwt/bwt.c) knows that kaiju-mkbwt leaves the last suffix-array
 *    checkpoint out of an index whose sequence count is a multiple of 32: a listing (L) no longer
 *    gives some places of one protein as places in protein 0.
 *  - A worker whose answers cannot be written says so and ends at once, with status 2. The main
 *    thread, waiting for a request, learnt of it only when the next one came.
 *
 * v6 = v5 over the index read in place; every answer row and the ready line are v5's (v3's):
 *  - The patched readIndexes (src/bwt/bwt.c) maps the part's .fmi read-only and populates the mapping
 *    before the session is ready: the BWT and the checkpoints are read where they lie, nothing is
 *    copied but the IDs and three small arrays. The searches are the same calls on the same values.
 *    One line on stderr says how the index was read and how long it took.
 *  - --prefetch NEXT no longer drops this part's own pages: they are its index now. NEXT is read
 *    only while the free memory (MemFree) holds it with 1 GiB to spare, asked again every 128 MiB
 *    read (MEM's read-ahead does the same, runtime/read_ahead.py); a line on stderr says what it did.
 *
 * v5 = v4 with less work per part; every answer row and the ready line are v4's (v3's):
 *  - A B request searches its whole word backward, so its last step is its first letter. The
 *    words of a compact B row (`mpgreedy feed` writes them one after another) differ only in that
 *    letter. A thread keeps the interval of the last B word's suffix (every letter after the first)
 *    and answers the next B word with the same suffix with one step from it: the same calls in the
 *    same order on the same values as v4's loop, so the same interval and the same row.
 *  - "--session INDEX [THREADS] --prefetch NEXT": once INDEX is loaded and the session is ready, a
 *    thread drops INDEX's own pages from the page cache (the worker holds its copy) and reads the file
 *    NEXT once from start to end, so that the next part of a pass is in the page cache when its worker
 *    starts. It is a hint only: nothing it reads reaches an answer, and a file it cannot read, or that
 *    the free memory would not hold, is left alone (prefetch() below). (posix_fadvise WILLNEED is not
 *    enough: on the WSL kernel it caches the first 8 MiB of a file, not the file.)
 *
 * v4 = v3 with a faster session. The requests, every answer row and the session's ready
 * line are v3's, byte for byte; the transport changed:
 *  - "--session INDEX [THREADS]" takes the requests already waiting as one batch, answers them in
 *    THREADS threads (1 when not given) and passes their answers, in request order, to a writer
 *    thread that writes a batch at once (v3 flushed after every answer). A batch never waits for a
 *    request that has not come: a lone request is answered at once, so a caller that waits for
 *    each answer (the lockstep coordinator, the Python session) is served as before.
 *  - A request v3 refuses ends the session as in v3: the answers of the requests before it are
 *    written, its message goes to stderr, exit status 2. An input that cannot be read is an error
 *    too ("Request stream failed"), after the answers of the whole requests read before it.
 * The searches only read the loaded index: InitialSI; UpdateSI into the caller's interval
 * (newsi NULL); get_suffix; FMindex and FMindexCurrent read the BWT, its checkpoints and the
 * letter codes the index reader fills once (read_fmi; v6: fmi_in_place). So the threads share one index, as Kaiju's own consumer
 * threads do. The file mode (INDEX REQUESTS RESPONSE) answers as v3's. */
#include <algorithm>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <cstdio>
#include <cmath>
#include <condition_variable>
#include <cstring>
#include <deque>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <mutex>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>
#include <fcntl.h>
#include <poll.h>
#include <sys/stat.h>
#include <unistd.h>
extern "C" {
#include "bwt/bwt.h"
#include "bwt/sequence.h"
}

static const unsigned long long MAX_PAGE = 65536;
// v4 speaks the v3 session protocol, so it reports the same ready line.
static const char READY[] = "R\tkaiju-greedy-frontier-v3-session\n";
// A batch holds at most this many requests or bytes of requests, and (an answer can
// be far larger than its request) at most A_BYTES of A requests (a row per letter) and LISTINGS L
// requests (up to MAX_PAGE rows each). A request is always taken whole. A thread answers SLICE
// requests at a time; the input is read CHUNK bytes at a time.
static const size_t BATCH_LINES = 16384;
static const size_t BATCH_BYTES = (size_t)4 << 20;
static const size_t A_BYTES = (size_t)256 << 10;
static const size_t LISTINGS = 32;
static const size_t SLICE = 32;
static const size_t CHUNK = (size_t)1 << 20;
static const int MAX_THREADS = 256;
static const size_t NONE = (size_t)-1;

/* The values of one request line. `count` of `values` are in use (the strings are kept between
 * requests, so their memory is reused). */
struct Fields {
    std::vector<std::string> values;
    size_t count = 0;
    size_t size() const { return count; }
    const std::string &operator[](size_t index) const { return values[index]; }
};

/* v3's fields(): the values between tabs as std::getline(stream, value, '\t') reads them, so a
 * line that ends with a tab has no empty last value, and an empty line has none. */
static void fields(const char *line, size_t size, Fields &result) {
    result.count = 0;
    size_t start = 0;
    while (start < size) {
        const char *tab = (const char *)memchr(line + start, '\t', size - start);
        size_t stop = tab ? (size_t)(tab - line) : size;
        if (result.count == result.values.size()) result.values.emplace_back();
        result.values[result.count++].assign(line + start, stop - start);
        if (!tab) break;
        start = stop + 1;
    }
}

static unsigned long long count_field(const std::string &value) {
    if (value.empty() || value.size() > 19 || value.find_first_not_of("0123456789") != std::string::npos)
        throw std::runtime_error("Invalid listing page field");
    return std::stoull(value);
}

/* An integer as std::ostream writes it in the classic locale: decimal digits, '-' if negative. */
static void put(std::string &out, long long value) {
    char digits[24];
    char *end = digits + sizeof digits, *p = end;
    unsigned long long magnitude = value < 0 ? 0ULL - (unsigned long long)value : (unsigned long long)value;
    do { *--p = (char)('0' + magnitude % 10); magnitude /= 10; } while (magnitude);
    if (value < 0) *--p = '-';
    out.append(p, (size_t)(end - p));
}

static void endpoint(std::string &out, const std::string &id, int endpoint, int start, int length, IndexType *si) {
    out += "E\t"; out += id; out += '\t'; put(out, endpoint); out += '\t'; put(out, start);
    out += '\t'; put(out, length); out += '\t'; put(out, si[0]); out += '\t'; put(out, si[1]); out += '\n';
}

/* The v1 S rows, for ranks [first, last) of the current interval only. */
static void suffixes(BWT *b, std::string &out, const std::string &id, int endpoint,
                     IndexType first, IndexType last) {
    for (IndexType rank=first; rank<last; ++rank) {
        int iseq;
        IndexType pos;
        get_suffix(b->f, b->s, rank, &iseq, &pos);
        const char *name = b->s->ids[iseq];
        if (!name) throw std::runtime_error("Could not publish a complete response");
        out += "S\t"; out += id; out += '\t'; put(out, endpoint); out += '\t'; put(out, b->s->seqTermOrder[iseq]);
        out += '\t'; put(out, pos); out += '\t'; out += name; out += '\n';
    }
}

/* What one thread reuses from request to request. v5: the suffix of the last B word this thread
 * searched (its letters as the request wrote them) and where v4's loop stood after it: whether the
 * interval was still non-empty, and the interval. It depends on the suffix and the index only. */
struct Scratch {
    Fields parts;
    std::vector<char> seq;
    std::string suffix;
    bool suffix_known = false, suffix_valid = false;
    IndexType suffix_si[2] = {0, 0};
};

/* v3's answer(), appended to `out`. Every refusal comes before the first row of its answer. */
static void answer(BWT *b, AlphabetStruct *alphabet, const char *line, size_t size, std::string &out,
                   Scratch &scratch) {
    Fields &parts = scratch.parts;
    fields(line, size, parts);
    if (parts.size() < 3 || parts[1].empty()) throw std::runtime_error("Malformed request");
    const std::string &id = parts[1];
    if (parts[0] == "N") {
        if (parts.size() != 3) throw std::runtime_error("Malformed object acknowledgement");
        out += "N\t"; out += id; out += '\n';
    }
    else if (parts[0] == "V") {
        if (parts.size() != 6) throw std::runtime_error("Malformed E-value request");
        unsigned int score = std::stoul(parts[2]);
        double query_len = std::stod(parts[3]), db_length = std::stod(parts[4]), threshold = std::stod(parts[5]);
        // Exactly the source constants, operation order, pow and > test.
        double bitscore = (0.3176 * score - (-2.009915479)) / 0.6931471805;
        double evalue = db_length * query_len * pow(2, -1 * bitscore);
        // v3 wrote these numbers with std::cout << std::setprecision(17): the same stream formatting.
        std::ostringstream text;
        text << std::setprecision(17) << "V\t" << id << '\t' << bitscore << '\t' << evalue << '\t'
             << (evalue > threshold ? "reject" : "accept") << '\n';
        out += text.str();
    }
    else {
        const std::string &query = parts[2];
        if (query.empty() || query.size() > 1000000 || query.find_first_not_of("ACDEFGHIKLMNPQRSTVWY") != std::string::npos)
            throw std::runtime_error("Unsupported tiny query alphabet/size");
        std::vector<char> &seq = scratch.seq;
        seq.assign(query.begin(), query.end());
        translate2numbers((uchar *)seq.data(), seq.size(), alphabet);
        if (parts[0] == "A") {
            if (parts.size() != 3) throw std::runtime_error("Malformed endpoint request");
            for (int j=(int)seq.size()-1; j>=0; --j) {
                IndexType si[2]; int i=j;
                InitialSI(b->f, seq[i], si);
                while (i-- > 0) { if (UpdateSI(b->f, seq[i], si, NULL) == 0) break; }
                ++i;
                endpoint(out, id, j, i, j-i+1, si);
            }
        }
        else if (parts[0] == "B" || parts[0] == "T" || parts[0] == "L") {
            if ((parts[0] == "B" && parts.size() != 3) || (parts[0] == "T" && parts.size() != 4)
                    || (parts[0] == "L" && parts.size() != 5))
                throw std::runtime_error("Malformed seed request");
            // L is the exact whole-word search of B, plus one page of its occurrences.
            int offset = parts[0] == "T" ? std::stoi(parts[3]) : (int)seq.size();
            if (offset < 1 || offset > (int)seq.size()) throw std::runtime_error("Invalid seed offset");
            unsigned long long skip = 0, count = 0;
            if (parts[0] == "L") {
                skip = count_field(parts[3]);
                count = count_field(parts[4]);
                if (count < 1 || count > MAX_PAGE) throw std::runtime_error("Invalid listing page size");
            }
            int j=(int)seq.size()-1, i=j;
            IndexType si[2];
            bool valid;
            if (parts[0] == "B" && seq.size() >= 2) {
                // v5: v4's loop (the else branch, offset = the whole word) cut after the suffix.
                // Its first part — InitialSI on the last letter, then UpdateSI down to the second
                // letter, stopping at the first empty interval — is done once per suffix and kept;
                // its last step, the first letter, is done for every word.
                const char *rest = query.data() + 1;
                size_t rest_size = query.size() - 1;
                if (!scratch.suffix_known || scratch.suffix.size() != rest_size
                        || memcmp(scratch.suffix.data(), rest, rest_size) != 0) {
                    InitialSI(b->f, seq[i], si);
                    valid = si[0] < si[1];
                    while (valid && i > 1) {
                        --i;
                        if (UpdateSI(b->f, seq[i], si, NULL) == 0) valid=false;
                    }
                    scratch.suffix_known = false;  // known again only once stored whole
                    scratch.suffix.assign(rest, rest_size);
                    scratch.suffix_valid = valid;
                    scratch.suffix_si[0] = si[0];
                    scratch.suffix_si[1] = si[1];
                    scratch.suffix_known = true;
                }
                else {
                    valid = scratch.suffix_valid;
                    si[0] = scratch.suffix_si[0];
                    si[1] = scratch.suffix_si[1];
                }
                i = 1;
                if (valid) {
                    --i;
                    if (UpdateSI(b->f, seq[i], si, NULL) == 0) valid=false;
                }
            }
            else {
                InitialSI(b->f, seq[i], si);
                valid = si[0] < si[1];
                while (valid && i > (int)seq.size()-offset) {
                    --i;
                    if (UpdateSI(b->f, seq[i], si, NULL) == 0) valid=false;
                }
            }
            if (!valid) { si[0]=si[1]=0; endpoint(out,id,j,j+1,0,si); }
            else {
                if (parts[0] == "T") {
                    while (i-- > 0) { if (UpdateSI(b->f, seq[i], si, NULL) == 0) break; }
                    ++i;
                }
                endpoint(out,id,j,i,j-i+1,si);
                if (parts[0] == "L") {
                    unsigned long long total = (unsigned long long)(si[1] - si[0]);
                    if (skip < total) {
                        unsigned long long last = skip + count < total ? skip + count : total;
                        suffixes(b, out, id, j, si[0] + (IndexType)skip, si[0] + (IndexType)last);
                    }
                }
            }
        }
        else throw std::runtime_error("Unknown request operation");
    }
    out += "Z\t"; out += id; out += '\n';
}

/* v6: the index read in place by the patched readIndexes (mapped and populated, or, a stream that cannot be
 * mapped, read into one block); one line on stderr says which and how long it took. */
static BWT *load(const char *path) {
    auto began = std::chrono::steady_clock::now();
    FILE *file = fopen(path, "rb");
    if (!file) throw std::runtime_error("Cannot open pinned index");
    BWT *b = readIndexes(file);
    fclose(file);
    double seconds = std::chrono::duration<double>(std::chrono::steady_clock::now() - began).count();
    // 2: the kernel had no memory to populate the whole mapping; the rest is read as the search touches it
    const char *how = index_in_place == 1 ? "mapped and populated"
                    : index_in_place == 2 ? "mapped, populated in part" : "read into memory";
    fprintf(stderr, "index: %s in %.2f s\n", how, seconds);
    return b;
}

/* A /proc/meminfo value (`key`, e.g. "MemFree:") in bytes, or -1 when it cannot be read. */
static long long meminfo_bytes(const char *key) {
    std::ifstream meminfo("/proc/meminfo");
    std::string name, rest;
    long long value;
    while (meminfo >> name >> value) {
        if (name == key) return value * 1024;
        std::getline(meminfo, rest);
    }
    return -1;
}

/* A descriptor closed when it goes out of scope. */
struct Descriptor {
    int fd;
    explicit Descriptor(int value) : fd(value) {}
    ~Descriptor() { if (fd >= 0) close(fd); }
    Descriptor(const Descriptor &) = delete;
    Descriptor &operator=(const Descriptor &) = delete;
};

/* v6: reads the file `next` once, from start to end, in a thread of its own, so that the kernel holds it
 * in the page cache for the worker that maps it next (the next part of the pass). A hint only: what it
 * reads goes nowhere, an error ends it, and the session neither waits for it nor ends otherwise.
 *
 * Its memory. This part's own pages are its index now (mapped): they stay (v5 dropped them, its worker
 * held a copy). The next file is read only when the free memory (MemFree) holds it with 1 GiB to spare,
 * and while 1 GiB stays free (asked again every 128 MiB, as MEM's read-ahead does), so the read fills
 * memory nobody uses and the kernel takes nothing back for it: no page of a worker is pushed out or
 * swapped. MetaPool makes the room: it drops the pages of the parts whose search has ended when the
 * database does not fit in memory (runtime/read_ahead.py). When MemFree cannot be read, or the file is
 * not a regular one, nothing is read. One line on stderr says what was done.
 *
 * Started after the session's own threads and its ready line (it never takes what the session needs to
 * start), and only while descriptors 0-2 are open, so that no file it opens can become the session's
 * input or output. */
static void prefetch(const char *next) {
    for (int fd = 0; fd <= 2; ++fd)
        if (fcntl(fd, F_GETFD) == -1) return;
    try {
        std::thread([next = std::string(next)]() {
            try {  // an exception leaving a thread would end the session: none does
                const long long spare = 1LL << 30;
                Descriptor file(open(next.c_str(), O_RDONLY | O_CLOEXEC | O_NONBLOCK));
                if (file.fd < 0) {
                    fprintf(stderr, "prefetch: the next part cannot be opened\n");
                    return;
                }
                struct stat status;
                if (fstat(file.fd, &status) != 0 || !S_ISREG(status.st_mode)) {
                    fprintf(stderr, "prefetch: the next part is no regular file\n");
                    return;
                }
                long long free_bytes = meminfo_bytes("MemFree:");
                if (free_bytes < 0 || free_bytes < (long long)status.st_size + spare) {
                    fprintf(stderr, "prefetch: skipped, %lld bytes free for the next part's %lld\n",
                            free_bytes, (long long)status.st_size);
                    return;
                }
                std::vector<char> buffer((size_t)8 << 20);
                posix_fadvise(file.fd, 0, 0, POSIX_FADV_SEQUENTIAL);
                auto began = std::chrono::steady_clock::now();
                long long done = 0;
                unsigned long blocks = 0;
                while (true) {
                    if (blocks && blocks % 16 == 0) {
                        long long left = meminfo_bytes("MemFree:");
                        if (left < spare) {
                            fprintf(stderr, "prefetch: stopped after %lld bytes, %lld bytes free\n", done, left);
                            return;
                        }
                    }
                    ssize_t n = read(file.fd, buffer.data(), buffer.size());
                    if (n < 0 && errno == EINTR) continue;
                    if (n < 0) {
                        fprintf(stderr, "prefetch: a read failed after %lld bytes\n", done);
                        return;
                    }
                    if (n == 0) break;
                    done += n;
                    ++blocks;
                }
                double seconds = std::chrono::duration<double>(std::chrono::steady_clock::now() - began).count();
                fprintf(stderr, "prefetch: read the next part, %lld bytes in %.2f s\n", done, seconds);
            }
            catch (...) {}
        }).detach();
    }
    catch (...) {}  // no thread: the next worker reads its part from the disk, as in v4
}

static void write_all(const char *data, size_t size) {
    while (size) {
        ssize_t n = write(1, data, size);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) throw std::runtime_error("Could not publish a complete response");
        data += n;
        size -= (size_t)n;
    }
}

/* The requests of one batch, their bytes back to back without the newlines, and where each ends;
 * then the answers of each slice and the first refused request. */
struct Batch {
    std::string text;
    std::vector<size_t> ends;
    size_t a_bytes = 0, listings = 0;
    std::vector<std::string> answers;
    size_t failed = NONE;
    std::string message;
    bool full() const {
        return ends.size() >= BATCH_LINES || text.size() >= BATCH_BYTES || a_bytes >= A_BYTES || listings >= LISTINGS;
    }
};

/* The request lines of standard input, read in batches. */
class Requests {
public:
    /* The next batch: waits for one whole request (a line, or the unterminated last line when the
     * input ends, as std::getline reads it), takes every whole line already read and reads on
     * while more input is waiting, up to the batch limits. No request: the input ended, or could
     * not be read (failed()). */
    void next(Batch &batch) {
        batch.text.clear();
        batch.ends.clear();
        batch.a_bytes = batch.listings = 0;
        while (true) {
            take(batch);
            if (batch.full()) return;
            if (ended_) {
                if (start_ < stop_ && !failed_) add(batch, buffer_.data() + start_, stop_ - start_);
                start_ = stop_;
                return;
            }
            if (!batch.ends.empty() && !waiting()) return;
            fill();
        }
    }
    bool failed() const { return failed_; }

private:
    static void add(Batch &batch, const char *line, size_t size) {
        if (size && line[0] == 'A') batch.a_bytes += size;
        if (size && line[0] == 'L') ++batch.listings;
        batch.text.append(line, size);
        batch.ends.push_back(batch.text.size());
    }
    void take(Batch &batch) {
        while (!batch.full() && start_ < stop_) {
            const char *line = buffer_.data() + start_;
            const char *newline = (const char *)memchr(line, '\n', stop_ - start_);
            if (!newline) return;
            add(batch, line, (size_t)(newline - line));
            start_ += (size_t)(newline - line) + 1;
        }
    }
    static bool waiting() {
        struct pollfd input;
        input.fd = 0;
        input.events = POLLIN;
        input.revents = 0;
        int ready;
        do ready = poll(&input, 1, 0); while (ready < 0 && errno == EINTR);
        return ready != 0;  // a request, the end of the input or an error: fill() tells which
    }
    void fill() {
        if (start_) {
            if (start_ < stop_) memmove(buffer_.data(), buffer_.data() + start_, stop_ - start_);
            stop_ -= start_;
            start_ = 0;
        }
        if (buffer_.size() - stop_ < CHUNK) buffer_.resize(stop_ + CHUNK);
        ssize_t n;
        do n = read(0, buffer_.data() + stop_, buffer_.size() - stop_); while (n < 0 && errno == EINTR);
        if (n <= 0) {
            failed_ = n < 0;
            ended_ = true;
            return;
        }
        stop_ += (size_t)n;
    }
    std::vector<char> buffer_;
    size_t start_ = 0, stop_ = 0;
    bool ended_ = false, failed_ = false;
};

/* THREADS threads (this one and THREADS-1 more) answering the slices of one batch. */
class Pool {
public:
    Pool(BWT *b, AlphabetStruct *alphabet, int threads) : b_(b), alphabet_(alphabet) {
        try {
            for (int t = 1; t < threads; ++t) workers_.emplace_back(&Pool::work, this);
        }
        catch (...) {  // the threads made so far are stopped
            stop();
            throw;
        }
    }
    ~Pool() { stop(); }
    /* batch.answers[s]: the answers of slice s; batch.failed: the first refused request, whose
     * slice holds the answers of the requests before it. */
    void run(Batch &batch) {
        size_t slices = (batch.ends.size() + SLICE - 1) / SLICE;
        batch.answers.assign(slices, std::string());
        failures_.assign(slices, NONE);
        messages_.assign(slices, std::string());
        {
            std::lock_guard<std::mutex> lock(mutex_);
            batch_ = &batch;
            slices_ = slices;
            next_.store(0);
            active_ = workers_.size();
            ++generation_;
        }
        start_.notify_all();
        drain(scratch_, buffer_);
        {
            std::unique_lock<std::mutex> lock(mutex_);
            done_.wait(lock, [this] { return active_ == 0; });
            batch_ = nullptr;
        }
        batch.failed = NONE;
        for (size_t s = 0; s < slices; ++s)
            if (failures_[s] != NONE) {
                batch.failed = failures_[s];
                batch.message = messages_[s];
                break;
            }
    }

private:
    void stop() {
        {
            std::lock_guard<std::mutex> lock(mutex_);
            stopping_ = true;
        }
        start_.notify_all();
        for (auto &worker : workers_)
            if (worker.joinable()) worker.join();
    }
    void drain(Scratch &scratch, std::string &buffer) {
        Batch &batch = *batch_;
        size_t s;
        while ((s = next_.fetch_add(1)) < slices_) {
            size_t first = s * SLICE, last = std::min(first + SLICE, batch.ends.size()), i = first;
            buffer.clear();
            try {
                for (; i < last; ++i) {
                    size_t begin = i ? batch.ends[i - 1] : 0;
                    answer(b_, alphabet_, batch.text.data() + begin, batch.ends[i] - begin, buffer, scratch);
                }
            }
            catch (const std::exception &error) {
                failures_[s] = i;
                messages_[s] = error.what();
            }
            batch.answers[s].assign(buffer);
        }
    }
    void work() {
        Scratch scratch;
        std::string buffer;
        unsigned long long seen = 0;
        while (true) {
            {
                std::unique_lock<std::mutex> lock(mutex_);
                start_.wait(lock, [&] { return stopping_ || generation_ != seen; });
                if (stopping_) return;
                seen = generation_;
            }
            drain(scratch, buffer);
            {
                std::lock_guard<std::mutex> lock(mutex_);
                if (--active_ == 0) done_.notify_one();
            }
        }
    }

    BWT *b_;
    AlphabetStruct *alphabet_;
    std::vector<std::thread> workers_;
    std::mutex mutex_;
    std::condition_variable start_, done_;
    bool stopping_ = false;
    unsigned long long generation_ = 0;
    size_t active_ = 0, slices_ = 0;
    std::atomic<size_t> next_{0};
    Batch *batch_ = nullptr;
    std::vector<size_t> failures_;
    std::vector<std::string> messages_;
    Scratch scratch_;
    std::string buffer_;
};

/* Writes the answers of each batch in order, in its own thread, while the next batch is read and
 * answered. One batch waits at most; put() waits while one does. */
class Writer {
public:
    Writer() : thread_(&Writer::run, this) {}
    ~Writer() { close(); }
    void put(std::vector<std::string> &&answers) {
        std::unique_lock<std::mutex> lock(mutex_);
        room_.wait(lock, [this] { return queue_.empty(); });
        queue_.push_back(std::move(answers));
        ready_.notify_one();
    }
    /* Every answer put is written (or run() has ended the process). */
    void finish() { close(); }

private:
    void close() {
        {
            std::lock_guard<std::mutex> lock(mutex_);
            closed_ = true;
        }
        ready_.notify_one();
        if (thread_.joinable()) thread_.join();
    }
    void run() {
        while (true) {
            std::vector<std::string> answers;
            {
                std::unique_lock<std::mutex> lock(mutex_);
                ready_.wait(lock, [this] { return !queue_.empty() || closed_; });
                if (queue_.empty()) return;
                answers = std::move(queue_.front());
                queue_.pop_front();
                room_.notify_one();
            }
            try {
                for (const std::string &part : answers) write_all(part.data(), part.size());
            }
            catch (const std::exception &error) {
                // v7: nobody reads the answers any more, so there is nothing to wait for or to put in order.
                // _exit: the other threads still use what exit() would take apart.
                std::string message = std::string(error.what()) + "\n";
                ssize_t ignored = write(STDERR_FILENO, message.data(), message.size());
                (void)ignored;
                _exit(2);
            }
        }
    }

    std::mutex mutex_;
    std::condition_variable ready_, room_;
    std::deque<std::vector<std::string> > queue_;
    bool closed_ = false;
    std::thread thread_;
};

static int thread_count(const char *text) {
    std::string value(text);
    if (value.empty() || value.size() > 3 || value.find_first_not_of("0123456789") != std::string::npos)
        throw std::runtime_error("Invalid thread count");
    int count = std::stoi(value);
    if (count < 1 || count > MAX_THREADS) throw std::runtime_error("Invalid thread count");
    return count;
}

static int session(const char *index, int threads, const char *next) {
    BWT *b = load(index);
    AlphabetStruct *alphabet = alloc_AlphabetStruct(b->alphabet, 0, 0);
    Pool pool(b, alphabet, threads);
    Writer writer;
    // Ready only after the whole part index is in memory and the threads run.
    write_all(READY, sizeof READY - 1);
    if (next) prefetch(next);  // after the load, so this part and the next never share the disk
    Requests requests;
    while (true) {
        Batch batch;
        requests.next(batch);
        if (batch.ends.empty()) break;
        pool.run(batch);
        if (batch.failed != NONE) {
            batch.answers.resize(batch.failed / SLICE + 1);
            writer.put(std::move(batch.answers));
            writer.finish();
            throw std::runtime_error(batch.message);
        }
        writer.put(std::move(batch.answers));
    }
    writer.finish();
    if (requests.failed()) throw std::runtime_error("Request stream failed");
    return 0;
}

int main(int argc, char **argv) {
    if (argc == 2 && std::string(argv[1]) == "--protocol") {
        std::cout << "kaiju-greedy-frontier-v7\n";
        return 0;
    }
    try {
        if (argc >= 3 && std::string(argv[1]) == "--session") {
            // v4: --session INDEX [THREADS]; since v5 --prefetch NEXT may end it.
            int last = argc;
            const char *next = nullptr;
            if (argc >= 5 && std::string(argv[argc - 2]) == "--prefetch") {
                next = argv[argc - 1];
                if (!*next) throw std::runtime_error("Invalid prefetch path");
                last = argc - 2;
            }
            if (last == 3 || last == 4)
                return session(argv[2], last == 4 ? thread_count(argv[3]) : 1, next);
        }
        if (argc != 4) {
            std::cerr << "Usage: kaiju-frontier INDEX.fmi REQUESTS.tsv RESPONSE.tsv\n"
                         "       kaiju-frontier --session INDEX.fmi [THREADS] [--prefetch NEXT.fmi]\n";
            return 2;
        }
        BWT *b = load(argv[1]);
        AlphabetStruct *alphabet = alloc_AlphabetStruct(b->alphabet, 0, 0);
        std::ifstream requests(argv[2]);
        std::ofstream out(argv[3]);
        if (!requests || !out) throw std::runtime_error("Cannot open protocol files");
        Scratch scratch;
        std::string line, answers;
        while (std::getline(requests, line)) {
            answers.clear();
            try {
                answer(b, alphabet, line.data(), line.size(), answers, scratch);
            }
            catch (...) {
                out << answers;
                throw;
            }
            out << answers;
        }
        // a read error is not the end of the requests, and the last write is checked.
        if (requests.bad() || !requests.eof()) throw std::runtime_error("Request stream failed");
        out.close();
        if (!out) throw std::runtime_error("Could not publish a complete response");
        return 0;
    }
    catch (const std::exception &error) {
        std::cerr << error.what() << '\n';
        return 2;
    }
}

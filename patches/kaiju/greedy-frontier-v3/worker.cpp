/* MetaPool experimental Kaiju FMI worker v3, GPLv3+, pinned upstream 1.10.3.
 * This is an observation protocol, not an independent classifier.
 *
 * v3 = v2 with interval-only answers. A/B/T requests answer the same E rows
 * as v1/v2 (same search code) but list no suffix occurrences (S rows): the
 * coordinator needs only interval lengths for its decisions and interval
 * emptiness for B. A new L request lists one bounded page of the occurrences
 * of one exact word (a finally chosen match), in this part's suffix-array
 * order, so the coordinator can merge parts in global suffix order and stop
 * after the taxa it needs. N/V and the --session transport are unchanged. */
#include <cmath>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>
extern "C" {
#include "bwt/bwt.h"
#include "bwt/sequence.h"
}

static const unsigned long long MAX_PAGE = 65536;

static std::vector<std::string> fields(const std::string &line) {
    std::vector<std::string> result;
    std::stringstream stream(line);
    std::string value;
    while (std::getline(stream, value, '\t')) result.push_back(value);
    return result;
}

static unsigned long long count_field(const std::string &value) {
    if (value.empty() || value.size() > 19 || value.find_first_not_of("0123456789") != std::string::npos)
        throw std::runtime_error("Invalid listing page field");
    return std::stoull(value);
}

static void endpoint(std::ostream &out, const std::string &id, int endpoint, int start, int length, IndexType *si) {
    out << "E\t" << id << '\t' << endpoint << '\t' << start << '\t' << length
        << '\t' << si[0] << '\t' << si[1] << '\n';
}

/* The v1 S rows, for ranks [first, last) of the current interval only. */
static void suffixes(BWT *b, std::ostream &out, const std::string &id, int endpoint,
                     IndexType first, IndexType last) {
    for (IndexType rank=first; rank<last; ++rank) {
        int iseq;
        IndexType pos;
        get_suffix(b->f, b->s, rank, &iseq, &pos);
        out << "S\t" << id << '\t' << endpoint << '\t' << b->s->seqTermOrder[iseq]
            << '\t' << pos << '\t' << b->s->ids[iseq] << '\n';
    }
}

static void answer(BWT *b, AlphabetStruct *alphabet, const std::string &line, std::ostream &out) {
    auto parts = fields(line);
    if (parts.size() < 3 || parts[1].empty()) throw std::runtime_error("Malformed request");
    const std::string id = parts[1];
    if (parts[0] == "N") {
        if (parts.size() != 3) throw std::runtime_error("Malformed object acknowledgement");
        out << "N\t" << id << '\n';
    }
    else if (parts[0] == "V") {
        if (parts.size() != 6) throw std::runtime_error("Malformed E-value request");
        unsigned int score = std::stoul(parts[2]);
        double query_len = std::stod(parts[3]), db_length = std::stod(parts[4]), threshold = std::stod(parts[5]);
        // Exactly the source constants, operation order, pow and > test.
        double bitscore = (0.3176 * score - (-2.009915479)) / 0.6931471805;
        double evalue = db_length * query_len * pow(2, -1 * bitscore);
        out << "V\t" << id << '\t' << bitscore << '\t' << evalue << '\t' << (evalue > threshold ? "reject" : "accept") << '\n';
    }
    else {
        const std::string query = parts[2];
        if (query.empty() || query.size() > 1000000 || query.find_first_not_of("ACDEFGHIKLMNPQRSTVWY") != std::string::npos)
            throw std::runtime_error("Unsupported tiny query alphabet/size");
        std::vector<char> seq(query.begin(), query.end());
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
            IndexType si[2]; InitialSI(b->f, seq[i], si);
            bool valid = si[0] < si[1];
            while (valid && i > (int)seq.size()-offset) {
                --i;
                if (UpdateSI(b->f, seq[i], si, NULL) == 0) valid=false;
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
    out << "Z\t" << id << '\n';
}

static BWT *load(const char *path) {
    FILE *file = fopen(path, "rb");
    if (!file) throw std::runtime_error("Cannot open pinned index");
    BWT *b = readIndexes(file);
    fclose(file);
    return b;
}

int main(int argc, char **argv) {
    if (argc == 2 && std::string(argv[1]) == "--protocol") {
        std::cout << "kaiju-greedy-frontier-v3\n";
        return 0;
    }
    try {
        if (argc == 3 && std::string(argv[1]) == "--session") {
            std::ios::sync_with_stdio(false);
            BWT *b = load(argv[2]);
            AlphabetStruct *alphabet = alloc_AlphabetStruct(b->alphabet, 0, 0);
            std::cout << std::setprecision(17);
            // Ready only after the whole part index is in memory.
            std::cout << "R\tkaiju-greedy-frontier-v3-session\n" << std::flush;
            std::string line;
            while (std::getline(std::cin, line)) {
                answer(b, alphabet, line, std::cout);
                std::cout.flush();
                if (!std::cout) throw std::runtime_error("Could not publish a complete response");
            }
            if (!std::cin.eof()) throw std::runtime_error("Request stream failed");
            return 0;
        }
        if (argc != 4) {
            std::cerr << "Usage: kaiju-frontier INDEX.fmi REQUESTS.tsv RESPONSE.tsv\n"
                         "       kaiju-frontier --session INDEX.fmi\n";
            return 2;
        }
        BWT *b = load(argv[1]);
        AlphabetStruct *alphabet = alloc_AlphabetStruct(b->alphabet, 0, 0);
        std::ifstream requests(argv[2]);
        std::ofstream out(argv[3]);
        if (!requests || !out) throw std::runtime_error("Cannot open protocol files");
        out << std::setprecision(17);
        std::string line;
        while (std::getline(requests, line)) answer(b, alphabet, line, out);
        if (!out) throw std::runtime_error("Could not publish a complete response");
        return 0;
    }
    catch (const std::exception &error) {
        std::cerr << error.what() << '\n';
        return 2;
    }
}

"""Generate the in-place index patches (two of them with the last checkpoint) from the pinned, untouched Kaiju source.

Kaiju's readIndexes (src/bwt/bwt.c) freads a part's .fmi into heap memory with one malloc per checkpoint
row of the FM index (src/bwt/fmicommon.h read_fmi_common): ~250 million blocks for a 93 GB part, which then
takes ~112 GiB of private memory, and every load copies the whole file. These edits read the file in place:

- readIndexes maps the whole file read-only and populates the mapping (MADV_POPULATE_READ, 1 GiB at a time)
  before it returns; a stream that cannot be mapped is read whole into one block of memory, every read
  checked. Either way each length is checked against the file's size. The BWT, the suffix-array checkpoints
  and the two FM checkpoint arrays are used where they lie; the alphabet, the sequence IDs, seqTermOrder,
  seqlengths and startLcode are copied, with the values the stock reader gives.
- index1 and index2 are read through fmi_index1/fmi_index2 (fmi.h), flat and unaligned (memcpy), by the
  two query functions that read them: fmi_chpt_value_with_dir (fmicommon.h) and InitialSI (bwt.c). The
  builder (kaiju-mkbwt, kaiju-mkfmi) still fills and writes the per-row arrays: its files are unchanged.
- suffixArray_decode_number reads an entry past the stored checkpoints as zero. mkbwt stores one checkpoint
  fewer than the ranks it samples when the sequence count is a multiple of the checkpoint distance and the
  length is not (suffixArray.c: ncheck = (len>>D) - (nseq>>D)); get_suffix can then ask for the entry after
  the last. The stock reader's buffer of a real part is a heap block glibc maps, whose unused tail reads
  zero; in place, the bytes after it are the FM index's header.

Two patchsets carry these edits beside the builds they replace (the Kaiju source of each is the old patch's,
byte for byte, plus these files):
- global-search-mem-lengths-v3: global-search-mem-lengths-v2 (MEM over parts, one pass per part) + these;
- global-search-greedy-frontier-v6: global-search-greedy-frontier-v5's -P queue export + these, and the
  worker patches/kaiju/greedy-frontier-v6/worker.cpp.

The last checkpoint: with those counts the entry after the last is not zero in truth but the place of the last
sampled rank, which mkfmi left out of the index. get_suffix stopped at that rank and answered «protein 0» for about 32
positions of one protein; mpmem and mpgreedy, which check every place against the protein, ended the whole job there.
Two more patchsets, the ones in use, walk on past the missing checkpoint (stored_checkpoint, bwt.c), so
every index already built answers right:
- global-search-mem-lengths-v4: v3 + that walk;
- global-search-greedy-frontier-v7: v6 + that walk, worker patches/kaiju/greedy-frontier-v7/worker.cpp.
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
PATCHES = ROOT / "patches/kaiju"
IN_PLACE = "kaiju-index-in-place-v1"  # the capability both builds add to their protocols
LAST_CHECKPOINT = "kaiju-index-last-checkpoint-v1"  # and the two that walk past the missing checkpoint

FMI_FIELDS = r"""  int *startLcode;    // start numbers for byte encoding of letter and number
  // MetaPool: index1 and index2 as they lie in the index file (fmi_in_place): N1 and N2 rows of
  // alen values, not aligned. The query functions read the checkpoints only through fmi_index1 and
  // fmi_index2; the builder (makeIndex) fills and writes the per-row arrays above and sets these NULL.
  const uchar *flat1;
  const uchar *flat2;
} FMI;


#ifndef __cplusplus
/* MetaPool, C only. A checkpoint value, read with memcpy: the flat arrays are not aligned. An FMI of
   rows (read_fmi, makeIndex; no search uses one now) is read as before. */
static inline IndexType fmi_index1(const FMI *f, IndexType row, int c) {
  IndexType value;
  if (!f->flat1) return f->index1[row][c];
  memcpy(&value, f->flat1 + ((size_t)row * (size_t)f->alen + (size_t)c) * sizeof(IndexType), sizeof(IndexType));
  return value;
}

static inline ushort fmi_index2(const FMI *f, IndexType row, int c) {
  ushort value;
  if (!f->flat2) return f->index2[row][c];
  memcpy(&value, f->flat2 + ((size_t)row * (size_t)f->alen + (size_t)c) * sizeof(ushort), sizeof(ushort));
  return value;
}

/* An index file read in place (readIndexes, bwt.c). fmi_image_take gives the start of the next n bytes of
   the image [*at, end) and moves *at past them. An image shorter than its headers say, a header giving a
   negative count or a size beyond memory, and memory that cannot be had end the program: the stock reader
   went on with what it had. */
static inline void fmi_image_fail(const char *message) {
  fprintf(stderr, "%s\n", message);
  exit(EXIT_FAILURE);
}

static inline const uchar *fmi_image_take(const uchar **at, const uchar *end, size_t n) {
  const uchar *start = *at;
  if ((size_t)(end - start) < n) fmi_image_fail("The index file is shorter than its headers say.");
  *at = start + n;
  return start;
}

static inline void fmi_image_copy(const uchar **at, const uchar *end, void *to, size_t n) {
  const uchar *from = fmi_image_take(at, end, n);
  if (n) memcpy(to, from, n);
}

static inline size_t fmi_image_bytes(long count1, long count2, size_t width) {
  if (count1 < 0 || count2 < 0) fmi_image_fail("The index file gives a negative size.");
  if (count2 && (size_t)count1 > ((size_t)-1) / (size_t)count2) fmi_image_fail("The index file gives a size beyond memory.");
  if (width && (size_t)count1 * (size_t)count2 > ((size_t)-1) / width) fmi_image_fail("The index file gives a size beyond memory.");
  return (size_t)count1 * (size_t)count2 * width;
}

static inline void *fmi_image_alloc(size_t n) {
  void *memory = malloc(n ? n : 1);
  if (!memory) fmi_image_fail("Could not allocate memory for the index.");
  return memory;
}
#endif
"""

FMI_HEADER = [
    ('#include "common.h"\n',
     '#include "common.h"\n\n#ifndef __cplusplus  // MetaPool: for the in-place readers below (C only)\n'
     '#include <stdlib.h>\n#include <string.h>\n#endif\n'),
    ("  int *startLcode;    // start numbers for byte encoding of letter and number\n} FMI;\n", FMI_FIELDS),
    ("FMI *read_fmi(FILE *fp);\n",
     "FMI *read_fmi(FILE *fp);\nFMI *fmi_in_place(const uchar **at, const uchar *end);  // MetaPool\n"),
]

FMICOMMON = [
    ("  return f->index1[chpt1][c] + f->index2[chpt2][c];\n",
     "  return fmi_index1(f, chpt1, c) + fmi_index2(f, chpt2, c);  // MetaPool: the flat arrays\n"),
    ("  f->alen = alen;\n  f->bwt = bwt;\n",
     "  f->alen = alen;\n  f->bwt = bwt;\n  f->flat1 = NULL;  // MetaPool: the builder's FMI is not read in place\n"
     "  f->flat2 = NULL;\n"),
    ("  f->bwt=NULL;\n",
     "  f->bwt=NULL;\n  f->flat1=NULL;  // MetaPool: no longer used by readIndexes\n  f->flat2=NULL;\n"),
]

COMPACTFMI = [
    ("  fread(f->startLcode,sizeof(int),f->alen+1,fp);\n  fmi_fill_codes(f->alen,f->startLcode);\n  return f;\n}\n",
     "  fread(f->startLcode,sizeof(int),f->alen+1,fp);\n  fmi_fill_codes(f->alen,f->startLcode);\n  return f;\n}\n"
     + r"""


/* MetaPool: the FMI as it lies in an index file image, from *at on (read_fmi's fields, in place). The
   BWT and the two checkpoint arrays are pointers into the image, read through fmi_index1 and fmi_index2;
   startLcode is copied and the codes filled as read_fmi does.

   Checked first, as mkfmi writes them (alloc_FMI_common, find_startLcode), so that no search reads outside
   the arrays: the row counts are those of the BWT length, and startLcode starts at 0, rises
   by 2 or more a letter and ends at 256. The stock reader went on with whatever a damaged file said. A BWT of
   512 letters, whose stock N2 is one row short of what FMindex reads (alloc_FMI_common tests N1 for N2), is
   refused here too. */
FMI *fmi_in_place(const uchar **at, const uchar *end) {
  int a;
  FMI *f = (FMI *)fmi_image_alloc(sizeof(FMI));
  memset(f, 0, sizeof(FMI));
  fmi_image_copy(at, end, &(f->alen), sizeof(int));
  fmi_image_copy(at, end, &(f->bwtlen), sizeof(IndexType));
  fmi_image_copy(at, end, &(f->N1), sizeof(int));
  fmi_image_copy(at, end, &(f->N2), sizeof(int));
  if (f->alen < 1 || f->alen > 256 || f->bwtlen < 1
      || (IndexType)f->N1 != ((f->bwtlen-1)>>ex1)+2 || (IndexType)f->N2 != ((f->bwtlen-1)>>ex2)+2)
    fmi_image_fail("The index file's FM index does not match its BWT length.");
  f->bwt = (uchar *)fmi_image_take(at, end, fmi_image_bytes(f->bwtlen, 1, 1));
  f->index1 = NULL;
  f->index2 = NULL;
  f->flat1 = fmi_image_take(at, end, fmi_image_bytes(f->N1, f->alen, sizeof(IndexType)));
  f->flat2 = fmi_image_take(at, end, fmi_image_bytes(f->N2, f->alen, sizeof(ushort)));
  f->startLcode = (int *)fmi_image_alloc(fmi_image_bytes((long)f->alen + 1, 1, sizeof(int)));
  fmi_image_copy(at, end, f->startLcode, fmi_image_bytes((long)f->alen + 1, 1, sizeof(int)));
  if (f->startLcode[0] != 0 || f->startLcode[f->alen] != 256)
    fmi_image_fail("The index file's letter codes are out of range.");
  /* find_startLcode gives each letter at least 2 codes (for alphabets of up to 128 letters, which stock Kaiju's
     encoder needs anyway); with one, every count would be the escape code and fmi_bwt2number would scan past
     the BWT. Compared in long: the values are the file's. */
  for (a = 0; a < f->alen; ++a)
    if ((long)f->startLcode[a+1] - (long)f->startLcode[a] < 2)
      fmi_image_fail("The index file's letter codes are not as kaiju-mkfmi writes them.");
  fmi_fill_codes(f->alen, f->startLcode);
  return f;
}
"""),
]

SUFFIX_ARRAY_H = [
    ("  long val = uchar2long( (s->sa + k * s->nbytes), s->nbytes);\n",
     r"""  /* MetaPool: an entry past the stored checkpoints reads as zero. mkbwt stores one checkpoint fewer
     than the ranks it samples when the sequence count is a multiple of the checkpoint distance and the length
     is not (suffixArray.c: ncheck = (len>>chpt_exp) - (nseq>>chpt_exp)), and get_suffix can then ask for the
     entry after the last. The stock reader's buffer of a real part is a heap block glibc maps, whose unused
     tail reads zero; read in place, the bytes after it are the FM index's header. A negative entry (a walk
     that starts at a separator's rank, which no search asks for) reads as zero as well, not before the
     buffer. */
  long val = (k >= 0 && k < s->ncheck) ? uchar2long( (s->sa + k * s->nbytes), s->nbytes) : 0;
"""),
    ("void read_suffixArray_body(suffixArray *s, FILE *fp);\n",
     "void read_suffixArray_body(suffixArray *s, FILE *fp);\n"
     "suffixArray *suffixArray_in_place(const uchar **at, const uchar *end);  // MetaPool\n"),
]

SUFFIX_ARRAY_C = [
    ("void read_suffixArray_body(suffixArray *s, FILE *fp) {\n"
     "  s->sa = (uchar *)malloc(s->ncheck*s->nbytes*sizeof(uchar));\n"
     "  fread(s->sa,sizeof(uchar),s->ncheck*s->nbytes,fp);\n}\n",
     "void read_suffixArray_body(suffixArray *s, FILE *fp) {\n"
     "  s->sa = (uchar *)malloc(s->ncheck*s->nbytes*sizeof(uchar));\n"
     "  fread(s->sa,sizeof(uchar),s->ncheck*s->nbytes,fp);\n}\n"
     + r"""


/* MetaPool: the suffix-array header and checkpoints as they lie in an index file image, from *at on
   (read_suffixArray_header, then read_suffixArray_body, in place). The checkpoints s->sa are a pointer into
   the image. The IDs are copied into one block of NUL-terminated strings, each its length byte long as
   readString reads it; seqTermOrder and seqlengths are copied.

   The header is checked as mkbwt writes it (init_suffixArray, suffixArray_set_masks): a checkpoint distance
   2^chpt_exp below 2^31 and the checkpoint count of the length; the bits of a sequence number and of a
   position, the mask of the latter and the entry's bytes (1 to 8) as they follow from them, the position
   below 2^31 as the stock int shift of the mask needs. The stock reader went on with
   whatever a damaged file said. */
suffixArray *suffixArray_in_place(const uchar **at, const uchar *end) {
  int i;
  size_t total = 0, left;
  const uchar *ids;
  char *block;
  suffixArray *s = (suffixArray *)fmi_image_alloc(sizeof(suffixArray));
  memset(s, 0, sizeof(suffixArray));

  fmi_image_copy(at, end, &(s->len), sizeof(IndexType));
  fmi_image_copy(at, end, &(s->ncheck), sizeof(IndexType));
  fmi_image_copy(at, end, &(s->chpt_exp), sizeof(int));
  fmi_image_copy(at, end, &(s->nbytes), sizeof(int));
  fmi_image_copy(at, end, &(s->sbits), sizeof(int));
  fmi_image_copy(at, end, &(s->pbits), sizeof(int));
  fmi_image_copy(at, end, &(s->mask), sizeof(long));
  fmi_image_copy(at, end, &(s->check), sizeof(long));
  fmi_image_copy(at, end, &(s->nseq), sizeof(int));
  if (s->nseq < 1 || s->len < s->nseq
      || s->chpt_exp < 0 || s->chpt_exp > 30
      || s->ncheck != (s->len>>s->chpt_exp) - (s->nseq>>s->chpt_exp)
      || s->check != (long)((1<<s->chpt_exp)-1)
      || s->sbits != bitsNeeded(s->nseq) || s->pbits < 0 || s->pbits > 30
      || s->mask != (long)((1<<s->pbits)-1)
      || s->nbytes != (7+s->sbits+s->pbits)/8)
    fmi_image_fail("The index file's suffix-array header is not consistent.");

  s->ids = (char **)fmi_image_alloc(fmi_image_bytes(s->nseq, 1, sizeof(char *)));
  ids = *at;
  for (i = 0; i < s->nseq; ++i) {
    size_t l = *fmi_image_take(at, end, 1);
    fmi_image_take(at, end, l);
    total += l + 1;
  }
  block = (char *)fmi_image_alloc(total);
  left = total;
  *at = ids;
  for (i = 0; i < s->nseq; ++i) {
    size_t l = *fmi_image_take(at, end, 1);
    const uchar *name = fmi_image_take(at, end, l);
    // the second reading of the IDs must fit the block the first one measured
    if (l + 1 > left) fmi_image_fail("The index file changed while it was read.");
    if (l) memcpy(block, name, l);
    block[l] = '\0';
    s->ids[i] = block;
    block += l + 1;
    left -= l + 1;
  }
  s->seqTermOrder = (int *)fmi_image_alloc(fmi_image_bytes(s->nseq, 1, sizeof(int)));
  fmi_image_copy(at, end, s->seqTermOrder, fmi_image_bytes(s->nseq, 1, sizeof(int)));
  s->seqlengths = (IndexType *)fmi_image_alloc(fmi_image_bytes(s->nseq, 1, sizeof(IndexType)));
  fmi_image_copy(at, end, s->seqlengths, fmi_image_bytes(s->nseq, 1, sizeof(IndexType)));

  s->sa = (uchar *)fmi_image_take(at, end, fmi_image_bytes(s->ncheck, s->nbytes, 1));
  s->maxlength = 0;
  s->hash = NULL;
  s->hash_step = 0;
  return s;
}
"""),
]

BWT_H = [
    ("BWT *readIndexes(FILE *fp);\n",
     "BWT *readIndexes(FILE *fp);\n"
     "extern int index_in_place;  // MetaPool: 1 when the last readIndexes mapped and populated its\n"
     "                            // file, 2 mapped it and populated it in part, 0 read it into memory\n"),
]

READ_INDEXES = r"""/* MetaPool: index files read in place.

	 The stock reader (read_BWT_header, read_suffixArray_header and _body, read_fmi; still there for other
	 callers) freads a part into heap memory, one malloc per FM checkpoint row (fmicommon.h read_fmi_common):
	 ~250 million blocks for a 93 GB part, which then took ~112 GiB. readIndexes maps the whole file
	 read-only instead and populates the mapping before it returns: the file is read once, in order, when
	 the page cache does not hold it, the search takes no page faults while its pages stay, and processes on
	 one part share them. The BWT, the suffix-array checkpoints and the FM checkpoints are used where they
	 lie (suffixArray_in_place, fmi_in_place); the alphabet, the IDs, seqTermOrder, seqlengths and
	 startLcode are copied, with the stock reader's values. A stream that cannot be mapped is read whole
	 into one block of memory, the same layout, every read checked. The image lives as long as the
	 process, as the stock reader's memory did. index_in_place says which way the last index was read:
	 0 read into memory, 1 mapped and populated, 2 mapped and populated in part (the kernel had no memory
	 for the rest, which the search then reads as it touches it).

	 The headers are checked against each other as mkbwt and mkfmi write them; the data
	 itself is the pinned file's (MetaPool checks each part's SHA-256 before it is searched). A file must
	 not change while it is mapped: MetaPool never rewrites a database file in place, and a file deleted
	 or replaced by rename keeps its mapped pages. */
int index_in_place = 0;

/* Fault the mapping in, in order, 1 GiB at a time (MADV_POPULATE_READ); 1 when every page is in. Memory
	 the kernel cannot give (ENOMEM) leaves the rest to be read as the search touches it (0). A kernel or a
	 sandbox without MADV_POPULATE_READ (before 5.14: EINVAL; a filter: EPERM, ENOSYS) or with no resource
	 for it now (EAGAIN) has every page touched instead; a page that cannot be read (EFAULT: the file is
	 shorter than when it was mapped; EHWPOISON) ends the program. */
static int populate_image(uchar *image, size_t size) {
	const size_t step = (size_t)1 << 30;
	size_t done = 0;
	int complete = 1;
	madvise(image, size, MADV_SEQUENTIAL);
	while (done < size) {
		size_t n = size - done < step ? size - done : step;
#ifdef MADV_POPULATE_READ
		if (madvise(image + done, n, MADV_POPULATE_READ) == 0) { done += n; continue; }
		if (errno == EINTR) continue;
		if (errno == ENOMEM) { complete = 0; break; }
		if (errno != EINVAL && errno != EPERM && errno != ENOSYS && errno != EAGAIN) {
			fprintf(stderr, "Could not read the index file: %s\n", strerror(errno));
			exit(EXIT_FAILURE);
		}
#endif
		{
			volatile uchar sink = 0;
			long page = sysconf(_SC_PAGESIZE);
			size_t i, stride = page > 0 ? (size_t)page : 4096;
			for (i = done; i < size; i += stride) sink ^= image[i];
			done = size;
		}
	}
	madvise(image, size, MADV_NORMAL);
	return complete;
}

/* The stream read whole into one block of memory: `*size` bytes when known (a regular file), else to its
	 end. A read error ends the program; a short file is found by the layout checks. */
static uchar *read_image(FILE *fp, size_t *size) {
	size_t capacity = *size ? *size : (size_t)1 << 20, used = 0;
	uchar *image = (uchar *)fmi_image_alloc(capacity);
	while (1) {
		size_t n;
		if (used == capacity) {
			uchar *larger;
			if (*size) break;
			if (capacity > ((size_t)-1) / 2) fmi_image_fail("The index file is too large.");
			capacity *= 2;
			larger = (uchar *)realloc(image, capacity);
			if (!larger) fmi_image_fail("Could not allocate memory for the index.");
			image = larger;
		}
		n = fread(image + used, 1, capacity - used, fp);
		used += n;
		if (n == 0) {
			if (ferror(fp)) fmi_image_fail("Could not read the index file.");
			break;
		}
	}
	*size = used;
	return image;
}

/*
	 Read indexes from one file (made by mkfmi) and resturn in BWT struct
	 */
BWT *readIndexes(FILE *fp) {
	struct stat status;
	size_t size = 0;
	uchar *image = NULL;
	const uchar *at, *end;
	BWT *b;
	int fd = fileno(fp);

	index_in_place = 0;
	if (fd >= 0 && fstat(fd, &status) == 0 && S_ISREG(status.st_mode) && status.st_size > 0 && ftell(fp) == 0) {
		void *map;
		size = (size_t)status.st_size;
		map = mmap(NULL, size, PROT_READ, MAP_SHARED, fd, 0);
		if (map != MAP_FAILED) {
			image = (uchar *)map;
			index_in_place = populate_image(image, size) ? 1 : 2;
		}
	}
	if (!image) image = read_image(fp, &size);

	at = image;
	end = image + size;
	b = (BWT *)fmi_image_alloc(sizeof(BWT));
	memset(b, 0, sizeof(BWT));
	fmi_image_copy(&at, end, &(b->len), sizeof(IndexType));
	fmi_image_copy(&at, end, &(b->nseq), sizeof(int));
	fmi_image_copy(&at, end, &(b->alen), sizeof(int));
	if (b->alen < 1 || b->alen > 256 || b->nseq < 1 || b->len < b->nseq)
		fmi_image_fail("The index file's BWT header is not consistent.");
	b->alphabet = (char *)fmi_image_alloc(fmi_image_bytes((long)b->alen + 1, 1, 1));
	fmi_image_copy(&at, end, b->alphabet, fmi_image_bytes(b->alen, 1, 1));
	b->alphabet[b->alen] = '\0';
	b->bwt = NULL;
	b->s = suffixArray_in_place(&at, end);
	b->f = fmi_in_place(&at, end);
	// mkfmi writes the three headers from one BWT
	if (b->s->len != b->len || b->s->nseq != b->nseq || b->f->bwtlen != b->len || b->f->alen != b->alen)
		fmi_image_fail("The index file's headers do not match each other.");
	return b;
}
"""

BWT_C = [
    ("#include <pthread.h>\n",
     "#include <pthread.h>\n#include <errno.h>  // MetaPool: readIndexes maps the index file\n"
     "#include <sys/mman.h>\n#include <sys/stat.h>\n#include <unistd.h>\n"),
    ("/*\n\t Read indexes from one file (made by mkfmi) and resturn in BWT struct\n\t */\n"
     "BWT *readIndexes(FILE *fp) {\n\tBWT *b=read_BWT_header(fp);\n\n\tb->bwt=NULL;\n\n"
     "\tb->s = read_suffixArray_header(fp);\n\tread_suffixArray_body(b->s, fp);\n\tb->f = read_fmi(fp);\n\n"
     "\treturn b;\n}\n", READ_INDEXES),
    ("\tsi[0]=f->index1[r][ct];\n\tif (ct<f->alen-1) si[1]=f->index1[r][ct+1];\n",
     "\tsi[0]=fmi_index1(f, r, ct);  // MetaPool: the flat array\n"
     "\tif (ct<f->alen-1) si[1]=fmi_index1(f, r, ct+1);\n"),
]

EDITS = {
    "src/bwt/fmi.h": FMI_HEADER,
    "src/bwt/compactfmi.h": FMI_HEADER,  # the same struct under the same guard: both must change alike
    "src/bwt/fmicommon.h": FMICOMMON,
    "src/bwt/compactfmi.c": COMPACTFMI,
    "src/bwt/suffixArray.h": SUFFIX_ARRAY_H,
    "src/bwt/suffixArray.c": SUFFIX_ARRAY_C,
    "src/bwt/bwt.h": BWT_H,
    "src/bwt/bwt.c": BWT_C,
}

# the walk that knows which checkpoints are stored. The guard in suffixArray_decode_number stays, for a rank no
# search asks for.
WALK_PAST = [
    ("/* Find suffix for suffix number i\n",
     r"""/* MetaPool: whether rank i has a checkpoint in the index. mkbwt counts its checkpoints as
	 (len>>chpt_exp) - (nseq>>chpt_exp) (suffixArray.c), one fewer than the ranks it samples when the
	 sequence count is a multiple of the checkpoint distance and the length is not, and mkfmi copies as many
	 as it counted: the last one is not in the index. The stock loop below stopped at that rank all the same
	 and read what lay after the checkpoints, so about 32 positions of one protein were given as places in
	 protein 0. Now the walk goes on to a stored checkpoint, or to the start of the protein. */
static inline int stored_checkpoint(const suffixArray *s, IndexType i) {
	return !(i & s->check) && (i>>s->chpt_exp)-((s->nseq-1)>>s->chpt_exp)-1 < s->ncheck;
}


/* Find suffix for suffix number i
"""),
    ("\twhile ( c && (i & s->check) ) {\n",
     "\twhile ( c && !stored_checkpoint(s, i) ) {  // MetaPool\n"),
]
GUARD_ONLY = [
    (SUFFIX_ARRAY_H[0][0],
     r"""  /* MetaPool: an entry that is not stored reads as zero. get_suffix no longer asks for one (bwt.c,
     stored_checkpoint); a rank below the sequence count, which no search asks for, would give a negative entry:
     zero as well, not what lies before the buffer. */
  long val = (k >= 0 && k < s->ncheck) ? uchar2long( (s->sa + k * s->nbytes), s->nbytes) : 0;
"""),
    SUFFIX_ARRAY_H[1],
]
LAST_CHECKPOINT_EDITS = {**EDITS, "src/bwt/suffixArray.h": GUARD_ONLY, "src/bwt/bwt.c": WALK_PAST + BWT_C}

# new patchset: (the patchset whose Kaiju source it extends, protocol keys, notes, the edits of src/bwt)
PATCHSETS = {
    "global-search-mem-lengths-v3": (
        "global-search-mem-lengths-v2",
        dict(protocols=["kaiju-mem-lengths-v2", IN_PLACE], status="experimental", ordinary_mode_preserved=True,
             output_chunk_threshold_bytes=65536, complete_lines_only=True, thread_chunks_may_interleave=True),
        "MEM v2's patch (-W, -Q, -Y: the same rows, byte for byte) and the index read in place: readIndexes maps the "
        "part's .fmi and populates the mapping, the FM checkpoints are read flat.", EDITS),
    "global-search-greedy-frontier-v6": (
        "global-search-greedy-frontier-v5",
        dict(protocols=["kaiju-greedy-queue-v1", "kaiju-greedy-frontier-v6", "kaiju-greedy-frontier-v3-session",
                        "kaiju-greedy-frontier-v4-threads", "kaiju-greedy-frontier-v5-prefetch", IN_PLACE],
             added_files={"greedy-frontier-v6/worker.cpp": None}, status="experimental-tiny-only"),
        "Kaiju source patch: v5's -P queue export, byte for byte, and the index read in place. The added "
        "worker answers every request with v5's bytes (v3's) and the v3 session ready line; its --prefetch no "
        "longer drops its own part's pages (they are its index now) and asks the free memory again every 128 MiB.", EDITS),
    "global-search-mem-lengths-v4": (
        "global-search-mem-lengths-v2",
        dict(protocols=["kaiju-mem-lengths-v2", IN_PLACE, LAST_CHECKPOINT], status="experimental",
             ordinary_mode_preserved=True, output_chunk_threshold_bytes=65536, complete_lines_only=True,
             thread_chunks_may_interleave=True),
        "v3, and the walk of get_suffix goes on past the last checkpoint kaiju-mkbwt counts out of an index whose "
        "sequence count is a multiple of 32: the places of about 32 positions of one protein, which plain Kaiju "
        "gives as places in protein 0. Every other row is v3's (v2's).", LAST_CHECKPOINT_EDITS),
    "global-search-greedy-frontier-v7": (
        "global-search-greedy-frontier-v5",
        dict(protocols=["kaiju-greedy-queue-v1", "kaiju-greedy-frontier-v7", "kaiju-greedy-frontier-v3-session",
                        "kaiju-greedy-frontier-v4-threads", "kaiju-greedy-frontier-v5-prefetch", IN_PLACE, LAST_CHECKPOINT],
             added_files={"greedy-frontier-v7/worker.cpp": None}, status="experimental-tiny-only"),
        "v6, and the walk of get_suffix goes on past the last checkpoint kaiju-mkbwt counts out of an index whose "
        "sequence count is a multiple of 32; every other answer is v6's byte for byte. A worker that cannot "
        "write its answers ends at once.", LAST_CHECKPOINT_EDITS),
}


def edit(name: str, replacements) -> tuple[dict, str]:
    original = (SOURCE / name).read_bytes().replace(b"\r\n", b"\n").decode()
    if not original.endswith("\n"):
        raise ValueError(name + " must end with a newline")
    patched = original
    for before, after in replacements:
        if patched.count(before) != 1:
            raise ValueError(f"Expected one anchor in {name}: {before[:60]!r}")
        patched = patched.replace(before, after)
    hashes = dict(base_sha256=hashlib.sha256(original.encode()).hexdigest(),
                  patched_sha256=hashlib.sha256(patched.encode()).hexdigest())
    diff = "".join(difflib.unified_diff(original.splitlines(True), patched.splitlines(True),
                                        fromfile="a/" + name, tofile="b/" + name))
    return hashes, diff


def generate() -> None:
    for patchset, (base, keys, notes, edits) in PATCHSETS.items():
        files, diffs = {}, []
        for name, replacements in edits.items():
            files[name], diff = edit(name, replacements)
            diffs.append(diff)
        in_place = "".join(diffs).encode()
        base_patch = (PATCHES / (base + ".patch")).read_bytes()
        base_meta = json.loads((PATCHES / (base + ".json")).read_text(encoding="utf-8"))
        if hashlib.sha256(base_patch).hexdigest() != base_meta["patch_sha256"] or not base_patch.endswith(b"\n"):
            raise ValueError("Base patch differs from its metadata: " + base)
        if set(base_meta["source_files"]) & set(files):
            raise ValueError("Base patch touches the in-place files: " + base)
        patch = base_patch + in_place
        metadata = dict(schema_version=1, patchset=patchset, upstream_commit=kaiju_pins.COMMIT,
                        patch_sha256=hashlib.sha256(patch).hexdigest(),
                        source_files={**base_meta["source_files"], **files})
        keys = dict(keys)
        if "added_files" in keys:
            keys["added_files"] = {relative: hashlib.sha256((PATCHES / relative).read_bytes()).hexdigest()
                                   for relative in keys["added_files"]}
        metadata.update(keys, based_on=base, notes=notes, equivalence_certified=False)
        (PATCHES / (patchset + ".patch")).write_bytes(patch)
        (PATCHES / (patchset + ".json")).write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        print(patchset, metadata["patch_sha256"])


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter).parse_args()
    generate()

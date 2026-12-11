/*
 * itila2b_core.c: CW decoder candidate, a sender model in place of itila2's decode chain.
 *
 * Envelope (200 Hz) in, text out, same API as itila2_core.c (itila.h).  One call, decode_window:
 *
 *   1. Overs (find_overs): the window is cut where the key-down level steps (another sender) or
 *      the band falls quiet; the quiet stretches between are overs too.
 *   2. Evidence, per over: its fades are taken out (level_flat: each element clear of the noise
 *      scaled by its own height, the gaps by their neighbours'; where none stands clear, the
 *      key-down level followed in 0.5 s blocks); a two-level
 *      Gaussian fit (fit_levels: key down, key up, one variance) then gives each sample a log
 *      likelihood ratio (LLR), mark over space.  An over whose levels do not separate (SEP_MIN)
 *      is silence.
 *   3. Sender model (fit): five log-normal durations (dit, dah, element gap, letter gap, word
 *      gap).  An explicit-duration (semi-Markov) Viterbi over the LLR's zero crossings finds the
 *      keying; the durations are refitted from it (hard EM, held to the model it came from by
 *      PRIOR_N).  The
 *      models carried from earlier windows race cold starts at standard, wide and tight spacing
 *      at the speed that scores best; the best score wins.  One model reads the window; an over
 *      with OVER_MARKS marks, where the window holds several, is read again with its own.
 *   4. Gate (gate_stretches): keying between long silences must earn GATE_RATE_MIN nats per
 *      second from the model that read it and hold dits and dahs both, or it is silence.
 *   5. Text (beam_text): a beam over the keying found keeps near-tie dit/dah and gap classes
 *      open for the Morse table and the token prior (known calls, common words, a monitor's
 *      words).  It does not move the keying's edges.
 *   6. Commit (commit_cut): text up to the last word gap; the envelope after it is carried
 *      into the next call.  The Live Monitor (itila2_stream_step) commits by the same rule.
 *
 * Not from itila2: itila_feed's "call\n" result (there is one text per window, so no callsign-only
 * result); itila2_set_opts and itila2_set_monitor's per_over are accepted and do nothing.
 *
 * Compile:
 *   gcc -O3 -march=native -ffast-math -shared -fPIC -pthread -o libitila2b.so itila2b_core.c -lm
 */

#include "itila.h"
#include "itila2b_core.h"
#include <math.h>
#include <string.h>
#include <stdlib.h>
#include <ctype.h>
#include <stdint.h>
#include <pthread.h>

#define BAYES_RATE   200
#define MAX_ENV      16384    /* samples per decode: carry + window (82 s) */
#define CARRY_MAX    4000     /* 20 s: longest unfinished word carried into the next window */
#define MAX_TEXT     2048
#define RESULT_BUF   2048
#define MAX_SYM      8        /* [guess] symbol buffer: longest Morse character is 6 marks */
#define MAX_BEAM     64       /* [guess] working beam before pruning */
#define MAX_TEXTS    32       /* [guess] hypotheses kept */
#define MAX_WORD_POW 64       /* [guess] words with a power reading kept per window */
#define STREAM_TAIL  64       /* [guess] samples of a monitor step's end kept to find it in the next step's window */

/* The decoder's speed range, a design limit (WX7V: everyday CW is never above 35 WPM; the decoder's
 * ceiling is 35).  Letting OVER_MARKS dits carry a model past it was tried 2026-12-11: no scored
 * character changed and the nets' unmatched text grew 13 to 30% (models fitted to key clicks). */
#define WPM_MIN      8.0
#define WPM_MAX      35.0
#define DTAB         1024     /* samples: the duration tables' length (memory only; idle_len is the timing) */
#define DMIN         2        /* [derived] samples: shortest mark or gap (10 ms) the Viterbi and tables allow */
#define N_CLS        5
enum { C_DIT, C_DAH, C_GE, C_GL, C_GW };

/* Where each constant below comes from: [def] Morse's definition, [derived] from another constant
 * or the model, [measured] on recordings (which ones), [itila2] carried over, [guess] a round figure
 * never fitted.  A [measured] or [guess] value has been tested only on the itila2b-baseline set. */

/* Sender model priors: standard ratios hold a class until its own durations outweigh PRIOR_N. */
#define PRIOR_N      3.0      /* [guess] pseudo-counts behind a class's prior centre and spread */
#define SD_LO        0.10     /* [guess] log-normal spread limits: 10% (a keyer) to 45% */
#define SD_HI        0.45
#define WORD_IDLE_X  6.0      /* [guess] a gap over this many of the sender's letter gaps is idle time, not a word
                               * gap: 2.6 standard word gaps.  Nothing longer is timed, and idle ends a gated
                               * stretch, so both follow the sender's speed (2 s and 1.5 s fixed before) */
#define FIT_ITERS    5        /* [guess] refits per start; a fit stops sooner when its score stops rising */
#define GE_MIN       (-0.92)  /* [measured] log 0.4: no element gap centre under 0.4 dit; the heaviest fist
                               * measured, WX7V's sideswiper (selftx2), sends 0.6 to 0.8 */
#define CLS_STEP     0.47     /* [guess] log 1.6, about two prior spreads: a dah over a dit, a letter gap over an
                               * element gap, a word gap over a letter gap, at least; the classes stay in order */
#define N_BANK       2        /* [def] models carried per handle: the two sides of a QSO */
#define OVER_MARKS   25       /* [derived] marks before an over is read with, and carries, a model of its own: about
                               * 24 gaps, 7 of them letter gaps (0.30), twice PRIOR_N for the scarcest class fitted */

/* Overs.  These times and ratios are about the level (fading, who is sending), not the keying, so
 * they do not follow the sender's speed. */
#define BLK          100      /* [guess] 0.5 s level blocks: several elements at any speed in range */
#define BLK_PCT      90.0     /* [guess] a block's key-down level: CW is key-down for over a tenth of a block */
#define ACT_X        6.0      /* [guess] a block whose level is this many times the noise (the window's 20th
                               * percentile) holds a signal; noise alone gives 3.2 (Rayleigh, 90th over 20th) */
#define OVER_GAP_BLK 3        /* [guess] 1.5 s of quiet blocks ends an over */
#define LEVEL_JUMP   4.0      /* [guess] a 12 dB level step, two blocks running, is another sender */
#define REST_MIN_BLK 4        /* [guess] a quiet stretch of 2 s or more is fitted on its own */
#define SIG_MIN_BLK  4        /* [guess] a signal over has 2 s of signal blocks; a shorter burst is fitted with
                               * the quiet around it */
#define ELEM_FLOOR   (1.0 / LEVEL_JUMP)   /* [derived] an element within LEVEL_JUMP of its block's level is this
                               * sender's, and is scaled by its own height */
#define ELEM_MIN     ((int)(0.6 * BAYES_RATE / WPM_MAX) + 1)   /* [derived] samples: over half the shortest dit
                               * (4); anything shorter is a spike, not an element */
#define ELEM_PCT     80.0     /* [itila2] an element's height: this percentile of its samples (HALF_EDGE_PCT) */
#define EM_ITERS     12       /* [guess] two-level fit iterations */
#define NOISE_PCT    20.0     /* [guess] the window's noise level is this percentile of its samples */
#define FIT_UP_PCT   25.0     /* [guess] two-level fit start: key-up level at this percentile of the stretch ... */
#define FIT_DN_PCT   90.0     /* [guess] ... key-down level at this one */
#define FIT_SD0      0.2      /* [guess] two-level fit start: sigma as a share of the level separation */
#define START_WPM    20.0     /* [guess] speed of the cold-start dit when no grid start scores (any score beats NEG, so it is the fallback) */
#define EXP_CLAMP    50.0     /* [derived] the fit's exp argument is held to +-this so exp stays finite */
/* Numeric guards (1e-9, 1e-6, 1e-30 in fit_levels and fit) only keep a divide or a compare off zero;
 * they are not tuned and stay literal. */

/* Gates */
#define SEP_MIN       2.3     /* [measured] key-down this many sigmas over key-up, or no CW: the two-level fit
                               * of noise alone gives 1.5 to 2.2, weak ARRL copy 3.3 and up (stage dumps of
                               * selftx2, qso1210, two SSN nets and the synthetic ARRL IQ files, 2026-12-10) */
#define GATE_LEN_MIN 0.1      /* [guess] seconds: shortest stretch length the rate is divided by */
#define GATE_RATE_MIN 300.0   /* [measured] nats per second a stretch must earn (gate_stretches): noise beside a
                               * strong signal earns 80 to 260, weak ARRL copy 480 and up (the same dumps);
                               * itila2's SEG_RATE_MIN is 300 too, on its own evidence scale, by coincidence */
#define ONE_CLASS_MARKS 20    /* [derived] a stretch of this many marks ... */
#define ONE_CLASS_FRAC  0.05  /* ... with under this share of dits, or of dahs, is not text: only E I S H 5 or
                               * T M O 0 would read so, and 20 marks of text are all dits 6 times in a million
                               * (0.55 to the 20th); key clicks beside a strong signal and pulse trains are */

/* Text */
#define BRANCH       3.0      /* [itila2] keep a class within this many nats of the best (GAP_BRANCH) */
#define TOKEN_PRIOR  2.0      /* [itila2] log bonus for a callsign-shaped token or a common word */
#define SYM_BAD      2.0      /* [itila2] log penalty for a symbol that is no character */
#define KNOWN_LEN    12       /* [itila2] longest known call kept */
#define KNOWN_MIN_LEN 4       /* [itila2] shortest token a known call can bonus */
#define CALL_MIN_LEN 3        /* [itila2] shortest and longest callsign-shaped token */
#define CALL_MAX_LEN 7
#define HEARD_MAX_LEN 16      /* [itila2] longest monitor word matched (w[] in heard_word holds it) */

/* Timing cost (itila_get_last_cost): COST_SCALE times the mean squared distance of marks and
 * element and letter gaps from the sender's centres, in COST_SD log units.  Clean keying is under 10,
 * noise over 30 (the Python gate's limit for itila2b); 999 when too little was timed (under
 * COST_MIN_N marks and gaps) or the marks are all dits or all dahs.  999 fails the gate at any
 * limit, and should: on the 40m CWT hour (2026-10-08, 9,321 windows) 391 windows read so, 382 of
 * them only E I S H 5 or only T M O 0, the other 9 one to three letters (A, N, ET, Q O), none a
 * call or an exchange.  The shortest words a spot needs (TU, a call) are timed and get a cost. */
#define COST_SCALE   10.0     /* [guess] puts clean keying under 10 */
#define COST_SD      0.22     /* [derived] the prior spread of a mark (SD0) */
#define COST_MIN_N   5        /* [guess] marks and gaps below this: too little timed to cost */
#define NO_COST      999.0

#define NEG          (-1e18)

typedef struct { double mu[N_CLS], sd[N_CLS]; } model_t;
typedef struct { int16_t a, b; int8_t cls, mdl; } seg_t;   /* [a, b) in window samples, class, model index */
typedef struct { int a, b; double level; } over_t;

typedef struct {
    double score;
    char   sym[MAX_SYM];
    char   txt[MAX_TEXT];
} beam_state_t;

#define MAX_OVERS 64

/* Memory, one rule.  The handle (itila_state_t) owns everything that outlives a call: the carry,
 * the sender models, the results.  The calling thread's scratch (scratch_t, scratch_get) owns
 * everything a call writes and then reads: it carries nothing from one call to the next, so one
 * set serves every handle the thread decodes; the library allocates it at the thread's first
 * decode and frees it when the thread exits. */
typedef struct {
    double raw[MAX_ENV], y[MAX_ENV], pw[MAX_ENV], llr[MAX_ENV], cs[MAX_ENV + 1], tmp[MAX_ENV];
    int    epos[MAX_ENV + 2];                    /* LLR zero crossings of the over in hand */
    int8_t esgn[MAX_ENV + 2];                    /* sign of the stretch after each crossing */
    double bm[MAX_ENV + 2], bs[MAX_ENV + 2];
    int    pm_i[MAX_ENV + 2], ps_i[MAX_ENV + 2];
    int8_t pm_c[MAX_ENV + 2], ps_c[MAX_ENV + 2];
    seg_t  seg_a[MAX_ENV + 2], seg_b[MAX_ENV + 2], seg_best[MAX_ENV + 2];
    seg_t  wsegs[MAX_ENV + 2], wtmp[MAX_ENV + 2]; /* the window's keying, all overs */
    int    n_wsegs;
    model_t models[MAX_OVERS];                   /* the model each over was read with */
    int8_t msrc[MAX_OVERS];                      /* the carried model each came from (its place), -1 a cold start */
    int    n_models;
    double lp[N_CLS][DTAB + 1];
    int    idle;                                 /* idle_len of the model lp was made for */
    int8_t marks[MAX_ENV];
    beam_state_t beam[MAX_BEAM], next[MAX_BEAM];
    char   text[MAX_TEXT];
} scratch_t;

typedef struct {
    int    sample_rate;
    double *carry_env;          /* CARRY_MAX: envelope after the last committed word */
    double *carry_pow;          /* CARRY_MAX, allocated by the first itila_feed_pow */
    int    carry_n;
    model_t bank[N_BANK];       /* sender models carried, one a sender, the last read last (carry_model) */
    int    n_bank;
    char   result_buf[RESULT_BUF];
    double last_wpm, last_cost, last_mark_pow;
    double word_pow[MAX_WORD_POW];
    int    n_word_pow;
    double stream_tail[STREAM_TAIL];    /* monitor: the end of the last step's window */
    int    stream_have, stream_fresh;   /* a tail is kept; samples since the models were last fitted */
    char  *words;               /* monitor: words heard in this QSO, "\nW1\nW2\n" */
    double words_bonus;
} itila_state_t;

/* ------------------------------------------------------------------ helpers */

/* Whether x is a number: by its bits, since -ffast-math drops x == x. */
static inline int is_num(double x) {
    uint64_t u;
    memcpy(&u, &x, sizeof u);
    return (u & 0x7ff0000000000000ULL) != 0x7ff0000000000000ULL;
}

static double select_kth(double *a, int n, int k) {
    int lo = 0, hi = n - 1;
    while (hi > lo) {
        int mid = lo + (hi - lo) / 2;
        if (a[mid] < a[lo]) { double t = a[mid]; a[mid] = a[lo]; a[lo] = t; }
        if (a[hi] < a[lo])  { double t = a[hi];  a[hi]  = a[lo]; a[lo] = t; }
        if (a[hi] < a[mid]) { double t = a[hi];  a[hi]  = a[mid]; a[mid] = t; }
        double piv = a[mid];
        int i = lo, j = hi;
        while (i <= j) {
            while (a[i] < piv) i++;
            while (a[j] > piv) j--;
            if (i <= j) { double t = a[i]; a[i] = a[j]; a[j] = t; i++; j--; }
        }
        if (k <= j) hi = j;
        else if (k >= i) lo = i;
        else break;
    }
    return a[k];
}

/* pct-th percentile (nearest rank) of arr[0, n); scratch holds n. */
static double percentile(const double *arr, int n, double pct, double *scratch) {
    if (n <= 0) return 0.0;
    memcpy(scratch, arr, (size_t)n * sizeof(double));
    int k = (int)(pct / 100.0 * (n - 1) + 0.5);
    return select_kth(scratch, n, k < 0 ? 0 : k >= n ? n - 1 : k);
}

typedef struct { const char *pat; char ch; } morse_entry_t;
static const morse_entry_t MORSE_TABLE[] = {
    {".-",   'A'}, {"-...", 'B'}, {"-.-.", 'C'}, {"-..",  'D'}, {".",    'E'},
    {"..-.", 'F'}, {"--.",  'G'}, {"....", 'H'}, {"..",   'I'}, {".---", 'J'},
    {"-.-",  'K'}, {".-..", 'L'}, {"--",   'M'}, {"-.",   'N'}, {"---",  'O'},
    {".--.", 'P'}, {"--.-", 'Q'}, {".-.",  'R'}, {"...",  'S'}, {"-",    'T'},
    {"..-",  'U'}, {"...-", 'V'}, {".--",  'W'}, {"-..-", 'X'}, {"-.--", 'Y'},
    {"--..", 'Z'},
    {"-----", '0'}, {".----", '1'}, {"..---", '2'}, {"...--", '3'}, {"....-", '4'},
    {".....", '5'}, {"-....", '6'}, {"--...", '7'}, {"---..", '8'}, {"----.", '9'},
    {"..--..", '?'}, {".-.-.-", '.'}, {"--..--", ','}, {"-..-.", '/'}, {"-....-", '-'},
    {"-...-", '='}, {".-.-.", '<'}, {"...-.-", '>'}, {".-...", '&'},   /* BT, AR, SK, AS */
    {NULL, 0}
};

static char morse_lookup(const char *sym) {
    for (int i = 0; MORSE_TABLE[i].pat; i++)
        if (strcmp(sym, MORSE_TABLE[i].pat) == 0) return MORSE_TABLE[i].ch;
    return 0;
}

/* Append sym's character to txt (length tl); prosigns AR, SK and AS print as letters, no character as ?. */
static int append_sym(char *txt, int tl, const char *sym) {
    char ch = morse_lookup(sym);
    const char *out = ch == '<' ? "AR" : ch == '>' ? "SK" : ch == '&' ? "AS" : NULL;
    if (!out) {
        if (tl < MAX_TEXT - 1) txt[tl++] = ch ? ch : '?';
    } else {
        for (; *out && tl < MAX_TEXT - 1; out++) txt[tl++] = *out;
    }
    txt[tl] = '\0';
    return tl;
}

static int is_callsign(const char *s) {
    int n = (int)strlen(s);
    if (n < CALL_MIN_LEN || n > CALL_MAX_LEN) return 0;
    for (int i = 0; i < n; i++)
        if (!((s[i] >= 'A' && s[i] <= 'Z') || (s[i] >= '0' && s[i] <= '9'))) return 0;
    for (int dig = 1; dig <= 2 && dig < n - 1; dig++)
        if (isdigit((unsigned char)s[dig])) return 1;
    return 0;
}

static const char *COMMON_WORDS[] = {
    "CQ", "DE", "TU", "5NN", "599", "RST", "UR", "BK", "TEST", "QRZ", "AGN", "ES",
    "GM", "GA", "GE", "OP", "NAME", "QTH", "HR", "FB", "73", "NR", "TNX", "PSE", "SKCC", NULL
};

/* Known calls (itila_set_known_calls), as itila2: a read-only hash set swapped whole; the set
 * before the last is freed, since a decode may still read the last. */
typedef struct { char (*slot)[KNOWN_LEN]; unsigned mask; double bonus; } known_set_t;
static known_set_t *volatile g_known;
static known_set_t *g_known_prev;

static unsigned known_hash(const char *c) {
    unsigned h = 2166136261u;
    for (; *c; c++) h = (h ^ (unsigned char)*c) * 16777619u;
    return h;
}

static int known_has(const known_set_t *k, const char *c) {
    if (!k || strlen(c) >= KNOWN_LEN) return 0;
    for (unsigned i = known_hash(c) & k->mask;; i = (i + 1) & k->mask) {
        if (!k->slot[i][0]) return 0;
        if (strcmp(k->slot[i], c) == 0) return 1;
    }
}

static void known_free(known_set_t *k) { if (k) { free(k->slot); free(k); } }

/* calls: newline-separated, upper case. bonus <= 0 or no calls clears the set.
 * Returns the calls taken, -1 on error. Not thread-safe against itself. */
int itila_set_known_calls(const char *calls, int len, double bonus) {
    known_set_t *k = NULL;
    int n = 0;
    if (calls && len > 0 && bonus > 0) {
        int lines = 1;
        for (int i = 0; i < len; i++) lines += calls[i] == '\n';
        unsigned size = 1024;
        while (size < (unsigned)lines * 2) size <<= 1;
        k = (known_set_t *)calloc(1, sizeof *k);
        if (!k || !(k->slot = calloc(size, KNOWN_LEN))) { free(k); return -1; }
        k->mask = size - 1;
        k->bonus = bonus;
        for (int i = 0; i < len;) {
            int j = i;
            while (j < len && calls[j] != '\n' && calls[j] != '\r') j++;
            int w = j - i;
            if (w > 0 && w < KNOWN_LEN) {
                char c[KNOWN_LEN];
                memcpy(c, calls + i, (size_t)w); c[w] = '\0';
                if (!known_has(k, c)) {
                    unsigned h = known_hash(c) & k->mask;
                    while (k->slot[h][0]) h = (h + 1) & k->mask;
                    memcpy(k->slot[h], c, (size_t)w + 1);
                    n++;
                }
            }
            i = j + 1;
        }
    }
    known_free(g_known_prev);
    g_known_prev = g_known;
    __atomic_store_n(&g_known, k, __ATOMIC_RELEASE);
    return n;
}

static int heard_word(const itila_state_t *st, const char *t) {
    size_t n = strlen(t);
    if (!st->words || n == 0 || n > HEARD_MAX_LEN) return 0;
    char w[20];
    w[0] = '\n'; memcpy(w + 1, t, n); w[n + 1] = '\n'; w[n + 2] = '\0';
    return strstr(st->words, w) != NULL;
}

/* Prior on the last token of txt (as itila2). */
static double token_prior(const itila_state_t *st, const char *txt) {
    const char *t = strrchr(txt, ' ');
    t = t ? t + 1 : txt;
    if (!*t || strchr(t, '?')) return 0.0;
    if (heard_word(st, t)) return TOKEN_PRIOR + st->words_bonus;
    if (is_callsign(t)) {
        const known_set_t *k = __atomic_load_n(&g_known, __ATOMIC_ACQUIRE);
        return k && strlen(t) >= KNOWN_MIN_LEN && known_has(k, t) ? TOKEN_PRIOR + k->bonus : TOKEN_PRIOR;
    }
    for (int i = 0; COMMON_WORDS[i]; i++)
        if (strcmp(t, COMMON_WORDS[i]) == 0) return TOKEN_PRIOR;
    return 0.0;
}

/* ------------------------------------------------------------------ scratch */

static double g_logd[DTAB + 1];                 /* log d, d = 1..DTAB: written once, then read only */
static _Thread_local scratch_t *tl_scratch;
static pthread_key_t scratch_key;
static pthread_once_t scratch_once = PTHREAD_ONCE_INIT;
static int scratch_key_ok;
static void scratch_init(void) {
    for (int d = 1; d <= DTAB; d++) g_logd[d] = log((double)d);
    scratch_key_ok = pthread_key_create(&scratch_key, free) == 0;
}

/* The calling thread's scratch, NULL when out of memory.  *owned: no thread-exit hook could be
 * made (no key left), so this one is the call's own and scratch_put frees it. */
static scratch_t *scratch_get(int *owned) {
    *owned = 0;
    if (tl_scratch) return tl_scratch;
    if (pthread_once(&scratch_once, scratch_init) != 0) return NULL;
    scratch_t *sc = (scratch_t *)malloc(sizeof *sc);
    if (!sc) return NULL;
    if (scratch_key_ok && pthread_setspecific(scratch_key, sc) == 0) tl_scratch = sc;
    else *owned = 1;
    return sc;
}

static void scratch_put(scratch_t *sc, int owned) { if (owned) free(sc); }

/* ------------------------------------------------------------------ sender model */

/* [guess] Prior spreads (log): dit, dah, element, letter, word gap; set for the step 1 prototype. */
static const double SD0[N_CLS] = { 0.22, 0.22, 0.30, 0.25, 0.35 };
/* [guess] Log class weights, round figures near English text in Morse (about 3 elements a character,
 * 5 characters a word): of marks 0.55 dits, 0.45 dahs; of gaps 0.60 element, 0.30 letter, 0.10 word. */
static const double LOG_W[N_CLS] = { -0.5978370008, -0.7985076962, -0.5108256238, -1.2039728043, -2.3025850930 };
/* Cold starts, in dits: [def] standard; [measured] wide, a light fist (K3ECT's straight key, qso1210:
 * element gaps 2 to 2.5 dits); [measured] tight, a heavy fist (WX7V's sideswiper, selftx2: 0.6 to 0.8). */
#define N_STARTS 3
static const double STARTS[N_STARTS][N_CLS] = {
    { 1.0, 3.0, 1.0, 3.0, 7.0 }, { 1.0, 3.3, 2.0, 5.0, 11.0 }, { 1.0, 3.0, 0.6, 2.5, 6.0 } };
#define N_GRID 9
static const double GRID_WPM[N_GRID] = { WPM_MIN, 10, 12, 14, 17, 20, 24, 28, 33 };   /* 33: its refit reaches WPM_MAX */

static void model_start(model_t *m, double dit, int start) {
    for (int c = 0; c < N_CLS; c++) { m->mu[c] = log(dit * STARTS[start][c]); m->sd[c] = SD0[c]; }
}

/* Samples beyond which a silence (or a key-down) is idle under m, not timed. */
static int idle_len(const model_t *m) {
    double d = WORD_IDLE_X * exp(m->mu[C_GL]);
    return d > DTAB ? DTAB : d < 2 * DMIN ? 2 * DMIN : (int)d;
}

/* Log duration density of every class up to idle_len, with its weight; a word gap is not charged
 * for being long. */
static void dur_table(scratch_t *sc, const model_t *m) {
    sc->idle = idle_len(m);
    for (int c = 0; c < N_CLS; c++) {
        double k = LOG_W[c] - log(m->sd[c]);
        for (int d = 1; d <= sc->idle; d++) {
            double z = (g_logd[d] - m->mu[c]) / m->sd[c];
            if (c == C_GW && z > 0.0) z = 0.0;
            sc->lp[c][d] = d < DMIN ? NEG : k - 0.5 * z * z - g_logd[d];
        }
        sc->lp[c][0] = NEG;
    }
}

/* Zero crossings of the window's LLR, an edge also at each over's start: epos[0..E] (samples),
 * esgn[k] the sign of [epos[k], epos[k+1]), e_at[o] the edge at over o's start (e_at[no] = E).
 * Returns E. */
static int find_edges(scratch_t *sc, const over_t *ov, int no, int n, int *e_at) {
    int E = 0, o = 1;
    sc->epos[0] = 0;
    sc->esgn[0] = sc->llr[0] > 0.0;
    e_at[0] = 0;
    for (int t = 1; t < n; t++) {
        int s = sc->llr[t] > 0.0, brk = o < no && t == ov[o].a;
        if (s != sc->esgn[E] || brk) {
            E++; sc->epos[E] = t; sc->esgn[E] = (int8_t)s;
            if (brk) e_at[o++] = E;
        }
    }
    sc->epos[++E] = n;
    while (o <= no) e_at[o++] = E;
    return E;
}

/* Best keying of edges [e0, e1] under m: marks and gaps alternate, each a run of whole stretches
 * that starts and ends on its own sign (a gap may also start or end the range on a mark's sign:
 * a carrier cut by the window); a gap longer than idle_len is idle; a gap at either end of the range
 * is cut short, so it costs nothing and takes the class of the nearest centre.  Fills out[], *n_out;
 * returns the score (LLR of the marks plus the log duration densities). */
static double viterbi(scratch_t *sc, int e0, int e1, const model_t *m, seg_t *out, int *n_out) {
    dur_table(sc, m);
    const int *P = sc->epos;
    const double *cs = sc->cs;
    double *bm = sc->bm, *bs = sc->bs;
    const int idle_d = sc->idle;
    const double lp_idle = sc->lp[C_GW][idle_d];
    bm[e0] = bs[e0] = 0.0;
    int idle_p = e0 - 1, idle_i = -1;          /* edges up to idle_p are over idle_d back; the best of them */
    double idle_v = NEG;
    for (int j = e0 + 1; j <= e1; j++) {
        int pj = P[j], last_sgn = sc->esgn[j - 1];
        double best = NEG; int bi = -1, bc = 0;
        if (last_sgn) {                                         /* a mark ends here */
            for (int i = j - 1; i >= e0 && pj - P[i] <= idle_d; i--) {
                int d = pj - P[i];
                if (!sc->esgn[i] || d < DMIN || bs[i] <= NEG) continue;
                double base = bs[i] + cs[pj] - cs[P[i]];
                double v0 = base + sc->lp[C_DIT][d], v1 = base + sc->lp[C_DAH][d];
                if (v0 > best) { best = v0; bi = i; bc = C_DIT; }
                if (v1 > best) { best = v1; bi = i; bc = C_DAH; }
            }
        }
        bm[j] = best; sc->pm_i[j] = bi; sc->pm_c[j] = (int8_t)bc;
        best = NEG; bi = -1; bc = C_GE;
        if (!last_sgn || j == e1) {                             /* a gap ends here */
            for (int i = j - 1; i >= e0 && pj - P[i] <= idle_d; i--) {
                int d = pj - P[i];
                if ((sc->esgn[i] && i != e0) || d < DMIN || bm[i] <= NEG) continue;
                double base = bm[i];
                if (i == e0 || j == e1) {                       /* cut by the range: its length is not known */
                    double x = g_logd[d];
                    int c = x >= m->mu[C_GW] || x - m->mu[C_GL] > m->mu[C_GW] - x ? C_GW
                          : x - m->mu[C_GE] > m->mu[C_GL] - x ? C_GL : C_GE;
                    if (base > best) { best = base; bi = i; bc = c; }
                    continue;
                }
                for (int c = C_GE; c <= C_GW; c++) {
                    double v = base + sc->lp[c][d];
                    if (v > best) { best = v; bi = i; bc = c; }
                }
            }
            while (idle_p + 1 < j && pj - P[idle_p + 1] > idle_d) {
                idle_p++;
                if ((!sc->esgn[idle_p] || idle_p == e0) && bm[idle_p] > idle_v) { idle_v = bm[idle_p]; idle_i = idle_p; }
            }
            if (idle_i >= 0 && idle_v + lp_idle > best) { best = idle_v + lp_idle; bi = idle_i; bc = C_GW; }
        }
        bs[j] = best; sc->ps_i[j] = bi; sc->ps_c[j] = (int8_t)bc;
    }
    int n = 0, j = e1, mark = bm[e1] > bs[e1];
    double score = mark ? bm[e1] : bs[e1];
    if (score <= NEG) { *n_out = 0; return NEG; }
    while (j > e0) {
        int i = mark ? sc->pm_i[j] : sc->ps_i[j];
        if (i < 0) break;
        out[n].cls = mark ? sc->pm_c[j] : sc->ps_c[j];
        out[n].a = P[i]; out[n].b = P[j]; out[n].mdl = 0;
        n++;
        j = i; mark = !mark;
    }
    for (int k = 0; k < n / 2; k++) { seg_t t = out[k]; out[k] = out[n - 1 - k]; out[n - 1 - k] = t; }
    *n_out = n;
    return score;
}

/* The model refitted from a keying: each class's centre and spread from its own durations, held
 * by PRIOR_N to m0's centre (the model that read the keying) and to SD0's spread.  The first and
 * last segment are cut by the window and not counted. */
static void refit(const seg_t *segs, int n, const model_t *m0, model_t *m) {
    *m = *m0;
    for (int c = 0; c < N_CLS; c++) {
        double sum = 0.0, sq = 0.0; int k = 0;
        double idle = m0->mu[C_GL] + log(WORD_IDLE_X);
        int idle_d = idle_len(m0);
        for (int i = 1; i < n - 1; i++) {
            int d = segs[i].b - segs[i].a;
            if (segs[i].cls != c || d >= idle_d) continue;
            double x = log((double)d);
            if (c == C_GW && x >= idle) continue;
            sum += x; sq += x * x; k++;
        }
        if (!k) continue;
        double mu = (sum + PRIOR_N * m0->mu[c]) / (k + PRIOR_N);
        if (c == C_DIT) {
            double lo = log(1.2 * BAYES_RATE / WPM_MAX), hi = log(1.2 * BAYES_RATE / WPM_MIN);
            mu = mu < lo ? lo : mu > hi ? hi : mu;
        }
        double var = (sq - 2.0 * mu * sum + k * mu * mu + PRIOR_N * SD0[c] * SD0[c]) / (k + PRIOR_N);
        double sd = sqrt(var > 0.0 ? var : 0.0);
        m->mu[c] = mu;
        m->sd[c] = c == C_GW ? SD0[c] : sd < SD_LO ? SD_LO : sd > SD_HI ? SD_HI : sd;   /* one-sided: no spread to learn */
    }
    if (m->mu[C_GE] < m->mu[C_DIT] + GE_MIN) m->mu[C_GE] = m->mu[C_DIT] + GE_MIN;
    if (m->mu[C_DAH] < m->mu[C_DIT] + CLS_STEP) m->mu[C_DAH] = m->mu[C_DIT] + CLS_STEP;
    if (m->mu[C_GL] < m->mu[C_GE] + CLS_STEP) m->mu[C_GL] = m->mu[C_GE] + CLS_STEP;
    if (m->mu[C_GW] < m->mu[C_GL] + CLS_STEP) m->mu[C_GW] = m->mu[C_GL] + CLS_STEP;
}

/* Fit edges [e0, e1].  With learn (always when nothing is carried): the carried models and the three
 * starts at the dit whose standard model scores best, each refitted while its score rises.
 * Without: the carried models as they are.  Leaves the winner in *best, its keying in
 * sc->seg_best and in *src the place in bank of the model it came from (-1 a cold start); returns
 * its score. */
static double fit(scratch_t *sc, int e0, int e1, const model_t *bank, int n_bank, int learn,
                  model_t *best, int *n_best, int *src) {
    model_t cand[N_STARTS + N_BANK + 1];
    int nc = 0, n_cold;
    if (n_bank == 0) learn = 1;
    if (learn) {
        double dit = 1.2 * BAYES_RATE / START_WPM, top = NEG;
        int n;
        for (int g = 0; g < N_GRID; g++) {
            model_t m;
            model_start(&m, 1.2 * BAYES_RATE / GRID_WPM[g], 0);
            double s = viterbi(sc, e0, e1, &m, sc->seg_a, &n);
            if (s > top) { top = s; dit = 1.2 * BAYES_RATE / GRID_WPM[g]; }
        }
        for (int s = 0; s < N_STARTS; s++) model_start(&cand[nc++], dit, s);
    }
    n_cold = nc;
    for (int b = 0; b < n_bank && nc < N_STARTS + N_BANK + 1; b++) cand[nc++] = bank[b];
    double top = NEG;
    *n_best = 0;
    *src = -1;
    for (int c = 0; c < nc; c++) {
        model_t m = cand[c];
        int n, n2;
        double s = viterbi(sc, e0, e1, &m, sc->seg_a, &n);
        for (int it = 0; learn && it < FIT_ITERS && s > NEG; it++) {
            model_t m2;
            refit(sc->seg_a, n, &m, &m2);
            double s2 = viterbi(sc, e0, e1, &m2, sc->seg_b, &n2);
            if (s2 <= s + 1e-6) break;
            m = m2; s = s2; n = n2;
            memcpy(sc->seg_a, sc->seg_b, (size_t)n * sizeof(seg_t));
        }
        if (s > top) {
            top = s; *best = m; *n_best = n;
            *src = c < n_cold ? -1 : c - n_cold;
            memcpy(sc->seg_best, sc->seg_a, (size_t)n * sizeof(seg_t));
        }
    }
    return top;
}

/* ------------------------------------------------------------------ overs and evidence */

/* Cut raw[0, n) into overs: runs of signal blocks at one level (LEVEL_JUMP apart is another
 * sender) with SIG_MIN_BLK of them or more, ended by OVER_GAP_BLK quiet blocks; the stretches
 * between, of REST_MIN_BLK or more, are overs of their own, so a weak sender between strong ones
 * is fitted at its own level.  A window with no signal over is one over.  Returns the count; *noise the window's noise level. */
static int find_overs(scratch_t *sc, int n, over_t *ov, double *noise) {
    double nz = percentile(sc->raw, n, NOISE_PCT, sc->tmp);
    *noise = nz;
    int nb = (n + BLK - 1) / BLK;
    if (nb > MAX_ENV / BLK) nb = MAX_ENV / BLK;
    double lev[MAX_ENV / BLK + 1];
    for (int k = 0; k < nb; k++) {
        int a = k * BLK, b = a + BLK > n ? n : a + BLK;
        lev[k] = percentile(sc->raw + a, b - a, BLK_PCT, sc->tmp);
    }
    int no = 0, k = 0;
    while (k < nb) {
        if (!(lev[k] > ACT_X * nz) || no >= MAX_OVERS / 2 - 1) { k++; continue; }
        double sum = log(lev[k]); int cnt = 1, quiet = 0, last = k, j = k + 1;
        for (; j < nb; j++) {
            if (!(lev[j] > ACT_X * nz)) {
                if (++quiet >= OVER_GAP_BLK) break;
                continue;
            }
            double L = exp(sum / cnt), r = lev[j] / L;
            if (r > LEVEL_JUMP || r < 1.0 / LEVEL_JUMP) {
                int j2 = j + 1;                 /* the next signal block agrees: another sender from j */
                while (j2 < nb && !(lev[j2] > ACT_X * nz) && j2 - j < OVER_GAP_BLK) j2++;
                double r2 = j2 < nb && lev[j2] > ACT_X * nz ? lev[j2] / L : r;
                if ((r > LEVEL_JUMP && r2 > LEVEL_JUMP) || (r < 1.0 / LEVEL_JUMP && r2 < 1.0 / LEVEL_JUMP)) break;
                quiet = 0; last = j;                    /* one block out of line: a fade or a click */
                continue;
            }
            sum += log(lev[j]); cnt++; quiet = 0; last = j;
        }
        if (cnt >= SIG_MIN_BLK) {
            ov[no].a = k * BLK; ov[no].b = (last + 1) * BLK > n ? n : (last + 1) * BLK;
            ov[no].level = exp(sum / cnt);
            no++;
        }
        k = last + 1;
    }
    if (no == 0) { ov[0].a = 0; ov[0].b = n; ov[0].level = 0.0; return 1; }
    /* The quiet between signal overs: a long stretch is an over of its own (less half a block
     * left to each neighbour for its last element), a short one is split between them. */
    over_t all[MAX_OVERS];
    int na = 0, prev_end = 0;
    for (int i = 0; i <= no; i++) {
        int a = i < no ? ov[i].a : n, has_prev = i > 0, has_next = i < no;
        if (a - prev_end >= REST_MIN_BLK * BLK && na < MAX_OVERS - 2) {
            int ra = prev_end + (has_prev ? BLK / 2 : 0), rb = a - (has_next ? BLK / 2 : 0);
            if (has_prev) all[na - 1].b = ra;
            all[na].a = ra; all[na].b = rb; all[na].level = 0.0; na++;
            if (has_next) { all[na] = ov[i]; all[na].a = rb; na++; }
        } else if (has_next) {
            int mid = has_prev ? (prev_end + a) / 2 : 0;
            if (has_prev) all[na - 1].b = mid;
            all[na] = ov[i]; all[na].a = mid; na++;
        } else {
            all[na - 1].b = n;
        }
        if (has_next) prev_end = ov[i].b;
    }
    memcpy(ov, all, (size_t)na * sizeof(over_t));
    return na;
}

/* y[a, b): the over's envelope with its fades taken out.  Each block's key-down level (BLK_PCT),
 * quiet blocks taking their neighbours', is joined block centre to block centre and sets the
 * element floor (ELEM_FLOOR); every element over that floor and clear of the noise (ACT_X) is then
 * scaled by its own height, the gaps between by their neighbours' (W1AW's elements fade 3 to 4
 * times within a character).  Only an over with no such element keeps the block-following scaling.
 * A quiet over (level 0) is left as received. */
static void level_flat(scratch_t *sc, int a, int b, double level, double noise) {
    memcpy(sc->y + a, sc->raw + a, (size_t)(b - a) * sizeof(double));
    if (!(level > 0.0) || b - a < 2 * BLK) return;
    int nb = (b - a + BLK - 1) / BLK;
    double lev[MAX_ENV / BLK + 2];
    for (int k = 0; k < nb; k++) {
        int p = a + k * BLK, q = p + BLK > b ? b : p + BLK;
        double l = percentile(sc->raw + p, q - p, BLK_PCT, sc->tmp);
        lev[k] = l > ACT_X * noise ? l : 0.0;
    }
    int prev = -1;
    for (int k = 0; k < nb; k++) {              /* quiet blocks: between the signal blocks around them */
        if (lev[k] > 0.0) { prev = k; continue; }
        int nxt = k + 1;
        while (nxt < nb && !(lev[nxt] > 0.0)) nxt++;
        double l = prev >= 0 && nxt < nb ? lev[prev] + (lev[nxt] - lev[prev]) * (k - prev) / (nxt - prev)
                 : prev >= 0 ? lev[prev] : nxt < nb ? lev[nxt] : level;
        for (int q = k; q < nxt && q < nb; q++) {
            lev[q] = -(prev >= 0 && nxt < nb ? lev[prev] + (lev[nxt] - lev[prev]) * (q - prev) / (nxt - prev) : l);
        }
        k = nxt - 1;
    }
    for (int k = 0; k < nb; k++) if (lev[k] < 0.0) lev[k] = -lev[k];
    /* Aliased scratch (the keying search's arrays, written only after level_flat returns): bs holds
     * each sample's block level; bm the elements' heights, pm_i their starts, ps_i their ends. */
    double *blk_lev = sc->bs, *elem_h = sc->bm;
    int *elem_a = sc->pm_i, *elem_b = sc->ps_i;
    for (int t = a; t < b; t++) {
        double x = (t - a - BLK / 2) / (double)BLK;      /* block centres */
        int k = x < 0.0 ? 0 : (int)x;
        if (k > nb - 2) k = nb - 2 < 0 ? 0 : nb - 2;
        double f = x - k;
        f = f < 0.0 ? 0.0 : f > 1.0 ? 1.0 : f;
        double l = nb > 1 ? lev[k] + (lev[k + 1] - lev[k]) * f : lev[0];
        sc->y[t] = sc->raw[t] * level / l;
        blk_lev[t] = l;
    }
    int nr = 0, run = -1;                       /* elements: runs over the floor */
    for (int t = a; t <= b; t++) {
        double thr = t < b ? fmax(ELEM_FLOOR * blk_lev[t], ACT_X * noise) : 0.0;
        if (t < b && sc->raw[t] > thr) { if (run < 0) run = t; continue; }
        if (run >= 0 && t - run >= ELEM_MIN) {
            elem_a[nr] = run; elem_b[nr] = t;
            elem_h[nr] = percentile(sc->raw + run, t - run, ELEM_PCT, sc->tmp);
            nr++;
        }
        run = -1;
    }
    if (nr == 0) return;
    for (int r = 0; r <= nr; r++) {
        int g0 = r > 0 ? elem_b[r - 1] : a, g1 = r < nr ? elem_a[r] : b;       /* the gap before element r */
        double h0 = r > 0 ? elem_h[r - 1] : elem_h[0], h1 = r < nr ? elem_h[r] : elem_h[nr - 1];
        for (int t = g0; t < g1; t++)
            sc->y[t] = sc->raw[t] * level / (h0 + (h1 - h0) * (t - g0 + 1) / (double)(g1 - g0 + 1));
        if (r < nr)
            for (int t = elem_a[r]; t < elem_b[r]; t++) sc->y[t] = sc->raw[t] * level / elem_h[r];
    }
}

/* Two-level fit of y[a, b) (key down A, key up nm, one sigma) by EM on the samples, and the
 * LLR it gives each sample.  Returns the separation (A - nm) / sigma. */
static double fit_levels(scratch_t *sc, int a, int b) {
    const double *y = sc->y;
    int n = b - a;
    double nm = percentile(y + a, n, FIT_UP_PCT, sc->tmp), A = percentile(y + a, n, FIT_DN_PCT, sc->tmp);
    if (!(A > nm)) { for (int t = a; t < b; t++) sc->llr[t] = -1.0; return 0.0; }
    double s = FIT_SD0 * (A - nm);
    for (int it = 0; it < EM_ITERS; it++) {
        double g1 = 1e-9, g0 = 1e-9, s1 = 0.0, s0 = 0.0, v = 0.0, k = 0.5 / (s * s);
        for (int t = a; t < b; t++) {
            double d1 = y[t] - A, d0 = y[t] - nm, x = (d1 * d1 - d0 * d0) * k;
            double g = 1.0 / (1.0 + exp(x > EXP_CLAMP ? EXP_CLAMP : x < -EXP_CLAMP ? -EXP_CLAMP : x));
            g1 += g; g0 += 1.0 - g; s1 += g * y[t]; s0 += (1.0 - g) * y[t];
            v += g * d1 * d1 + (1.0 - g) * d0 * d0;
        }
        A = s1 / g1; nm = s0 / g0;
        s = sqrt(v / n);
        if (!(s > 1e-9 * (A - nm))) s = 1e-9 * (A - nm) + 1e-30;
        if (!(A > nm)) break;
    }
    double k = 0.5 / (s * s);
    for (int t = a; t < b; t++) {
        double d1 = y[t] - A, d0 = y[t] - nm;
        sc->llr[t] = (d0 * d0 - d1 * d1) * k;
    }
    return (A - nm) / s;
}

/* Log duration density of one segment under m (dur_table's value). */
static double seg_lp(const model_t *m, int c, int d) {
    int idle_d = idle_len(m);
    if (d > idle_d) d = idle_d;
    if (d < 1) d = 1;
    double z = (g_logd[d] - m->mu[c]) / m->sd[c];
    if (c == C_GW && z > 0.0) z = 0.0;
    return LOG_W[c] - log(m->sd[c]) - 0.5 * z * z - g_logd[d];
}

/* The likelier class of a mark or a gap of d samples under m. */
static int best_class(const model_t *m, int mark, int d) {
    int c0 = mark ? C_DIT : C_GE, c1 = mark ? C_DAH : C_GW, best = c0;
    if (!mark && d > idle_len(m)) return C_GW;
    for (int c = c0 + 1; c <= c1; c++)
        if (seg_lp(m, c, d) > seg_lp(m, best, d)) best = c;
    return best;
}

/* Append g to dst[0, *n); a mark after a mark or a gap after a gap (an over's edge, a gated stretch)
 * is joined to it and classed again by its whole length. */
static void append_seg(const scratch_t *sc, seg_t *dst, int *n, seg_t g) {
    if (g.b <= g.a) return;
    if (*n > 0 && (dst[*n - 1].cls < C_GE) == (g.cls < C_GE)) {
        seg_t *p = &dst[*n - 1];
        p->b = g.b;
        p->mdl = g.mdl;
        p->cls = best_class(&sc->models[p->mdl], p->cls < C_GE, p->b - p->a);
        return;
    }
    dst[(*n)++] = g;
}

/* Keying between idle silences (idle_len) must earn GATE_RATE_MIN nats per second of its length from
 * the model that read it (mark LLR plus duration densities): real copy earns hundreds, noise
 * keyed by chance little or less than nothing; and it must hold dits and dahs both
 * (ONE_CLASS_MARKS).  Failing stretches become silence. */
static void gate_stretches(scratch_t *sc, seg_t *segs, int n) {
    int i = 0;
    while (i < n) {
        while (i < n && segs[i].cls >= C_GE) i++;
        if (i >= n) break;
        int j = i, last = i;
        double score = 0.0;
        int n_dit = 0, n_dah = 0;
        for (; j < n; j++) {
            int d = segs[j].b - segs[j].a;
            if (segs[j].cls >= C_GE && d > idle_len(&sc->models[segs[j].mdl])) break;
            if (segs[j].cls < C_GE) {
                score += sc->cs[segs[j].b] - sc->cs[segs[j].a];
                last = j;
                if (segs[j].cls == C_DIT) n_dit++; else n_dah++;
            }
            score += seg_lp(&sc->models[segs[j].mdl], segs[j].cls, d);
        }
        double len = (segs[last].b - segs[i].a) / (double)BAYES_RATE;
        double rate = score / (len > GATE_LEN_MIN ? len : GATE_LEN_MIN);
        int n_mark = n_dit + n_dah, few = n_dit < n_dah ? n_dit : n_dah;
        if (rate < GATE_RATE_MIN || (n_mark >= ONE_CLASS_MARKS && few < ONE_CLASS_FRAC * n_mark))
            for (int q = i; q <= last; q++) segs[q].cls = C_GW;
        i = j;
    }
}

/* Whether two models are one sender: every centre within a prior spread of the other's. */
static int same_sender(const model_t *a, const model_t *b) {
    for (int c = 0; c < N_CLS; c++)
        if (fabs(a->mu[c] - b->mu[c]) > SD0[c]) return 0;
    return 1;
}

/* Carry m, read last.  It takes the place of the carried model it came from (src, a place at the
 * window's start; at[] maps those to now) or, failing that, of one that is the same sender;
 * otherwise it is a new sender, and with N_BANK carried the one read longest ago goes.  A second
 * model from one source in a window (updated[]) replaces the first only when the same sender. */
static void carry_model(itila_state_t *st, const model_t *m, int src, int *at, int *updated) {
    int t = -1;
    if (src >= 0 && src < N_BANK && at[src] >= 0 && (!updated[src] || same_sender(m, &st->bank[at[src]]))) {
        t = at[src];
        updated[src] = 1;
    }
    for (int i = 0; t < 0 && i < st->n_bank; i++)
        if (same_sender(m, &st->bank[i])) t = i;
    if (t < 0 && st->n_bank < N_BANK) { st->bank[st->n_bank++] = *m; return; }
    const int gone = t < 0;                     /* full: the one read longest ago goes */
    if (gone) t = 0;
    memmove(st->bank + t, st->bank + t + 1, (size_t)(st->n_bank - 1 - t) * sizeof(model_t));
    st->bank[st->n_bank - 1] = *m;
    for (int i = 0; i < N_BANK; i++) {          /* the places after t moved down one; t's is the last */
        if (at[i] == t) at[i] = gone ? -1 : st->n_bank - 1;
        else if (at[i] > t) at[i]--;
    }
}

/* Evidence, over by over: sc->llr[0, n) and its running sum sc->cs.  Returns the overs with CW;
 * an over without is marked level -1. */
static int over_evidence(scratch_t *sc, int n, over_t *ov, int *no) {
    double noise;
    *no = find_overs(sc, n, ov, &noise);
    int n_live = 0;
    for (int o = 0; o < *no; o++) {
        int a = ov[o].a, b = ov[o].b;
        double sep = 0.0;
        if (b - a >= 2 * DMIN) {
            level_flat(sc, a, b, ov[o].level, noise);
            sep = fit_levels(sc, a, b);
        }
        if (sep < SEP_MIN) {
            for (int t = a; t < b; t++) sc->llr[t] = -1.0;      /* no CW here: silence */
            ov[o].level = -1.0;
        } else n_live++;
    }
    if (!n_live) return 0;
    sc->cs[0] = 0.0;
    for (int t = 0; t < n; t++) sc->cs[t + 1] = sc->cs[t] + sc->llr[t];
    return n_live;
}

/* One sender model for the whole window: its keying into sc->wsegs, the model into sc->models[0].
 * Returns 0 when it reads nothing. */
static int window_fit(const itila_state_t *st, scratch_t *sc, const over_t *ov, int no, int n, int *e_at,
                      double ev_thresh, int learn) {
    int E = find_edges(sc, ov, no, n, e_at), ns;
    model_t mw;
    int src_w;
    double score = fit(sc, 0, E, st->bank, st->n_bank, learn, &mw, &ns, &src_w);
    if (score < ev_thresh || ns == 0) return 0;
    memcpy(sc->wsegs, sc->seg_best, (size_t)ns * sizeof(seg_t));
    sc->n_wsegs = ns;
    sc->models[0] = mw;
    sc->msrc[0] = (int8_t)src_w;
    sc->n_models = 1;
    return 1;
}

/* Each over with OVER_MARKS marks read again with a model of its own; the rest keep the window's keying. */
static void over_refit(const itila_state_t *st, scratch_t *sc, const over_t *ov, int no, const int *e_at, int learn) {
    const model_t mw = sc->models[0];
    const int src_w = sc->msrc[0];
    model_t cand[N_BANK + 1];
    int nc = 0, nw = 0, w = 0;
    for (int i = 0; i < st->n_bank; i++) cand[nc++] = st->bank[i];
    cand[nc++] = mw;
    for (int o = 0; o < no; o++) {
        int a = ov[o].a, b = ov[o].b, marks = 0;
        while (w < sc->n_wsegs && sc->wsegs[w].b <= a) w++;
        for (int i = w; i < sc->n_wsegs && sc->wsegs[i].a < b; i++)
            marks += sc->wsegs[i].cls < C_GE && (sc->wsegs[i].a + sc->wsegs[i].b) / 2 >= a
                     && (sc->wsegs[i].a + sc->wsegs[i].b) / 2 < b;
        if (ov[o].level >= 0.0 && marks >= OVER_MARKS && sc->n_models < MAX_OVERS) {
            model_t mo;
            int nso, src_o;
            double so = fit(sc, e_at[o], e_at[o + 1], cand, nc, learn, &mo, &nso, &src_o);
            if (so > NEG && nso > 0) {
                sc->models[sc->n_models] = mo;
                sc->msrc[sc->n_models] = (int8_t)(src_o == nc - 1 ? src_w : src_o);   /* the last is mw */
                for (int i = 0; i < nso; i++) {
                    seg_t g = sc->seg_best[i];
                    g.mdl = sc->n_models;
                    append_seg(sc, sc->wtmp, &nw, g);
                }
                sc->n_models++;
                continue;
            }
        }
        for (int i = w; i < sc->n_wsegs && sc->wsegs[i].a < b; i++) {   /* the window's keying, cut to the over */
            seg_t g = sc->wsegs[i];
            if (g.a < a) g.a = a;
            if (g.b > b) g.b = b;
            append_seg(sc, sc->wtmp, &nw, g);
        }
    }
    memcpy(sc->wsegs, sc->wtmp, (size_t)nw * sizeof(seg_t));
    sc->n_wsegs = nw;
}

/* The gate, then the models carried.  Returns 0 when no mark survives the gate. */
static int gate_and_carry(itila_state_t *st, scratch_t *sc, int learn) {
    gate_stretches(sc, sc->wsegs, sc->n_wsegs);
    int nw = 0, marks_of[MAX_OVERS] = { 0 }, total = 0;
    for (int i = 0; i < sc->n_wsegs; i++) {     /* gated stretches join the silence around them */
        seg_t g = sc->wsegs[i];
        if (g.cls < C_GE) { marks_of[g.mdl]++; total++; }
        append_seg(sc, sc->wtmp, &nw, g);
    }
    memcpy(sc->wsegs, sc->wtmp, (size_t)nw * sizeof(seg_t));
    sc->n_wsegs = nw;
    if (!total) return 0;
    if (!learn) return 1;                       /* read with the models carried: nothing new to carry */
    /* A lone model with an empty bank is carried whatever its marks; otherwise a model is carried
     * only when its sender was read OVER_MARKS times. */
    const int lone_first = sc->n_models == 1 && st->n_bank == 0;
    int at[N_BANK], updated[N_BANK] = { 0 };    /* where each model carried at entry is now; updated this window */
    for (int i = 0; i < N_BANK; i++) at[i] = i < st->n_bank ? i : -1;
    for (int k = sc->n_models > 1 ? 1 : 0; k < sc->n_models; k++) {
        const int read_enough = marks_of[k] >= OVER_MARKS;
        if (!read_enough && !lone_first) continue;
        carry_model(st, &sc->models[k], sc->msrc[k], at, updated);
    }
    return 1;
}

/* Decode sc->raw[0, n).  Evidence over by over; one sender model for the window (the carried
 * models raced against cold starts); an over with OVER_MARKS marks, where the window holds more
 * than one over, is read again with a model of its own; then the gate.  The window's keying is
 * left in sc->wsegs and the models in sc->models.  Without learn (the Live Monitor, between fits)
 * the models carried read the window as they are and none is carried from it.  Returns 1, 0 when
 * the window shows no CW. */
static int decode_window(itila_state_t *st, scratch_t *sc, int n, double ev_thresh, int learn) {
    over_t ov[MAX_OVERS];
    int e_at[MAX_OVERS + 1], no;
    sc->n_wsegs = 0; sc->n_models = 0;
    int n_live = over_evidence(sc, n, ov, &no);
    if (!n_live) return 0;
    if (!window_fit(st, sc, ov, no, n, e_at, ev_thresh, learn)) return 0;
    if (n_live > 1) over_refit(st, sc, ov, no, e_at, learn);
    return gate_and_carry(st, sc, learn);
}

/* ------------------------------------------------------------------ text */

static void close_sym(beam_state_t *s) {
    if (!s->sym[0]) return;
    if (!morse_lookup(s->sym)) s->score -= SYM_BAD;
    append_sym(s->txt, (int)strlen(s->txt), s->sym);
    s->sym[0] = '\0';
}

static void close_word(const itila_state_t *st, beam_state_t *s) {
    close_sym(s);
    int tl = (int)strlen(s->txt);
    if (tl == 0 || s->txt[tl - 1] == ' ') return;
    s->score += token_prior(st, s->txt);
    if (tl < MAX_TEXT - 1) { s->txt[tl] = ' '; s->txt[tl + 1] = '\0'; }
}

static int beam_cmp(const void *a, const void *b) {
    double sa = ((const beam_state_t *)a)->score, sb = ((const beam_state_t *)b)->score;
    return (sa < sb) - (sa > sb);
}

static void apply(const itila_state_t *st, beam_state_t *s, int cls) {
    if (cls == C_DIT || cls == C_DAH) {
        int sl = (int)strlen(s->sym);
        if (sl < MAX_SYM - 1) { s->sym[sl] = cls == C_DIT ? '.' : '-'; s->sym[sl + 1] = '\0'; }
    } else if (cls == C_GL) close_sym(s);
    else if (cls == C_GW) close_word(st, s);
}

/* Text of wsegs[i0, i1): each segment's class by its duration under its over's model, classes
 * within BRANCH of the best kept open for the Morse table and the token prior.  Into sc->text. */
static void beam_text(const itila_state_t *st, scratch_t *sc, int i0, int i1) {
    beam_state_t *beam = sc->beam, *next = sc->next;
    int nb = 1, mdl = -1;
    beam[0].score = 0.0; beam[0].sym[0] = '\0'; beam[0].txt[0] = '\0';
    for (int i = i0; i < i1; i++) {
        const seg_t *g = &sc->wsegs[i];
        int d = g->b - g->a, mark = g->cls < C_GE;
        if (g->mdl != mdl && g->mdl < sc->n_models) { mdl = g->mdl; dur_table(sc, &sc->models[mdl]); }
        if (mdl < 0) continue;
        int c0 = mark ? C_DIT : C_GE, c1 = mark ? C_DAH : C_GW;
        double ll[N_CLS], top = NEG;
        for (int c = c0; c <= c1; c++) {
            ll[c] = d > sc->idle ? (c == C_GW ? 0.0 : NEG) : sc->lp[c][d < 1 ? 1 : d];
            if (ll[c] > top) top = ll[c];
        }
        int keep = 0, only = c0;
        for (int c = c0; c <= c1; c++) if (ll[c] >= top - BRANCH) { keep++; only = c; }
        if (keep == 1) {
            for (int k = 0; k < nb; k++) apply(st, &beam[k], only);
            continue;
        }
        int nn = 0;
        for (int k = 0; k < nb; k++)
            for (int c = c0; c <= c1 && nn < MAX_BEAM; c++) {
                if (ll[c] < top - BRANCH) continue;
                next[nn] = beam[k];
                next[nn].score += ll[c] - top;
                apply(st, &next[nn], c);
                nn++;
            }
        qsort(next, (size_t)nn, sizeof(beam_state_t), beam_cmp);
        nb = 0;
        for (int k = 0; k < nn && nb < MAX_TEXTS; k++) {        /* the best of each (symbol, text) */
            int dup = 0;
            for (int q = 0; q < nb; q++)
                if (strcmp(next[k].sym, beam[q].sym) == 0 && strcmp(next[k].txt, beam[q].txt) == 0) { dup = 1; break; }
            if (!dup) beam[nb++] = next[k];
        }
    }
    int best = 0;
    for (int k = 0; k < nb; k++) {
        close_sym(&beam[k]);
        beam[k].score += token_prior(st, beam[k].txt);
        if (beam[k].score > beam[best].score) best = k;
    }
    int tl = (int)strlen(beam[best].txt);
    while (tl > 0 && beam[best].txt[tl - 1] == ' ') tl--;
    memcpy(sc->text, beam[best].txt, (size_t)tl);
    sc->text[tl] = '\0';
}

/* Index of the first segment starting at or after sample t. */
static int seg_from(const scratch_t *sc, int t) {
    int i = 0;
    while (i < sc->n_wsegs && sc->wsegs[i].a < t) i++;
    return i;
}

/* Where the window's text ends: the window's end when it ends in a word gap, else mid-way
 * through its last word gap, else its last letter gap, within CARRY_MAX of the end. */
static int commit_cut(const scratch_t *sc, int n) {
    int ns = sc->n_wsegs;
    if (ns == 0 || sc->wsegs[ns - 1].cls == C_GW) return n;
    int letter = -1;
    for (int i = ns - 1; i >= 0; i--) {
        const seg_t *g = &sc->wsegs[i];
        int cut = (g->a + g->b) / 2;
        if (n - cut > CARRY_MAX) break;
        if (g->cls == C_GW) return cut;
        if (g->cls == C_GL && letter < 0) letter = cut;
    }
    return letter >= 0 ? letter : n;
}

/* WPM of the segments' sender: a dit plus an element gap is two units. */
static double model_wpm(const model_t *m) {
    return 2.4 * BAYES_RATE / (exp(m->mu[C_DIT]) + exp(m->mu[C_GE]));
}

/* Timing cost of wsegs[i0, i1) (see COST_SCALE). */
static double timing_cost(const scratch_t *sc, int i0, int i1) {
    double sum = 0.0; int k = 0, n_cls[N_CLS] = { 0 };
    for (int i = i0; i < i1; i++) {
        const seg_t *g = &sc->wsegs[i];
        n_cls[g->cls]++;
        if (g->cls > C_GL || g->mdl >= sc->n_models || (g->cls == C_GL && (i == i0 || i == i1 - 1))) continue;
        double z = (log((double)(g->b - g->a)) - sc->models[g->mdl].mu[g->cls]) / COST_SD;
        sum += z * z; k++;
    }
    return k >= COST_MIN_N && n_cls[C_DIT] && n_cls[C_DAH] ? COST_SCALE * sum / k : NO_COST;
}

/* Mean linear power over key-down samples, SNR_EDGE in from each edge (as itila2). */
#define SNR_EDGE      2       /* [itila2] samples left out at each mark edge */
#define SNR_MARK_MIN 20       /* [itila2] key-down samples a power reading needs */
static double mark_power(const double *pow, const int8_t *marks, int n) {
    double sum = 0.0; int m = 0, run = 0;
    for (int i = 0; i < n; i++) {
        run = marks[i] ? run + 1 : 0;
        int c = i - SNR_EDGE;
        if (run >= 2 * SNR_EDGE + 1 && is_num(pow[c])) { sum += pow[c]; m++; }
    }
    return m >= SNR_MARK_MIN ? sum / m : NAN;
}

/* Each word's key-down power (itila2's rule): the text has k words; the keying of wsegs[0, i1)
 * is cut at its k-1 longest gaps. */
static void word_powers(itila_state_t *st, scratch_t *sc, int i1, int n_dec) {
    st->n_word_pow = 0;
    int k = 0;
    for (const char *c = sc->text; *c; c++)
        if (*c != ' ' && (c == sc->text || c[-1] == ' ')) k++;
    if (k > MAX_WORD_POW) k = MAX_WORD_POW;
    int first = 0, last = i1 - 1;
    while (first < i1 && sc->wsegs[first].cls >= C_GE) first++;
    while (last >= 0 && sc->wsegs[last].cls >= C_GE) last--;
    if (k < 1 || first > last) return;
    int cut[MAX_WORD_POW], n_cut = 0;
    for (int r = first + 1; r < last; r++) {
        if (sc->wsegs[r].cls < C_GE) continue;
        int d = sc->wsegs[r].b - sc->wsegs[r].a;
        if (n_cut < k - 1) { cut[n_cut++] = r; continue; }
        int lo = 0;
        for (int q = 1; q < n_cut; q++)
            if (sc->wsegs[cut[q]].b - sc->wsegs[cut[q]].a < sc->wsegs[cut[lo]].b - sc->wsegs[cut[lo]].a) lo = q;
        if (n_cut > 0 && d > sc->wsegs[cut[lo]].b - sc->wsegs[cut[lo]].a) cut[lo] = r;
    }
    if (n_cut != k - 1) return;
    int ws = sc->wsegs[first].a;
    for (int r = first; r <= last; r++) {
        int is_cut = 0;
        for (int q = 0; q < n_cut; q++) if (cut[q] == r) { is_cut = 1; break; }
        if (!is_cut && r < last) continue;
        int we = is_cut ? sc->wsegs[r].a : sc->wsegs[r].b;
        if (we > n_dec) we = n_dec;
        if (st->n_word_pow < MAX_WORD_POW)
            st->word_pow[st->n_word_pow++] = we > ws ? mark_power(sc->pw + ws, sc->marks + ws, we - ws) : NAN;
        ws = sc->wsegs[r].b;
    }
}

/* ------------------------------------------------------------------ public API */

itila_t itila_create(int sample_rate, double lpf_hz) {
    (void)lpf_hz;
    if (sample_rate != BAYES_RATE) return NULL;   /* the core assumes 200 Hz throughout */
    itila_state_t *st = (itila_state_t *)calloc(1, sizeof(itila_state_t));
    if (!st) return NULL;
    st->sample_rate = sample_rate;
    st->last_cost = NO_COST;
    st->last_mark_pow = NAN;
    st->carry_env = (double *)malloc(CARRY_MAX * sizeof(double));
    if (!st->carry_env) { free(st); return NULL; }
    return (itila_t)st;
}

void itila_free(itila_t h) {
    if (!h) return;
    itila_state_t *st = (itila_state_t *)h;
    free(st->carry_env);
    free(st->carry_pow);
    free(st->words);
    free(st);
}

/* itila_feed and itila_feed_pow: pow NULL or the window's linear power. */
static void feed(itila_state_t *st, scratch_t *sc, const double *envelope, const double *pow, int n,
                 double ev_thresh) {
    int carry = st->carry_n;
    st->carry_n = 0;
    if (n < st->sample_rate || n > MAX_ENV) return;
    if (carry + n > MAX_ENV) carry = 0;
    memcpy(sc->raw, st->carry_env, (size_t)carry * sizeof(double));
    for (int i = 0; i < n; i++) sc->raw[carry + i] = is_num(envelope[i]) ? envelope[i] : 0.0;
    if (pow) {
        memcpy(sc->pw, st->carry_pow, (size_t)carry * sizeof(double));
        memcpy(sc->pw + carry, pow, (size_t)n * sizeof(double));
    }
    n += carry;
    if (!decode_window(st, sc, n, ev_thresh, 1)) return;

    int cut = commit_cut(sc, n);
    st->carry_n = n - cut;
    memcpy(st->carry_env, sc->raw + cut, (size_t)st->carry_n * sizeof(double));
    if (pow) memcpy(st->carry_pow, sc->pw + cut, (size_t)st->carry_n * sizeof(double));
    int i1 = 0;
    while (i1 < sc->n_wsegs && sc->wsegs[i1].b <= cut) i1++;    /* a gap across the cut ends the text */
    beam_text(st, sc, 0, i1);
    if (!sc->text[0]) return;

    int last_mdl = 0;
    for (int i = 0; i < i1; i++) if (sc->wsegs[i].cls < C_GE) last_mdl = sc->wsegs[i].mdl;
    st->last_wpm = model_wpm(&sc->models[last_mdl]);
    st->last_cost = timing_cost(sc, 0, i1);
    if (pow) {
        memset(sc->marks, 0, (size_t)n);
        for (int i = 0; i < i1; i++)
            if (sc->wsegs[i].cls < C_GE) memset(sc->marks + sc->wsegs[i].a, 1, (size_t)(sc->wsegs[i].b - sc->wsegs[i].a));
        st->last_mark_pow = mark_power(sc->pw, sc->marks, cut);
        word_powers(st, sc, i1, cut);
    }
    strncpy(st->result_buf, sc->text, RESULT_BUF - 1);
    st->result_buf[RESULT_BUF - 1] = '\0';
}

/* Text of the window up to its last word gap; the envelope after it is kept and decoded with the
 * next window.  "" when the window shows no CW.  With pow, the window's linear power (same n
 * samples), carried with the envelope, for the mark and word powers. */
const char *itila_feed_pow(itila_t h, const double *envelope, const double *pow, int n,
                           double freq_khz, double ev_thresh) {
    itila_state_t *st = (itila_state_t *)h;
    (void)freq_khz;
    st->result_buf[0] = '\0';
    st->last_mark_pow = NAN;
    st->last_cost = NO_COST;
    st->n_word_pow = 0;
    if (pow && !st->carry_pow && !(st->carry_pow = (double *)calloc(CARRY_MAX, sizeof(double)))) pow = NULL;
    int owned;
    scratch_t *sc = scratch_get(&owned);
    if (!sc) { st->carry_n = 0; return st->result_buf; }
    feed(st, sc, envelope, pow, n, ev_thresh);
    scratch_put(sc, owned);
    return st->result_buf;
}

const char *itila_feed(itila_t h, const double *envelope, int n, double freq_khz, double ev_thresh) {
    return itila_feed_pow(h, envelope, NULL, n, freq_khz, ev_thresh);
}

int itila2_get_word_pow(itila_t h, double *out, int max) {
    if (!h || !out) return 0;
    itila_state_t *st = (itila_state_t *)h;
    int n = st->n_word_pow < max ? st->n_word_pow : max;
    for (int i = 0; i < n; i++) out[i] = st->word_pow[i];
    return n;
}

double itila_get_mark_power(itila_t h) { return h ? ((itila_state_t *)h)->last_mark_pow : NAN; }
double itila_get_last_cost(itila_t h) { return h ? ((itila_state_t *)h)->last_cost : NO_COST; }
double itila_get_wpm(itila_t h) { return h ? ((itila_state_t *)h)->last_wpm : 0.0; }

/* itila2's option bits do nothing here. */
int itila2_set_opts(itila_t h, int opts) { (void)opts; return h ? 0 : -1; }

/* A monitor's decoder: words ("W1\nW2", heard in this QSO) earn bonus on top of the token prior.
 * Every over is timed on its own always, so per_over changes nothing.  Returns 0, -1 on error. */
int itila2_set_monitor(itila_t h, int per_over, const char *words, double bonus) {
    itila_state_t *st = (itila_state_t *)h;
    (void)per_over;
    if (!st) return -1;
    st->words_bonus = bonus;
    free(st->words);
    st->words = NULL;
    if (!words || !*words) return 0;
    size_t n = strlen(words);
    if (!(st->words = malloc(n + 3))) return -1;
    st->words[0] = '\n'; memcpy(st->words + 1, words, n); st->words[n + 1] = '\n'; st->words[n + 2] = '\0';
    return 0;
}

/* Live Monitor step (itila2's contract): decode env[0, n), a rolling window, with nothing carried.
 * stable: the words from commit_from to the new commit point, the window's last word gap (or
 * force_cut); live: the open text after it.  *last_mark: the last key-down before the cut;
 * *seg_ev: the committed stretch's evidence in nats (its marks' LLR).  Returns the commit point,
 * -1 when the window shows no CW. */
#define STREAM_FALLBACK_S 3.0     /* [guess] no word gap for this long: commit at the window's cut */
#define MARK_DITS    4.0          /* [def] dits a mark takes with the gap after it, on average (a dit 2, a dah 4,
                                   * letter and word gaps more) */
static int stream_step(itila_state_t *st, scratch_t *sc, const double *env, int n, int commit_from,
                       double ev_thresh, char *stable, char *live, int len, int *last_mark,
                       double *seg_ev, int force_cut) {
    if (n < st->sample_rate || n > MAX_ENV || len < 2) return -1;
    if (commit_from < 0) commit_from = 0;
    if (commit_from > n) commit_from = n;
    for (int i = 0; i < n; i++) sc->raw[i] = is_num(env[i]) ? env[i] : 0.0;
    /* The window mostly repeats the last step's.  The models are fitted again only when the new
     * audio since the last fit could teach one: as long as OVER_MARKS marks at the carried speed. */
    int fresh = n;                              /* samples since the last step: where its tail lies now */
    for (int at = n - STREAM_TAIL; st->stream_have && at >= 0; at--)
        if (memcmp(sc->raw + at, st->stream_tail, sizeof st->stream_tail) == 0) { fresh = n - STREAM_TAIL - at; break; }
    if (n >= STREAM_TAIL) { memcpy(st->stream_tail, sc->raw + n - STREAM_TAIL, sizeof st->stream_tail); st->stream_have = 1; }
    st->stream_fresh += fresh;
    int learn = st->n_bank == 0
        || st->stream_fresh >= OVER_MARKS * MARK_DITS * exp(st->bank[st->n_bank - 1].mu[C_DIT]);
    if (!learn && !decode_window(st, sc, n, ev_thresh, 0)) learn = 1;   /* nothing read: fit afresh */
    if (learn) {
        st->stream_fresh = 0;
        if (!decode_window(st, sc, n, ev_thresh, 1)) return -1;
    }

    int cut = commit_cut(sc, n);
    if (cut < commit_from) cut = commit_from;
    int wcut = -1;
    if (force_cut >= 0) wcut = force_cut < commit_from ? commit_from : force_cut > n ? n : force_cut;
    for (int i = sc->n_wsegs - 1; wcut < 0 && i >= 0; i--) {
        const seg_t *g = &sc->wsegs[i];
        int mid = (g->a + g->b) / 2;
        if (g->cls != C_GW || mid > cut) continue;
        if (mid < commit_from) break;
        wcut = mid;
    }
    if (wcut < 0) wcut = cut - commit_from > STREAM_FALLBACK_S * st->sample_rate ? cut : commit_from;
    cut = wcut;

    int i0 = seg_from(sc, commit_from), i1 = i0;
    while (i1 < sc->n_wsegs && sc->wsegs[i1].b <= cut) i1++;
    double ev = 0.0;
    int last_mdl = -1;
    for (int i = i0; i < i1; i++) {
        if (sc->wsegs[i].cls >= C_GE) continue;
        ev += sc->cs[sc->wsegs[i].b] - sc->cs[sc->wsegs[i].a];
        if (last_mark) *last_mark = sc->wsegs[i].b - 1;
        last_mdl = sc->wsegs[i].mdl;
    }
    if (cut > commit_from) {
        beam_text(st, sc, i0, i1);
        strncpy(stable, sc->text, (size_t)len - 1);
        stable[len - 1] = '\0';
    }
    st->last_cost = timing_cost(sc, i0, i1);
    if (stable[0] && seg_ev) *seg_ev = ev;
    int j0 = i1;
    while (j0 < sc->n_wsegs && sc->wsegs[j0].a < cut && sc->wsegs[j0].cls >= C_GE) j0++;
    if (n > cut) {
        beam_text(st, sc, j0, sc->n_wsegs);
        strncpy(live, sc->text, (size_t)len - 1);
        live[len - 1] = '\0';
        for (int i = j0; i < sc->n_wsegs; i++) if (sc->wsegs[i].cls < C_GE) last_mdl = sc->wsegs[i].mdl;
    }
    if (last_mdl >= 0) st->last_wpm = model_wpm(&sc->models[last_mdl]);
    return cut;
}

int itila2_stream_step(itila_t h, const double *env, int n, int commit_from, double ev_thresh,
                       char *stable, char *live, int len, int *last_mark, double *seg_ev,
                       int force_cut) {
    itila_state_t *st = (itila_state_t *)h;
    if (last_mark) *last_mark = -1;
    if (seg_ev) *seg_ev = NAN;
    st->last_cost = NO_COST;
    if (len > 0) { stable[0] = '\0'; live[0] = '\0'; }
    int owned;
    scratch_t *sc = scratch_get(&owned);
    if (!sc) return -1;
    int cut = stream_step(st, sc, env, n, commit_from, ev_thresh, stable, live, len, last_mark, seg_ev, force_cut);
    scratch_put(sc, owned);
    return cut;
}

/* ------------------------------------------------------------------ test hook */

/* Test-only export (tests/test_itila2b_core.py): the text of key runs (is_mark, dur in samples)
 * read by the sender model and the beam,
 * with ideal evidence of llr nats per sample.  Returns the text length, -1 on error. */
int itila2b_test_decode_runs(const int *is_mark, const int *dur, int n, double llr, char *out, int out_len) {
    int owned;
    scratch_t *sc = scratch_get(&owned);
    itila_state_t st;
    memset(&st, 0, sizeof st);
    if (!sc) return -1;
    if (out_len < 1) { scratch_put(sc, owned); return -1; }
    int T = 0;
    sc->cs[0] = 0.0;
    for (int r = 0; r < n; r++)
        for (int k = 0; k < dur[r] && T < MAX_ENV; k++, T++) {
            sc->llr[T] = is_mark[r] ? llr : -llr;
            sc->cs[T + 1] = sc->cs[T] + sc->llr[T];
        }
    if (T < 2 * DMIN) { out[0] = '\0'; scratch_put(sc, owned); return 0; }
    over_t whole = { 0, T, 0.0 };
    int e_at[2], E = find_edges(sc, &whole, 1, T, e_at), ns;
    model_t m;
    int src;
    fit(sc, 0, E, NULL, 0, 1, &m, &ns, &src);
    sc->n_models = 1; sc->models[0] = m;
    sc->n_wsegs = ns;
    memcpy(sc->wsegs, sc->seg_best, (size_t)ns * sizeof(seg_t));
    beam_text(&st, sc, 0, ns);
    strncpy(out, sc->text, (size_t)out_len - 1);
    out[out_len - 1] = '\0';
    scratch_put(sc, owned);
    return (int)strlen(out);
}

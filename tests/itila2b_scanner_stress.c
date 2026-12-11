/*
 * itila2b_scanner_stress.c: the scanner's threads under ThreadSanitizer (tests/test_itila2b_scanner_stress.py).
 * A feed thread (keyed signals, a runner and its off-tone callers, in noise), a decode thread, a
 * thread of getters and a thread of settings: AFC and tone lock toggled, pause, exclusions that evict
 * bins, evidence, DSP and decode thread counts, SNR marks turned on, the monitor opened, read and
 * closed; the decode stops for 90 s of IQ in every 200 s, so the rings fill.  Runs for argv[1] seconds.  Built by the test, never shipped:
 *   gcc -fsanitize=thread -O1 -g -pthread -I.. tests/itila2b_scanner_stress.c -lm
 */
#include "../itila2b_scanner.c"

#define FS      48000
#define CENTER  7030000.0
#define CHUNK   4800
#define WIN     400
#define N_SIG   6

static int stop;                    /* set by main when the time is up */
static ItilaSc *sc;
static int64_t fed;                 /* IQ samples fed */

static int stopped(void) { return __atomic_load_n(&stop, __ATOMIC_ACQUIRE); }
static void pause_ms(long ms) { struct timespec ts = { 0, ms * 1000 * 1000 }; nanosleep(&ts, NULL); }
static double fed_s(void) { return (double)__atomic_load_n(&fed, __ATOMIC_RELAXED) / FS; }

/* ---- a decoder: reads every sample of its window, copies "CQ TEST" now and then ---- */
static void *d_create(int rate, double lpf) { (void)rate; (void)lpf; return calloc(1, sizeof(double)); }
static const char *d_feed(void *h, const double *env, int n, double f, double ev)
{
    double s = 0.0;
    for (int i = 0; i < n; i++) s += env[i];
    *(double *)h = s + f + ev;
    return ((long)(s * 1e6) & 3) == 0 ? "CQ TEST" : "";
}
static const char *d_feed_pow(void *h, const double *env, const double *pw, int n, double f, double ev)
{
    double s = 0.0;
    for (int i = 0; i < n; i++) s += isnan(pw[i]) ? 0.0 : pw[i];
    *(double *)h += s;
    return d_feed(h, env, n, f, ev);
}
static void   d_free(void *h) { free(h); }
static double d_wpm(void *h) { (void)h; return 22.0; }
static double d_cost(void *h) { (void)h; return 5.0; }
static double d_mark(void *h) { return fabs(*(double *)h) + 1.0; }
static int    d_words(void *h, double *out, int max) { int n = max < 3 ? max : 3; for (int i = 0; i < n; i++) out[i] = d_mark(h); return n; }

static double noise(uint64_t *s)      /* uniform, mean 0: white enough for the scan */
{
    *s = *s * 6364136223846793005ULL + 1442695040888963407ULL;
    return ((double)(*s >> 11) / 9007199254740992.0) - 0.5;
}

/* Keyed tones: (offset Hz, key period s, on share); signal 1 and 2 are callers 25 and 60 Hz off signal 0. */
static const double SIG[N_SIG][3] = {
    {-9000.0, 0.11, 0.5}, {-8975.0, 0.09, 0.4}, {-8940.0, 0.13, 0.5}, {-3000.0, 0.07, 0.6}, {2500.0, 0.2, 0.5}, {11000.0, 0.05, 0.3},
};

static void *feeder(void *arg)
{
    (void)arg;
    static double i_buf[CHUNK], q_buf[CHUNK];
    double pr[N_SIG], pi[N_SIG], wr[N_SIG], wi[N_SIG];      /* each tone's phasor and its step */
    for (int s = 0; s < N_SIG; s++) {
        pr[s] = 1.0; pi[s] = 0.0;
        wr[s] = cos(2.0 * M_PI * SIG[s][0] / FS); wi[s] = sin(2.0 * M_PI * SIG[s][0] / FS);
    }
    uint64_t rng = 12345;
    int64_t t = 0;
    while (!stopped()) {
        int turn = (int)((double)t / FS / 4.0) % 4;           /* who keys: the runner, then a caller */
        for (int k = 0; k < CHUNK; k++, t++) {
            double ts = (double)t / FS, zi = 0.05 * noise(&rng), zq = 0.05 * noise(&rng);
            for (int s = 0; s < N_SIG; s++) {
                double r = pr[s] * wr[s] - pi[s] * wi[s];
                pi[s] = pr[s] * wi[s] + pi[s] * wr[s]; pr[s] = r;
                if ((s == 1 && turn != 1) || (s == 2 && turn != 3) || (s == 0 && (turn & 1))) continue;
                if (fmod(ts, SIG[s][1]) > SIG[s][1] * SIG[s][2]) continue;
                zi += pr[s]; zq += pi[s];
            }
            i_buf[k] = zi; q_buf[k] = zq;
        }
        itila_sc_feed_iq(sc, i_buf, q_buf, CHUNK);
        __atomic_store_n(&fed, t, __ATOMIC_RELAXED);
    }
    return NULL;
}

static void *decoder(void *arg)
{
    (void)arg;
    static ScDecodeResult res[64];
    unsigned long long got = 0;
    while (!stopped()) {
        if (fmod(fed_s(), 200.0) < 110.0)                    /* then 90 s of IQ undrained: full rings drop */
            got += (unsigned long long)itila_sc_decode_ready(sc, WIN, res, 64);
        pause_ms(1);
    }
    return (void *)(uintptr_t)(got > 0);
}

static void *getters(void *arg)
{
    (void)arg;
    double f[SC_MAX_BINS], env[16000];
    int ages[SC_MAX_BINS];
    long long end;
    double afc, sum = 0.0;
    while (!stopped()) {
        int n = itila_sc_list_bins(sc, f, SC_MAX_BINS);
        for (int i = 0; i < n; i++) sum += itila_sc_get_afc_hz(sc, f[i]);
        sum += itila_sc_bin_count(sc) + itila_sc_bins_peak(sc) + (double)itila_sc_env_drops(sc);
        sum += itila_sc_list_bin_ages(sc, ages, SC_MAX_BINS);
        unsigned long long w, b;
        itila_sc_tone_lock_stats(sc, &w, &b);
        sum += (double)(w + b + itila_sc_excl_released(sc) + itila_sc_excl_blocked(sc));
        int m = itila_sc_monitor_read(sc, env, 16000, &end, &afc);
        for (int i = 0; i < m; i++) sum += env[i];
        pause_ms(1);
    }
    return (void *)(uintptr_t)(sum != 0.0);
}

static void *settings(void *arg)
{
    (void)arg;
    double f[SC_MAX_BINS];
    for (int k = 0; !stopped(); k++) {                      /* a step each 0.5 s of IQ */
        while (!stopped() && fed_s() < 0.5 * k) pause_ms(1);
        itila_sc_set_afc(sc, k % 13 != 0);
        itila_sc_set_tone_lock(sc, k % 11 ? 8.0 : 0.0);
        itila_sc_set_pause(sc, k % 7 == 6);
        int n = itila_sc_list_bins(sc, f, SC_MAX_BINS);
        if (n) {
            double g = f[k % n];
            if (k % 16 == 0) itila_sc_exclude(sc, g - 10.0, g + 10.0, 0.5);  /* evicts it at the next scan */
            itila_sc_mark_evidence(sc, g);
            if (k % 6 == 1) itila_sc_monitor_open(sc, g + 3.0);
        }
        if (k % 6 == 4) itila_sc_monitor_close(sc);
        if (k == 20) itila_sc_set_snr_marks(sc, 1);
        if (k % 25 == 10) itila_sc_set_threads(sc, 1 + k % 3);
        if (k % 40 == 30) itila_sc_set_decode_threads(sc, 1 + k % 2);
    }
    return NULL;
}

int main(int argc, char **argv)
{
    double seconds = argc > 1 ? atof(argv[1]) : 5.0;
    sc = itila_sc_create(FS, CENTER, 64, 12.0, WIN, 4096, 50.0, CENTER - 20000.0, CENTER + 20000.0);
    if (!sc) return 2;
    itila_sc_set_decoder(sc, d_create, d_feed, d_free, d_wpm, 1.5);
    itila_sc_set_cost_fn(sc, d_cost);
    itila_sc_set_decoder_pow(sc, d_feed_pow, d_mark);
    itila_sc_set_word_pow(sc, d_words);
    itila_sc_set_threads(sc, 2);
    itila_sc_set_decode_threads(sc, 2);
    pthread_t th[4];
    void *(*fn[4])(void *) = { feeder, decoder, getters, settings };
    for (int k = 0; k < 4; k++)
        if (pthread_create(&th[k], NULL, fn[k], NULL) != 0) return 3;
    struct timespec ts = { (time_t)seconds, (long)((seconds - (time_t)seconds) * 1e9) };
    nanosleep(&ts, NULL);
    __atomic_store_n(&stop, 1, __ATOMIC_RELEASE);
    void *r[4];
    for (int k = 0; k < 4; k++) pthread_join(th[k], &r[k]);
    unsigned long long w, b;
    itila_sc_tone_lock_stats(sc, &w, &b);
    printf("%.1f s of IQ, decoded %d, peak bins %d, env drops %llu, excl released %llu, tone lock words %llu blanked %llu\n",
           (double)fed / FS, r[1] != NULL, itila_sc_bins_peak(sc), itila_sc_env_drops(sc), itila_sc_excl_released(sc), w, b);
    itila_sc_free(sc);
    return 0;
}

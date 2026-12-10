/*
 * itila_scanner.h — full _ItilaScanner in C
 *
 * Compile:
 *   gcc -O3 -march=native -ffast-math -shared -fPIC \
 *       -o libitila_scanner.so itila_scanner.c -lm
 */

#ifndef ITILA_SCANNER_H
#define ITILA_SCANNER_H

#ifdef __cplusplus
extern "C" {
#endif

typedef struct ItilaSc ItilaSc;

/*
 * Create scanner.
 *   sample_rate    — input IQ rate (typically 192000)
 *   center_hz      — band center in Hz (e.g. 7090000.0)
 *   max_bins       — hard cap on simultaneous channels (e.g. 80)
 *   min_snr        — energy scan threshold above median in dB (e.g. 12.0)
 *   window_samples — env samples per decode window (window_sec × 200)
 *   energy_win     — FFT size for energy scan (power of 2, e.g. 4096)
 *   grid_hz        — channel grid spacing in Hz (e.g. 100.0 for 0.1 kHz)
 *   band_min_hz    — lower edge of CW band to scan (absolute Hz)
 *   band_max_hz    — upper edge
 *   sos100_flat, n_sos, sos200_flat — ignored (the FIR chain replaced the IIR);
 *                    kept so the signature stays the same
 */
ItilaSc *itila_sc_create(int sample_rate, double center_hz,
                          int max_bins, double min_snr,
                          int window_samples, int energy_win,
                          double grid_hz,
                          double band_min_hz, double band_max_hz,
                          const double *sos100_flat, int n_sos,
                          const double *sos200_flat);

void itila_sc_free(ItilaSc *sc);

/*
 * Feed IQ — runs scan, DSP, accumulation in one call.
 * i_arr/q_arr: float64, length n.
 */
void itila_sc_feed_iq(ItilaSc *sc,
                       const double *i_arr, const double *q_arr, int n);

/*
 * Fill f_hz_out[] with the absolute frequencies of bins that currently
 * hold >= window_samples env samples (ready for decoding).
 * Returns the count written (≤ max_out).
 */
int itila_sc_ready_bins(ItilaSc *sc, double *f_hz_out, int max_out);

/*
 * Drain up to max_n samples from one bin.
 * Returns count written (0 if bin not found or empty).
 */
int itila_sc_drain_env(ItilaSc *sc, double f_hz,
                        double *env100_out, double *env200_out, int max_n);

/* Mark a bin as having produced evidence (call after itila_feed returns non-empty). */
void itila_sc_mark_evidence(ItilaSc *sc, double f_hz);
int  itila_sc_set_pause(ItilaSc *sc, int on);   /* no new bins while on */

/* itila2 scanner only: keep bins off [lo_hz, hi_hz] for hold_sec (RTTY tones). */
void itila_sc_exclude(ItilaSc *sc, double lo_hz, double hi_hz, double hold_sec);
unsigned long long itila_sc_excl_released(ItilaSc *sc);
unsigned long long itila_sc_excl_blocked(ItilaSc *sc);

/* ---- itila2 scanner only (the exports below are not in libitila_scanner.so) ---- */

/* Per-bin DSP threads, C decode and its decoder hooks. */
int itila_sc_set_threads(ItilaSc *sc, int n);
int itila_sc_set_decode_threads(ItilaSc *sc, int n);
void itila_sc_set_decoder(ItilaSc *sc,
                          void *(*create_fn)(int, double),
                          const char *(*feed_fn)(void*, const double*, int, double, double),
                          void (*free_fn)(void*),
                          double (*get_wpm_fn)(void*),
                          double ev_thresh);
void itila_sc_set_cost_fn(ItilaSc *sc, double (*get_last_cost_fn)(void*));
void itila_sc_set_decoder_pow(ItilaSc *sc,
                              const char *(*feed_pow_fn)(void*, const double*, const double*, int, double, double),
                              double (*get_mark_pow_fn)(void*));
void itila_sc_set_word_pow(ItilaSc *sc, int (*fn)(void *h, double *out, int max));
/* itila2_scanner.c keeps its own anonymous ScDecodeResult, so only itila2b_scanner.c declares this. */
#ifdef ITILA2B_SCANNER
/* One decoded window, 304 bytes (RESULT_SIZE in hpsdr_fast.c and sparkgap.py). */
typedef struct ScDecodeResult ScDecodeResult;
int itila_sc_decode_ready(ItilaSc *sc, int window_samples,
                          ScDecodeResult *results, int max_results);
#endif

/* AFC, folded masks, tone lock, SNR marks. */
int    itila_sc_set_afc(ItilaSc *sc, int on);
double itila_sc_get_afc_hz(ItilaSc *sc, double f_hz);
int    itila_sc_set_fold(ItilaSc *sc, int on);
double itila_sc_set_tone_lock(ItilaSc *sc, double gate_hz);
void   itila_sc_tone_lock_stats(ItilaSc *sc, unsigned long long *words, unsigned long long *blanked);
int    itila_sc_set_snr_marks(ItilaSc *sc, int on);
double itila_sc_get_snr(ItilaSc *sc, double f_hz);
double itila_sc_snr_from_power(double mark_pow, double n0, int wide);

/* Env drains and the Live Monitor feed. */
int itila_sc_drain_env_pow(ItilaSc *sc, double f_hz, double *env100_out, double *env200_out,
                           double *p100_out, double *p200_out, int max_n, double *n0_out);
int itila_sc_peek_env(ItilaSc *sc, double f_hz,
                      double *env100_out, double *env200_out, int max_n);
int  itila_sc_monitor_open(ItilaSc *sc, double f_hz);
void itila_sc_monitor_close(ItilaSc *sc);
int  itila_sc_monitor_read(ItilaSc *sc, double *env100, double *env200, int max,
                           long long *end_sample, double *afc_hz);

/* Current number of active bins. */
int itila_sc_bin_count(ItilaSc *sc);

/* Diagnostic counters: env-cap drops since start, peak active bin count. */
unsigned long long itila_sc_env_drops(ItilaSc *sc);
int                itila_sc_bins_peak(ItilaSc *sc);

/* Env samples buffered for a specific bin (0 if not found). */
int itila_sc_env_n(ItilaSc *sc, double f_hz);

/*
 * Fill f_hz_out[] with all active bin frequencies.
 * Returns count written (≤ max_out).
 */
int itila_sc_list_bins(ItilaSc *sc, double *f_hz_out, int max_out);

/*
 * Fill ages_out[] with age in 12 kHz sample units of each active bin
 * (total_samples - created_sample).  Divide by 12000 for seconds.
 * Returns count written (≤ max_out).
 *
 * Use case: discriminate "tighter clustering finds more weak signals
 * (healthy)" from "eviction broken (pathological)" by checking the
 * age distribution.  Healthy: roughly exponential around eviction τ.
 * Pathological: long tail past the eviction threshold.
 */
int itila_sc_list_bin_ages(ItilaSc *sc, int *ages_out, int max_out);

#ifdef __cplusplus
}
#endif

#endif /* ITILA_SCANNER_H */

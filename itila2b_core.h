/* itila2b_core.h: exports of itila2b_core.c that itila.h does not declare. */
#ifndef ITILA2B_CORE_H
#define ITILA2B_CORE_H

#include "itila.h"

const char *itila_feed_pow(itila_t h, const double *envelope, const double *pow, int n,
                           double freq_khz, double ev_thresh);
double itila_get_wpm(itila_t h);
double itila_get_mark_power(itila_t h);
int itila2_get_word_pow(itila_t h, double *out, int max);
int itila2_set_opts(itila_t h, int opts);
int itila2_set_monitor(itila_t h, int per_over, const char *words, double bonus);
int itila2_stream_step(itila_t h, const double *env, int n, int commit_from, double ev_thresh,
                       char *stable, char *live, int len, int *last_mark, double *seg_ev,
                       int force_cut);
int itila2b_test_decode_runs(const int *is_mark, const int *dur, int n, double llr, char *out, int out_len);

#endif

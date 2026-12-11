/*
 * itila2b_scanner_shim.c: test wrappers around itila2b_scanner.c's static tone-lock edits
 * (tests/test_itila2b_scanner_edits.py).  Built by the test, never shipped:
 *   with the flags of the Makefile's libitila2b_scanner.so recipe, minus -march (see the fixture)
 */
#include "../itila2b_scanner.c"

ItilaSc *shim_sc(void) { return calloc(1, sizeof(ItilaSc)); }
void shim_sc_free(ItilaSc *sc) { free(sc); }
unsigned long long shim_blanked(ItilaSc *sc) { return sc->tl_blanked; }

ScBin *shim_bin(void) { return calloc(1, sizeof(ScBin)); }
void shim_bin_free(ScBin *b) { if (b) free(b->ev); free(b); }
long long shim_tail(const ScBin *b) { return b->env_tail; }
long long shim_tot(const ScBin *b) { return b->env_tot; }

/* Envelope samples pushed as bin_push_2k pushes them, and n taken from the front as a window is. */
void shim_push(ScBin *b, const double *v, int n)
{
    for (int i = 0; i < n; i++) b->env100[b->env_tot++ % SC_ENV_CAP] = v[i];
}
void shim_consume(ScBin *b, int n) { b->env_tail += n; b->tail_w = b->env_tail; }   /* tail_w as block_start copies it */

/* The events before the tail dropped, room made for the next block's. */
void shim_prepare(ScBin *b) { ev_prepare(b, 1); }

/* tone_hold's blank of the held over's next word, over [k0, k1). */
void shim_blank(ScBin *b, long long k0, long long k1, int wide)
{
    struct ScToneLock *t = &b->tl;
    t->over_wide = wide;
    t->over_k0[t->over_n] = k0;
    t->over_k1[t->over_n] = k1;
    tone_blank(b, t->over_n);
    t->over_n++;
}
void shim_restore(ScBin *b) { tone_restore(b); }
void shim_flush(ItilaSc *sc, ScBin *b) { tone_over_flush(sc, b); }

/* Samples [a, a + n) as a window copies them. */
void shim_window(const ScBin *b, long long a, int n, double *out) { env_window(b, b->ev_n, a, n, out); }

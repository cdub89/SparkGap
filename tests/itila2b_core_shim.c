/*
 * itila2b_core_shim.c: test wrappers around itila2b_core.c's static stages (tests/test_itila2b_stages.py).
 * Built by the test, never shipped:
 *   with the flags of the Makefile's libitila2b.so recipe, minus -march (see the fixture)
 */
#include "../itila2b_core.c"

static scratch_t *shim_scratch(void) {
    int owned;
    scratch_t *sc = scratch_get(&owned);
    if (owned) { free(sc); return NULL; }       /* no thread-local scratch: the shims need one */
    return sc;
}

static void load_model(model_t *m, const double *mu, const double *sd) {
    for (int c = 0; c < N_CLS; c++) { m->mu[c] = mu[c]; m->sd[c] = sd[c]; }
}

static void store_model(const model_t *m, double *mu, double *sd) {
    for (int c = 0; c < N_CLS; c++) { mu[c] = m->mu[c]; sd[c] = m->sd[c]; }
}

/* Segments a[], b[], cls[] (one model, mdl 0) into sc->wsegs. */
static void load_segs(scratch_t *sc, const int *a, const int *b, const int *cls, int n) {
    for (int i = 0; i < n; i++) {
        sc->wsegs[i].a = (int16_t)a[i]; sc->wsegs[i].b = (int16_t)b[i];
        sc->wsegs[i].cls = (int8_t)cls[i]; sc->wsegs[i].mdl = 0;
    }
    sc->n_wsegs = n;
}

int shim_model_start(double dit, int start, double *mu, double *sd) {
    if (pthread_once(&scratch_once, scratch_init) != 0) return -1;
    model_t m;
    model_start(&m, dit, start);
    store_model(&m, mu, sd);
    return 0;
}

/* find_overs on raw[0, n): over i is [a[i], b[i]) at level[i]. Returns the count. */
int shim_find_overs(const double *raw, int n, int *a, int *b, double *level, double *noise) {
    scratch_t *sc = shim_scratch();
    if (!sc || n < 1 || n > MAX_ENV) return -1;
    memcpy(sc->raw, raw, (size_t)n * sizeof(double));
    over_t ov[MAX_OVERS];
    int no = find_overs(sc, n, ov, noise);
    for (int i = 0; i < no; i++) { a[i] = ov[i].a; b[i] = ov[i].b; level[i] = ov[i].level; }
    return no;
}

/* level_flat of raw[a, b) into y[0, n). */
int shim_level_flat(const double *raw, int n, int a, int b, double level, double noise, double *y) {
    scratch_t *sc = shim_scratch();
    if (!sc || n < 1 || n > MAX_ENV || a < 0 || b > n || a >= b) return -1;
    memcpy(sc->raw, raw, (size_t)n * sizeof(double));
    memset(sc->y, 0, (size_t)n * sizeof(double));
    level_flat(sc, a, b, level, noise);
    memcpy(y, sc->y, (size_t)n * sizeof(double));
    return 0;
}

/* fit_levels of y[0, n); the LLR into llr. Returns the separation. */
double shim_fit_levels(const double *y, int n, double *llr) {
    scratch_t *sc = shim_scratch();
    if (!sc || n < 1 || n > MAX_ENV) return -1.0;
    memcpy(sc->y, y, (size_t)n * sizeof(double));
    double sep = fit_levels(sc, 0, n);
    memcpy(llr, sc->llr, (size_t)n * sizeof(double));
    return sep;
}

/* gate_stretches on segments over a per-sample LLR llr[0, T), one model; cls[] rewritten. */
int shim_gate(const double *llr, int T, const int *a, const int *b, int *cls, int n,
              const double *mu, const double *sd) {
    scratch_t *sc = shim_scratch();
    if (!sc || T < 1 || T > MAX_ENV || n < 0 || n > MAX_ENV) return -1;
    sc->cs[0] = 0.0;
    for (int t = 0; t < T; t++) sc->cs[t + 1] = sc->cs[t] + llr[t];
    load_model(&sc->models[0], mu, sd);
    sc->n_models = 1;
    load_segs(sc, a, b, cls, n);
    gate_stretches(sc, sc->wsegs, n);
    for (int i = 0; i < n; i++) cls[i] = sc->wsegs[i].cls;
    return 0;
}

int shim_commit_cut(const int *a, const int *b, const int *cls, int ns, int n) {
    scratch_t *sc = shim_scratch();
    if (!sc || ns < 0 || ns > MAX_ENV) return -1;
    load_segs(sc, a, b, cls, ns);
    return commit_cut(sc, n);
}

/* carry_model on a bank of n_bank models (bank_mu, bank_sd: N_BANK x N_CLS, in and out). */
int shim_carry_model(double *bank_mu, double *bank_sd, int *n_bank, const double *mu, const double *sd,
                     int src, int *at, int *updated) {
    if (*n_bank < 0 || *n_bank > N_BANK) return -1;
    itila_state_t st;
    memset(&st, 0, sizeof st);
    st.n_bank = *n_bank;
    for (int i = 0; i < st.n_bank; i++) load_model(&st.bank[i], bank_mu + i * N_CLS, bank_sd + i * N_CLS);
    model_t m;
    load_model(&m, mu, sd);
    carry_model(&st, &m, src, at, updated);
    *n_bank = st.n_bank;
    for (int i = 0; i < st.n_bank; i++) store_model(&st.bank[i], bank_mu + i * N_CLS, bank_sd + i * N_CLS);
    return 0;
}

/* timing_cost of segments under one model; mdl[i] past n_models (1) is not timed. */
double shim_timing_cost(const int *a, const int *b, const int *cls, const int *mdl, int ns,
                        const double *mu, const double *sd) {
    scratch_t *sc = shim_scratch();
    if (!sc || ns < 0 || ns > MAX_ENV) return -1.0;
    load_segs(sc, a, b, cls, ns);
    for (int i = 0; i < ns; i++) sc->wsegs[i].mdl = (int8_t)mdl[i];
    load_model(&sc->models[0], mu, sd);
    sc->n_models = 1;
    return timing_cost(sc, 0, ns);
}

/* The sender model fit reads from key runs at llr nats per sample (as itila2b_test_decode_runs). */
int shim_fit_runs(const int *is_mark, const int *dur, int n, double llr, double *mu, double *sd) {
    scratch_t *sc = shim_scratch();
    if (!sc) return -1;
    int T = 0;
    sc->cs[0] = 0.0;
    for (int r = 0; r < n; r++)
        for (int k = 0; k < dur[r] && T < MAX_ENV; k++, T++) {
            sc->llr[T] = is_mark[r] ? llr : -llr;
            sc->cs[T + 1] = sc->cs[T] + sc->llr[T];
        }
    if (T < 2 * DMIN) return 0;
    over_t whole = { 0, T, 0.0 };
    int e_at[2], E = find_edges(sc, &whole, 1, T, e_at), ns, src;
    model_t m;
    fit(sc, 0, E, NULL, 0, 1, &m, &ns, &src);
    store_model(&m, mu, sd);
    return ns;
}

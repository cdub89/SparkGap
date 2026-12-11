/* itila2b_bits.h: the finite test both itila2b libraries use.  They build with -ffast-math, under
 * which isfinite(), isnan() and x == x may be folded to "finite", so a NaN or inf marker (no reading)
 * would read as a number.  Test the exponent bits instead; never isnan/isfinite in these files. */
#ifndef ITILA2B_BITS_H
#define ITILA2B_BITS_H

#include <stdint.h>
#include <string.h>

static inline int finite_bits(double x)
{
    uint64_t u;
    memcpy(&u, &x, sizeof u);
    return (u & 0x7ff0000000000000ULL) != 0x7ff0000000000000ULL;
}

#endif

/* Wire conversion only. Session lifetime and hop scheduling belong to Python. */
#include <stddef.h>
#include <stdint.h>
#include "dsee_config.h"

#if defined(_WIN32) && !defined(_UCRT)
#error Use an x64 MinGW-w64 UCRT compiler
#endif
#if !defined(__x86_64__) || !defined(__AVX__) || !defined(__FMA__) || !defined(_OPENMP)
#error Expected x86-64, AVX, FMA and OpenMP
#endif

_Static_assert(sizeof(void *) == 8 && sizeof(int) == 4 && sizeof(float) == 4,
               "unsupported ABI");
_Static_assert(sizeof(DseeMediaFacts) == 84 && offsetof(DseeMediaFacts, path_has_cbr) == 80,
               "DseeMediaFacts layout changed");
_Static_assert(sizeof(DseeSource) == 56 && offsetof(DseeSource, offset) == 52,
               "DseeSource layout changed");
_Static_assert(sizeof(DseeCfg) == 92 && offsetof(DseeCfg, gain_a) == 76,
               "DseeCfg layout changed");

/* Rust's saturating f32 -> Q31 cast truncates toward zero (NaN -> 0).
 * Never round to the nearest output LSB or send HEQ-only Q31 through float. */
static int32_t to_q31(float x)
{
    if (x >= 1.0f) return INT32_MAX;
    if (x <= -1.0f) return INT32_MIN;
    if (x != x) return 0;
    return (int32_t)((double)x * 2147483648.0);
}

DSEE_API int dsee_pack_pcm(const float *samples, const int32_t *q31,
                           size_t count, int bits, uint8_t *dest)
{
    if ((!samples == !q31) || !dest || (bits != 16 && bits != 24 && bits != 32))
        return 1;
    for (size_t i = 0; i < count; ++i) {
        uint32_t v = (uint32_t)(q31 ? q31[i] : to_q31(samples[i]));
        if (bits == 32) *dest++ = (uint8_t)v;
        if (bits >= 24) *dest++ = (uint8_t)(v >> 8);
        *dest++ = (uint8_t)(v >> 16);
        *dest++ = (uint8_t)(v >> 24);
    }
    return 0;
}

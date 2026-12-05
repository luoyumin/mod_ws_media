/* SPDX-License-Identifier: MPL-1.1 */
#include "../src/ws_media_queue.h"
#include <assert.h>
#include <stdio.h>

int main(void)
{
    unsigned char queue[65], input[68];
    size_t used = 0;
    for (size_t n = 0; n < sizeof(input); n++)
        input[n] = (unsigned char)n;
    memset(queue, 0xcc, sizeof(queue));
    assert(!wm_pcm_append(queue, &used, 64, 32, 4, input, 48));
    assert(used == 48);
    assert(wm_pcm_append(queue, &used, 64, 32, 4, input, 32));
    assert(used == 64 && !memcmp(queue, input + 16, 32) && !memcmp(queue + 32, input, 32));
    assert(queue[64] == 0xcc);
    assert(wm_pcm_append(queue, &used, 64, 32, 4, input, 68));
    assert(used == 64 && queue[64] == 0xcc);
    assert(wm_pcm_append(queue, &used, 64, 32, 4, input, 3));
    assert(used == 64);
    /* Non-aligned configured caps/thresholds must never split stereo samples. */
    for (size_t cap = 9; cap <= 64; cap++) {
        for (size_t trim = 1; trim < cap; trim++) {
            used = 0;
            queue[cap] = 0xcc;
            for (size_t n = 0; n < 100; n++) {
                size_t length = 4 * (1 + n % 16);
                wm_pcm_append(queue, &used, cap, trim, 4, input, length);
                assert(used <= cap && !(used % 4));
                assert(queue[cap] == 0xcc);
                if (length <= cap)
                    assert(!memcmp(queue + used - length, input, length));
            }
        }
    }
    puts("PASS PCM queue cap, newest-tail retention, oversize rejection and sample alignment");
    return 0;
}

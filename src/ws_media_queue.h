/* SPDX-License-Identifier: MPL-1.1 */
#ifndef WS_MEDIA_QUEUE_H
#define WS_MEDIA_QUEUE_H
#include <stddef.h>
#include <string.h>

/* Append one complete PCM frame, retaining the newest sample-aligned tail on
 * overflow. Return 1 when any audio was dropped, 0 otherwise. Caller locks. */
static inline int wm_pcm_append(unsigned char *queue, size_t *used, size_t capacity, size_t trim,
                                size_t alignment, const void *frame, size_t length)
{
    int dropped = 0;
    if (!alignment || length % alignment || length > capacity)
        return 1;
    if (length > capacity - *used) {
        size_t keep = trim;
        if (keep > capacity - length)
            keep = capacity - length;
        keep -= keep % alignment;
        if (keep > *used)
            keep = *used;
        memmove(queue, queue + *used - keep, keep);
        *used = keep;
        dropped = 1;
    }
    memcpy(queue + *used, frame, length);
    *used += length;
    return dropped;
}
#endif

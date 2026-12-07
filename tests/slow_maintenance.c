/* SPDX-License-Identifier: MPL-1.1 */
/* GNU ld test wrapper. Delay only the module's maintenance timer.
 * The RTP source, socket readiness and libwebsockets timers run normally. */
#include "../src/ws_media.h"

void __real_lws_sul_schedule(struct lws_context *, int, lws_sorted_usec_list_t *, sul_cb_t, lws_usec_t);

void __wrap_lws_sul_schedule(struct lws_context *ctx, int tsi, lws_sorted_usec_list_t *sul, sul_cb_t cb,
                             lws_usec_t delay)
{
    if (sul == &wm.tick && delay > 0 && delay < 60000)
        delay = 60000;
    __real_lws_sul_schedule(ctx, tsi, sul, cb, delay);
}

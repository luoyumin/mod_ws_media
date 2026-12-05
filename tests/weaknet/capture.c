/* Linux benchmark build only. Mark actual stereo captures before queue admission. */
#include <switch.h>
#include <fcntl.h>
#include <stdint.h>
#include <time.h>
#include <unistd.h>

struct capture_record {
    uint64_t ns;
    uint32_t leg, first, samples, reserved;
};

static uint32_t next_sample[256];
static int trace_fd;

__attribute__((constructor)) static void open_trace(void)
{
    const char *path = getenv("WEAKNET_TRACE");
    trace_fd = path ? open(path, O_APPEND | O_CREAT | O_EXCL | O_WRONLY | O_CLOEXEC, 0600) : -1;
    if (trace_fd < 0) {
        perror("open WEAKNET_TRACE");
        abort();
    }
}

__attribute__((destructor)) static void close_trace(void)
{
    close(trace_fd);
}

switch_status_t __real_switch_core_media_bug_read(switch_media_bug_t *, switch_frame_t *, switch_bool_t);

switch_status_t __wrap_switch_core_media_bug_read(switch_media_bug_t *bug, switch_frame_t *frame, switch_bool_t fill)
{
    switch_status_t status = __real_switch_core_media_bug_read(bug, frame, fill);
    if (status != SWITCH_STATUS_SUCCESS || !frame->datalen || switch_test_flag(frame, SFF_CNG))
        return status;

    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now))
        abort();
    switch_channel_t *channel = switch_core_session_get_channel(switch_core_media_bug_get_session(bug));
    const char *id = switch_channel_get_variable(channel, "weaknet_leg");
    int leg = id ? atoi(id) : 0;
    if (leg < 1 || leg > 255 || frame->datalen != frame->samples * 4 || frame->rate != 16000)
        abort();

    /* One serialized READ callback per leg. Each stereo sample instant carries
     * the leg in its high byte and the absolute sample offset in its low 24 bits. */
    struct capture_record rec = {(uint64_t)now.tv_sec * 1000000000 + now.tv_nsec,
                                 (uint32_t)leg, next_sample[leg], frame->samples, 0};
    next_sample[leg] += frame->samples;
    if (next_sample[leg] >= (1u << 24))
        abort();
    uint16_t *pcm = frame->data;
    for (uint32_t i = 0; i < frame->samples; i++) {
        uint32_t mark = ((uint32_t)leg << 24) | (rec.first + i);
        pcm[2 * i] = (uint16_t)mark;
        pcm[2 * i + 1] = (uint16_t)(mark >> 16);
    }
    if (write(trace_fd, &rec, sizeof(rec)) != sizeof(rec))
        abort();
    return status;
}

/* SPDX-License-Identifier: MPL-1.1
 * FreeSWITCH media integration. The service thread owns the registry. A media
 * bug owns a live reference until CLOSE; collection only happens after CLOSE.
 * Never hold wm.lock across a FreeSWITCH media-bug operation (lock inversion).
 */
#include "ws_media.h"
#include "ws_media_queue.h"
#include <stdlib.h>
#include <string.h>
#include <stdio.h>

const char *wm_capture_name(wm_capture c)
{
    static const char *names[] = {"read", "write", "mixed", "stereo"};
    return names[c];
}
static int capture_parse(const char *v, wm_capture *out)
{
    int i;
    for (i = 0; i < 4; i++)
        if (!strcasecmp(v, wm_capture_name((wm_capture)i))) {
            *out = (wm_capture)i;
            return 0;
        }
    return -1;
}
static void replace(char **p, const char *v)
{
    free(*p);
    *p = strdup(v);
}
static int copy_checked(char *dst, size_t size, const char *src)
{
    if (strlen(src) >= size)
        return -1;
    memcpy(dst, src, strlen(src) + 1);
    return 0;
}
static int parse_url(wm_config *cfg, const char *url)
{
    char buf[2048];
    const char *prot, *address, *path;
    int port;
    if (copy_checked(buf, sizeof(buf), url))
        return -1;
    if (lws_parse_uri(buf, &prot, &address, &port, &path) || (strcmp(prot, "ws") && strcmp(prot, "wss")) ||
        port < 1 || port > 65535 || !*address)
        return -1;
    if (copy_checked(cfg->host, sizeof(cfg->host), address) || strlen(path) + 2 > sizeof(cfg->path))
        return -1;
    snprintf(cfg->path, sizeof(cfg->path), "/%s", path);
    cfg->ssl = !strcmp(prot, "wss");
    cfg->port = port;
    return 0;
}
static const char *resolve(wm_stream *s, switch_channel_t *ch, int argc, char **argv, const cJSON *req)
{
    const char *v, *url = NULL, *capture = NULL;
    int i;
    cJSON *item;
    s->cfg = wm.cfg;
    s->capture = WM_READ;
    s->call_id = strdup(s->uuid);
    s->role = strdup("self");
    s->meta = strdup("{}");
    if ((v = switch_channel_get_variable(ch, "ws_media_role")))
        replace(&s->role, v);
    if ((v = switch_channel_get_variable(ch, "ws_media_call_id")))
        replace(&s->call_id, v);
    if ((v = switch_channel_get_variable(ch, "ws_media_meta")))
        replace(&s->meta, v);
    for (i = 0; i < argc; i++) {
        if (!strncasecmp(argv[i], "ws://", 5) || !strncasecmp(argv[i], "wss://", 6)) {
            url = argv[i];
        } else if (!strncmp(argv[i], "in=", 3)) {
            capture = argv[i] + 3;
        } else if (!strncmp(argv[i], "role=", 5))
            replace(&s->role, argv[i] + 5);
        else if (!strncmp(argv[i], "call_id=", 8))
            replace(&s->call_id, argv[i] + 8);
        else
            return "invalid_argument";
    }
    if (req) {
        item = cJSON_GetObjectItemCaseSensitive(req, "in");
        if (item) {
            if (!cJSON_IsString(item))
                return "invalid_capture";
            capture = item->valuestring;
        }
        item = cJSON_GetObjectItemCaseSensitive(req, "role");
        if (item) {
            if (!cJSON_IsString(item))
                return "invalid_role";
            replace(&s->role, item->valuestring);
        }
        item = cJSON_GetObjectItemCaseSensitive(req, "call_id");
        if (item) {
            if (!cJSON_IsString(item))
                return "invalid_call_id";
            replace(&s->call_id, item->valuestring);
        }
        item = cJSON_GetObjectItemCaseSensitive(req, "meta");
        if (item) {
            if (!cJSON_IsObject(item))
                return "invalid_meta";
            free(s->meta);
            s->meta = cJSON_PrintUnformatted(item);
        }
    }
    if (!url && !req)
        url = switch_channel_get_variable(ch, "ws_media_url");
    if (url && parse_url(&s->cfg, url))
        return "invalid_url";
    if (!capture)
        capture = switch_channel_get_variable(ch, "ws_media_in");
    if (capture && capture_parse(capture, &s->capture))
        return "invalid_capture";
    if (!s->call_id || !s->role || !s->meta)
        return "out_of_memory";
    if (strlen(s->call_id) > 512 || strlen(s->role) > 128 || strlen(s->meta) > 4096)
        return "metadata_too_large";
    item = cJSON_ParseWithOpts(s->meta, NULL, 1);
    if (!cJSON_IsObject(item)) {
        cJSON_Delete(item);
        return "invalid_meta";
    }
    cJSON_Delete(item);
    s->channels = s->capture == WM_STEREO ? 2 : 1;
    return NULL;
}
void wm_event(wm_stream *s, const char *name, const char *error)
{
    switch_event_t *e;
    if (switch_event_create_subclass(&e, SWITCH_EVENT_CUSTOM, name) != SWITCH_STATUS_SUCCESS)
        return;
    switch_event_add_header_string(e, SWITCH_STACK_BOTTOM, "Unique-ID", s->uuid);
    switch_event_add_header_string(e, SWITCH_STACK_BOTTOM, "Call-ID", s->call_id ? s->call_id : s->uuid);
    switch_event_add_header_string(e, SWITCH_STACK_BOTTOM, "Transport", s->server ? "server" : "client");
    if (error)
        switch_event_add_header_string(e, SWITCH_STACK_BOTTOM, "Error", error);
    pthread_mutex_lock(&wm.lock);
    switch_event_add_header(e, SWITCH_STACK_BOTTOM, "Frames-Sent", "%llu",
                            (unsigned long long)s->frames_sent);
    switch_event_add_header(e, SWITCH_STACK_BOTTOM, "Frames-Dropped", "%llu",
                            (unsigned long long)s->frames_dropped);
    switch_event_add_header(e, SWITCH_STACK_BOTTOM, "Bytes-Sent", "%llu", (unsigned long long)s->bytes_sent);
    pthread_mutex_unlock(&wm.lock);
    switch_event_fire(&e);
}
/* FS interleaves tap directions for each native codec channel. Export one
 * sample per direction and time step, independent of the leg's channel count. */
static size_t export_pcm(int16_t *pcm, const switch_frame_t *frame, unsigned tracks)
{
    size_t bytes = (size_t)frame->samples * tracks * sizeof(*pcm);
    if (!bytes || frame->datalen % bytes)
        return 0;
    size_t channels = frame->datalen / bytes;
    if (channels < 2)
        return frame->datalen;

    const int16_t *src = pcm;
    for (unsigned i = 0; i < frame->samples; i++, src += channels * tracks) {
        for (unsigned t = 0; t < tracks; t++) {
            int32_t sum = 0;
            for (size_t ch = 0; ch < channels; ch++)
                sum += src[ch * tracks + t];
            *pcm++ = (int16_t)(sum / (int32_t)channels);
        }
    }
    return bytes;
}
/* First end reason wins, including a media callback racing a control request. */
static int end_capture(wm_stream *s, const char *reason)
{
    int active;
    pthread_mutex_lock(&wm.lock);
    active = s->active;
    if (active) {
        s->reason = reason;
        s->active = s->connected = 0;
        s->used = 0;
    }
    pthread_mutex_unlock(&wm.lock);
    return active;
}
static switch_bool_t capture_cb(switch_media_bug_t *bug, void *data, switch_abc_type_t type)
{
    wm_stream *s = data;
    if (type == SWITCH_ABC_TYPE_CLOSE) {
        pthread_mutex_lock(&wm.lock);
        s->active = s->connected = 0;
        s->used = 0;
        s->closed = 1;
        pthread_mutex_unlock(&wm.lock);
        return SWITCH_TRUE;
    }
    /* FS only emits READ when READ_STREAM is enabled. A write-only tap
     * must consume on WRITE, otherwise its queue is never drained. */
    if ((type == SWITCH_ABC_TYPE_READ && s->capture != WM_WRITE) ||
        (type == SWITCH_ABC_TYPE_WRITE && s->capture == WM_WRITE)) {
        /* A stereo media bug may write twice the native packet size. */
        int16_t pcm[SWITCH_RECOMMENDED_BUFFER_SIZE];
        size_t length;
        switch_frame_t f = {0};
        int capture, format_changed;
        pthread_mutex_lock(&wm.lock);
        capture = s->active && s->connected;
        pthread_mutex_unlock(&wm.lock);
        /* Drain one frame even while disconnected: never replay buffered old audio. */
        f.data = pcm;
        /* FS uses its own native-frame scratch buffer in addition to pcm. */
        f.buflen = SWITCH_RECOMMENDED_BUFFER_SIZE;
        if (switch_core_media_bug_read(bug, &f, SWITCH_FALSE) != SWITCH_STATUS_SUCCESS) {
            switch_codec_implementation_t impl;
            if (switch_core_session_get_read_impl(switch_core_media_bug_get_session(bug), &impl) !=
                    SWITCH_STATUS_SUCCESS ||
                impl.decoded_bytes_per_packet <= f.buflen)
                return SWITCH_TRUE;
            format_changed = 1; /* Renegotiated native frame exceeds FS's scratch buffer. */
        } else {
            format_changed = f.rate != (uint32_t)s->rate || f.samples != s->packet_samples;
        }
        if (format_changed) {
            end_capture(s, "media_format_changed");
            return SWITCH_FALSE; /* FS prunes the bug after releasing its media locks. */
        }
        if (switch_test_flag(&f, SFF_CNG) || !f.datalen || !capture)
            return SWITCH_TRUE;
        length = export_pcm(pcm, &f, s->channels);
        if (!length)
            return SWITCH_TRUE;
        pthread_mutex_lock(&wm.lock);
        if (s->active && s->connected) {
            int was_empty = !s->used;
            s->frames_dropped +=
                wm_pcm_append(s->audio, &s->used, (size_t)s->cfg.queue_size, (size_t)s->cfg.drop_threshold,
                              (size_t)s->channels * 2, pcm, length);
            if (was_empty && s->used && lws_dll2_is_detached(&s->audio_ready)) {
                int wake = !wm.audio_ready.head;
                lws_dll2_add_tail(&s->audio_ready, &wm.audio_ready);
                if (wake)
                    lws_cancel_service(wm.context);
            }
        }
        pthread_mutex_unlock(&wm.lock);
    }
    return SWITCH_TRUE;
}
static void stream_free(wm_stream *s)
{
    pthread_mutex_lock(&wm.lock);
    lws_dll2_remove(&s->audio_ready);
    pthread_mutex_unlock(&wm.lock);
    free(s->call_id);
    free(s->role);
    free(s->meta);
    free(s->audio);
    free(s);
}
static const char *set_media_format(wm_stream *s, const switch_codec_implementation_t *impl,
                                    size_t *required_queue_bytes)
{
    /* Match media_bug_read's decoded sample count, independent of RTP clock
     * rate and the number of native channels downmixed into each track. */
    size_t stride = sizeof(int16_t) * impl->number_of_channels;
    if (!stride || !impl->decoded_bytes_per_packet || impl->decoded_bytes_per_packet % stride ||
        impl->decoded_bytes_per_packet > SWITCH_RECOMMENDED_BUFFER_SIZE || !impl->actual_samples_per_second)
        return "unsupported_media_format";
    s->rate = impl->actual_samples_per_second;
    s->ptime = impl->microseconds_per_packet / 1000;
    s->packet_samples = impl->decoded_bytes_per_packet / stride;
    size_t frame_bytes = (size_t)s->packet_samples * s->channels * sizeof(int16_t);
    if (frame_bytes > (size_t)s->cfg.queue_size) {
        *required_queue_bytes = frame_bytes;
        return "queue_too_small";
    }
    return NULL;
}
const char *wm_attach(const char *uuid, int argc, char **argv, const cJSON *req, wm_conn *conn,
                      wm_stream **out, size_t *required_queue_bytes)
{
    switch_core_session_t *fs;
    switch_channel_t *ch;
    switch_codec_implementation_t impl;
    switch_media_bug_t *bug = NULL;
    switch_media_bug_flag_t flags = SMBF_READ_PING;
    wm_stream *s;
    const char *err;
    *out = NULL;
    *required_queue_bytes = 0;
    wm_collect(); /* stop on the wire makes immediate rebind legal, even before the next timer tick */
    if (!uuid || !*uuid || strlen(uuid) >= WM_UUID_SIZE)
        return "invalid_uuid";
    for (s = wm.streams; s; s = s->next)
        if (!strcmp(uuid, s->uuid))
            return "leg_busy";
    if (!(fs = switch_core_session_locate(uuid)))
        return "no_such_leg";
    ch = switch_core_session_get_channel(fs);
    if (!switch_channel_up(ch) || !switch_channel_media_ready(ch) ||
        switch_channel_test_flag(ch, CF_PROXY_MEDIA) ||
        switch_true(switch_channel_get_variable(ch, "bypass_media"))) {
        switch_core_session_rwunlock(fs);
        return "media_not_ready";
    }
    if (switch_core_session_get_read_impl(fs, &impl) != SWITCH_STATUS_SUCCESS) {
        switch_core_session_rwunlock(fs);
        return "media_not_ready";
    }
    s = calloc(1, sizeof(*s));
    if (!s) {
        switch_core_session_rwunlock(fs);
        return "out_of_memory";
    }
    snprintf(s->uuid, sizeof(s->uuid), "%s", uuid);
    err = resolve(s, ch, argc, argv, req);
    if (!err)
        err = set_media_format(s, &impl, required_queue_bytes);
    if (err) {
        stream_free(s);
        switch_core_session_rwunlock(fs);
        return err;
    }
    s->audio = malloc((size_t)s->cfg.queue_size);
    s->server = conn != NULL;
    s->conn = conn;
    if (!s->audio) {
        stream_free(s);
        switch_core_session_rwunlock(fs);
        return "out_of_memory";
    }
    s->active = 1;
    s->since = switch_micro_time_now();
    s->reason = "call_ended";
    switch (s->capture) {
    case WM_READ:
        flags |= SMBF_READ_STREAM;
        break;
    case WM_WRITE:
        flags |= SMBF_WRITE_STREAM;
        break;
    case WM_MIXED:
        flags |= SMBF_READ_STREAM | SMBF_WRITE_STREAM;
        break;
    case WM_STEREO:
        flags |= SMBF_READ_STREAM | SMBF_WRITE_STREAM | SMBF_STEREO;
        break;
    }
    if (switch_core_media_bug_add(fs, "ws_media", NULL, capture_cb, s, 0, flags, &bug) !=
        SWITCH_STATUS_SUCCESS) {
        stream_free(s);
        switch_core_session_rwunlock(fs);
        return "attach_failed";
    }
    s->next = wm.streams;
    wm.streams = s;
    *out = s;
    wm_event(s, "ws_media::start", NULL);
    switch_core_session_rwunlock(fs);
    return NULL;
}
int wm_stop(wm_stream *s, const char *reason)
{
    switch_core_session_t *fs;
    int active = end_capture(s, reason);
    /* Registry and remove operations are serialized on the service thread.
     * remove_all_function locates bugs under FS's lock, not via a stale bug pointer.
     * If locate fails during hangup, CLOSE will retire the stream shortly. */
    if ((fs = switch_core_session_locate(s->uuid))) {
        switch_core_media_bug_remove_all_function(fs, "ws_media");
        switch_core_session_rwunlock(fs);
    }
    return active;
}
int wm_stream_closed(wm_stream *s)
{
    int n;
    pthread_mutex_lock(&wm.lock);
    n = s->closed;
    pthread_mutex_unlock(&wm.lock);
    return n;
}
void wm_stream_clear(wm_stream *s)
{
    pthread_mutex_lock(&wm.lock);
    s->used = 0;
    pthread_mutex_unlock(&wm.lock);
}
void wm_connected(wm_stream *s, int n)
{
    pthread_mutex_lock(&wm.lock);
    s->connected = n;
    if (!n)
        s->used = 0;
    pthread_mutex_unlock(&wm.lock);
}
size_t wm_audio_take(wm_stream *s, unsigned char *out, size_t cap)
{
    size_t len;
    pthread_mutex_lock(&wm.lock);
    len = s->active && s->connected ? s->used : 0;
    if (len > cap)
        len = cap;
    len -= len % ((size_t)s->channels * 2);
    memcpy(out, s->audio, len);
    memmove(s->audio, s->audio + len, s->used - len);
    s->used -= len;
    pthread_mutex_unlock(&wm.lock);
    return len;
}
void wm_sent(wm_stream *s, size_t len, int media)
{
    pthread_mutex_lock(&wm.lock);
    s->bytes_sent += len;
    if (media)
        s->frames_sent++;
    pthread_mutex_unlock(&wm.lock);
}
void wm_collect(void)
{
    wm_stream **p = &wm.streams;
    while (*p) {
        wm_stream *s = *p;
        if (!wm_stream_closed(s) || s->conn) {
            p = &s->next;
            continue;
        }
        if (!s->stop_announced)
            wm_event(s, "ws_media::stop", NULL);
        *p = s->next;
        stream_free(s);
    }
}
cJSON *wm_stream_stats(wm_stream *s)
{
    cJSON *j = cJSON_CreateObject();
    cJSON_AddStringToObject(j, "uuid", s->uuid);
    cJSON_AddStringToObject(j, "call_id", s->call_id);
    cJSON_AddStringToObject(j, "role", s->role);
    cJSON_AddStringToObject(j, "capture", wm_capture_name(s->capture));
    cJSON_AddStringToObject(j, "transport", s->server ? "server" : "client");
    pthread_mutex_lock(&wm.lock);
    cJSON_AddStringToObject(j, "state",
                            !s->active     ? "closing"
                            : s->connected ? "connected"
                            : s->server    ? "starting"
                            : s->bypass    ? "bypass"
                                           : "reconnecting");
    cJSON_AddNumberToObject(j, "frames_sent", (double)s->frames_sent);
    cJSON_AddNumberToObject(j, "frames_dropped", (double)s->frames_dropped);
    cJSON_AddNumberToObject(j, "bytes_sent", (double)s->bytes_sent);
    cJSON_AddNumberToObject(j, "queued_bytes", (double)s->used);
    pthread_mutex_unlock(&wm.lock);
    cJSON_AddNumberToObject(j, "max_queue_size", s->cfg.queue_size);
    cJSON_AddNumberToObject(j, "retry_count", s->retries);
    cJSON_AddNumberToObject(j, "uptime_sec", (double)((switch_micro_time_now() - s->since) / 1000000));
    return j;
}
static cJSON *base_event(wm_stream *s, const char *event, const char *id)
{
    cJSON *j = cJSON_CreateObject();
    cJSON_AddStringToObject(j, "event", event);
    cJSON_AddStringToObject(j, "version", "1");
    cJSON_AddStringToObject(j, "call_id", s->call_id);
    cJSON_AddStringToObject(j, "leg_uuid", s->uuid);
    if (id && *id)
        cJSON_AddStringToObject(j, "id", id);
    return j;
}
char *wm_start_json(wm_stream *s, const char *id)
{
    cJSON *j = base_event(s, "start", id), *f = cJSON_CreateObject(), *cap = cJSON_CreateObject(),
          *tracks = cJSON_CreateArray();
    char *out;
    int i;
    cJSON_AddStringToObject(j, "attach_mode", "tap");
    cJSON_AddItemToObject(j, "media_format", f);
    cJSON_AddStringToObject(f, "encoding", "L16");
    cJSON_AddNumberToObject(f, "sample_rate", s->rate);
    cJSON_AddNumberToObject(f, "channels", s->channels);
    cJSON_AddNumberToObject(f, "ptime", s->ptime);
    cJSON_AddItemToObject(j, "capture", cap);
    cJSON_AddStringToObject(cap, "mode", wm_capture_name(s->capture));
    cJSON_AddItemToObject(cap, "tracks", tracks);
    for (i = 0; i < s->channels; i++) {
        cJSON *t = cJSON_CreateObject();
        const char *source = s->capture == WM_STEREO ? (i ? "write" : "read") : wm_capture_name(s->capture);
        cJSON_AddNumberToObject(t, "ch", i);
        cJSON_AddStringToObject(t, "source", source);
        cJSON_AddStringToObject(t, "role",
                                !strcmp(source, "read")    ? s->role
                                : !strcmp(source, "write") ? "peer"
                                                           : "mixed");
        cJSON_AddItemToArray(tracks, t);
    }
    cJSON_AddItemToObject(j, "custom", cJSON_Parse(s->meta));
    out = cJSON_PrintUnformatted(j);
    cJSON_Delete(j);
    return out;
}
char *wm_stop_json(wm_stream *s, const char *id)
{
    cJSON *j = base_event(s, "stop", id);
    char *out;
    cJSON_AddStringToObject(j, "reason", s->reason);
    out = cJSON_PrintUnformatted(j);
    cJSON_Delete(j);
    return out;
}

/* SPDX-License-Identifier: MPL-1.1 */
#ifndef WS_MEDIA_H
#define WS_MEDIA_H
#include <switch.h>
#include <switch_json.h>
#include <libwebsockets.h>
#include <pthread.h>
#include <stdint.h>
#include <stdatomic.h>

#if defined(__GNUC__)
#pragma GCC visibility push(hidden)
#endif

#define WM_PROTOCOL "ws-media-v1"
#define WM_CONTROL_LIMIT 8192
#define WM_REPLY_LIMIT 16
#define WM_UUID_SIZE 64

typedef enum { WM_READ, WM_WRITE, WM_MIXED, WM_STEREO } wm_capture;
typedef struct {
    char host[256], path[1024], auth_user[128], auth_pass[128], query[512];
    int port, ssl, verify, queue_size, drop_threshold, reconnect_sec, retries, recovery_sec;
    int ws_port, wss_port, max_connections, handshake_sec, close_ms;
    char bind[128], server_path[256], token[256], cert[1024], key[1024];
} wm_config;
typedef struct wm_stream wm_stream;
typedef struct wm_conn wm_conn;
typedef struct wm_job wm_job;
struct wm_stream {
    wm_stream *next;
    wm_conn *conn;
    wm_config cfg;
    char uuid[WM_UUID_SIZE];
    char *call_id, *role, *meta;
    wm_capture capture;
    int channels, rate, ptime;
    uint32_t packet_samples;
    /* Only callback and network thread share these fields, under wm.lock. */
    int active, closed, connected;
    const char *reason;
    unsigned char *audio;
    size_t used;
    lws_dll2_t audio_ready;
    uint64_t frames_sent, frames_dropped, bytes_sent;
    switch_time_t since;
    /* All remaining fields belong to the service thread. No session-pool pointers. */
    int server, retries, attempted, bypass, stop_announced;
    switch_time_t retry_at;
};
struct wm_conn {
    wm_conn *next;
    struct lws *wsi;
    wm_stream *stream;
    uint64_t id, bytes_sent, frames_sent;
    int server, established, closing, peer_closed, start_pending, stop_pending, dead;
    switch_time_t close_at, since;
    char peer[128], request_id[129], stop_id[129];
    char rx[WM_CONTROL_LIMIT + 1];
    size_t rx_len;
    char *replies[WM_REPLY_LIMIT];
    unsigned reply_head, reply_count;
};
struct wm_job {
    wm_job *next;
    char *cmd, *result;
    int connection_api, done;
    pthread_cond_t ready;
};
typedef struct {
    wm_config cfg;
    pthread_mutex_t lock;
    pthread_t thread;
    int accepting;
    atomic_int shutdown;
    struct lws_context *context;
    struct lws_vhost *client_vhost;
    wm_stream *streams;
    wm_conn *connections;
    wm_job *jobs_head, *jobs_tail;
    lws_dll2_owner_t audio_ready;
    uint64_t next_connection;
    lws_sorted_usec_list_t tick;
    switch_time_t shutdown_at;
} wm_runtime;
extern wm_runtime wm;

const char *wm_capture_name(wm_capture c);
void wm_event(wm_stream *s, const char *name, const char *error);
cJSON *wm_stream_stats(wm_stream *s);
char *wm_start_json(wm_stream *s, const char *id);
char *wm_stop_json(wm_stream *s, const char *id);
const char *wm_attach(const char *uuid, int argc, char **argv, const cJSON *request, wm_conn *conn,
                      wm_stream **out, size_t *required_queue_bytes);
int wm_stop(wm_stream *s, const char *reason);
void wm_collect(void);
void wm_stream_clear(wm_stream *s);
int wm_stream_closed(wm_stream *s);
void wm_connected(wm_stream *s, int connected);
size_t wm_audio_take(wm_stream *s, unsigned char *out, size_t cap);
void wm_sent(wm_stream *s, size_t len, int media);
int wm_transport_start(void);
void wm_transport_stop(void);
char *wm_submit(const char *cmd, int connection_api);
char *wm_execute(const char *cmd, int connection_api);
void wm_close_conn(wm_conn *c);
#if defined(__GNUC__)
#pragma GCC visibility pop
#endif
#endif

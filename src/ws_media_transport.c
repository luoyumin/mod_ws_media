/* SPDX-License-Identifier: MPL-1.1
 * All lws objects, registries, retries and FS attach/remove operations belong
 * to this one service thread. Other threads only enqueue jobs or captured PCM.
 */
#include "ws_media.h"
#include <openssl/crypto.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <stddef.h>

static int callback(struct lws *, enum lws_callback_reasons, void *, void *, size_t);
static const struct lws_protocols protocols[] = {{WM_PROTOCOL, callback, 0, WM_CONTROL_LIMIT, 0, NULL, 0},
                                                 {NULL, NULL, 0, 0, 0, NULL, 0}};
static const lws_retry_bo_t idle_policy = {.secs_since_valid_ping = 30, .secs_since_valid_hangup = 60};
static void reply(wm_conn *c, cJSON *j)
{
    char *text = cJSON_PrintUnformatted(j);
    cJSON_Delete(j);
    if (!text || c->reply_count == WM_REPLY_LIMIT) {
        free(text);
        wm_close_conn(c);
        return;
    }
    c->replies[(c->reply_head + c->reply_count) % WM_REPLY_LIMIT] = text;
    c->reply_count++;
    lws_callback_on_writable(c->wsi);
}
static cJSON *control_error(const char *id, const char *code)
{
    cJSON *j = cJSON_CreateObject();
    cJSON_AddStringToObject(j, "event", "error");
    cJSON_AddStringToObject(j, "version", "1");
    if (id)
        cJSON_AddStringToObject(j, "id", id);
    cJSON_AddStringToObject(j, "code", code);
    return j;
}
static const char *json_string(cJSON *j, const char *key)
{
    cJSON *v = cJSON_GetObjectItemCaseSensitive(j, key);
    return cJSON_IsString(v) ? v->valuestring : NULL;
}
static int string_has_nul_escape(const char *s)
{
    /* Skip escaped backslashes: a literal "\\\\u0000" must not be rejected. */
    while (*s) {
        if (*s++ != '\\')
            continue;
        if (!strncmp(s, "u0000", 5))
            return 1;
        if (*s)
            s++;
    }
    return 0;
}
static void control(wm_conn *c)
{
    cJSON *j = NULL;
    const char *op, *id, *uuid, *err;
    wm_stream *s;
    if (!string_has_nul_escape(c->rx))
        j = cJSON_ParseWithOpts(c->rx, NULL, 1);
    if (!cJSON_IsObject(j)) {
        cJSON_Delete(j);
        reply(c, control_error(NULL, "invalid_json"));
        return;
    }
    op = json_string(j, "action");
    id = json_string(j, "id");
    uuid = json_string(j, "leg_uuid");
    if (!id || !*id || strlen(id) > 128 || !op) {
        reply(c, control_error(NULL, "invalid_request"));
        goto done;
    }
    if (!strcmp(op, "start")) {
        if (c->stream || c->stop_pending || c->closing) {
            reply(c, control_error(id, "connection_busy"));
            goto done;
        }
        size_t required_queue_bytes;
        err = wm_attach(uuid, 0, NULL, j, c, &s, &required_queue_bytes);
        if (err) {
            cJSON *error = control_error(id, err);
            if (required_queue_bytes)
                cJSON_AddNumberToObject(error, "required_queue_bytes", (double)required_queue_bytes);
            reply(c, error);
            goto done;
        }
        c->stream = s;
        c->start_pending = 1;
        snprintf(c->request_id, sizeof(c->request_id), "%s", id);
        lws_callback_on_writable(c->wsi);
    } else if (!strcmp(op, "stop") || !strcmp(op, "stats")) {
        if (!c->stream || !uuid || strcmp(uuid, c->stream->uuid)) {
            reply(c, control_error(id, "not_bound"));
            goto done;
        }
        if (!strcmp(op, "stop")) {
            if (c->stop_id[0] || !wm_stop(c->stream, "requested")) {
                reply(c, control_error(id, "stream_closing"));
                goto done;
            }
            snprintf(c->stop_id, sizeof(c->stop_id), "%s", id);
        } else {
            cJSON *r = wm_stream_stats(c->stream);
            cJSON_AddStringToObject(r, "event", "stats");
            cJSON_AddStringToObject(r, "version", "1");
            cJSON_AddStringToObject(r, "id", id);
            reply(c, r);
        }
    } else
        reply(c, control_error(id, "unknown_action"));
done:
    cJSON_Delete(j);
}
void wm_close_conn(wm_conn *c)
{
    if (c->closing)
        return;
    c->closing = 1;
    c->close_at = switch_micro_time_now() + (switch_time_t)wm.cfg.close_ms * 1000;
    if (c->stream)
        wm_stop(c->stream, "connection_closed");
    if (c->wsi)
        lws_callback_on_writable(c->wsi);
}
static void connection_lost(wm_conn *c)
{
    wm_stream *s;
    if (!c || c->dead)
        return;
    c->dead = 1;
    c->wsi = NULL;
    s = c->stream;
    if (!s)
        return;
    wm_connected(s, 0);
    s->conn = NULL;
    c->stream = NULL;
    wm_event(s, "ws_media::disconnected", NULL);
    if (s->server)
        wm_stop(s, "connection_closed");
    else {
        switch_time_t now = switch_micro_time_now();
        if (c->peer_closed) {
            s->bypass = 1;
            s->retries = 0;
            s->retry_at =
                s->cfg.recovery_sec ? now + (switch_time_t)s->cfg.recovery_sec * 1000000 : INT64_MAX;
        } else
            s->retry_at = now + (switch_time_t)s->cfg.reconnect_sec * 1000000;
    }
}
static int send_message(wm_conn *c, const void *p, size_t len, int binary)
{
    unsigned char *buf = malloc(LWS_PRE + len);
    int n;
    if (!buf)
        return -1;
    memcpy(buf + LWS_PRE, p, len);
    n = lws_write(c->wsi, buf + LWS_PRE, len, binary ? LWS_WRITE_BINARY : LWS_WRITE_TEXT);
    free(buf);
    if (n < 0 || (size_t)n < len)
        return -1;
    c->bytes_sent += len;
    if (binary)
        c->frames_sent++;
    if (c->stream)
        wm_sent(c->stream, len, binary);
    return 0;
}
static int writable(wm_conn *c)
{
    wm_stream *s = c->stream;
    char *msg;
    int n;
    /* One lws_write per WRITEABLE callback. Control replies are bounded. */
    if (c->reply_count) {
        msg = c->replies[c->reply_head];
        c->replies[c->reply_head] = NULL;
        c->reply_head = (c->reply_head + 1) % WM_REPLY_LIMIT;
        c->reply_count--;
        n = send_message(c, msg, strlen(msg), 0);
        free(msg);
        lws_callback_on_writable(c->wsi);
        return n;
    }
    if (s && c->start_pending) {
        msg = wm_start_json(s, c->server ? c->request_id : NULL);
        if (!msg)
            return -1;
        n = send_message(c, msg, strlen(msg), 0);
        free(msg);
        if (n)
            return -1;
        c->start_pending = 0;
        if (!wm_stream_closed(s))
            wm_connected(s, 1);
        wm_event(s, "ws_media::connected", NULL);
        lws_callback_on_writable(c->wsi);
        return 0;
    }
    if (s && c->stop_pending) {
        msg = wm_stop_json(s, c->server ? c->stop_id : NULL);
        if (!msg)
            return -1;
        n = send_message(c, msg, strlen(msg), 0);
        free(msg);
        if (n)
            return -1;
        wm_event(s, "ws_media::stop", NULL);
        s->stop_announced = 1;
        if (c->server) {
            s->conn = NULL;
            c->stream = NULL;
        }
        c->stop_pending = 0;
        c->request_id[0] = c->stop_id[0] = 0;
        if (!c->server)
            c->closing = 1;
        else if (!c->closing)
            c->close_at = 0;
        lws_callback_on_writable(c->wsi);
        return 0;
    }
    if (c->closing && (!s || s->stop_announced)) {
        lws_close_reason(c->wsi, LWS_CLOSE_STATUS_NORMAL, (unsigned char *)"closed", 6);
        return -1;
    }
    if (s && !c->closing) {
        unsigned char pcm[16384];
        size_t len = wm_audio_take(s, pcm, sizeof(pcm));
        if (len) {
            n = send_message(c, pcm, len, 1);
            if (!n && len == sizeof(pcm))
                lws_callback_on_writable(c->wsi);
            return n;
        }
    }
    return 0;
}
/* Only the service thread follows stream->conn or requests socket writes. */
static void request_audio_writes(void)
{
    for (;;) {
        pthread_mutex_lock(&wm.lock);
        lws_dll2_t *entry = wm.audio_ready.head;
        if (entry)
            lws_dll2_remove(entry);
        pthread_mutex_unlock(&wm.lock);
        if (!entry)
            return;
        wm_stream *s = lws_container_of(entry, wm_stream, audio_ready);
        wm_conn *c = s->conn;
        if (c && c->wsi && !c->closing)
            lws_callback_on_writable(c->wsi);
    }
}
static int reject(struct lws *wsi, unsigned status)
{
    lws_return_http_status(wsi, status, NULL);
    return 1;
}
static int callback(struct lws *wsi, enum lws_callback_reasons reason, void *user, void *in, size_t len)
{
    wm_conn *c = wsi ? lws_get_opaque_user_data(wsi) : NULL;
    (void)user;
    switch (reason) {
    case LWS_CALLBACK_EVENT_WAIT_CANCELLED:
        request_audio_writes();
        break;
    case LWS_CALLBACK_HTTP_CONFIRM_UPGRADE: {
        char sub[128];
        /* Check before lws selects a protocol so unknown offers also get HTTP 400. */
        if (lws_hdr_copy(wsi, sub, sizeof(sub), WSI_TOKEN_PROTOCOL) <= 0 || strcmp(sub, WM_PROTOCOL))
            return reject(wsi, 400);
        break;
    }
    case LWS_CALLBACK_FILTER_PROTOCOL_CONNECTION: {
        char path[512], auth[512], expected[512];
        wm_conn *it;
        int count = 0;
        if (wm.shutdown)
            return reject(wsi, 503);
        if (lws_hdr_copy(wsi, path, sizeof(path), WSI_TOKEN_GET_URI) <= 0 || strcmp(path, wm.cfg.server_path))
            return reject(wsi, 404);
        snprintf(expected, sizeof(expected), "Bearer %s", wm.cfg.token);
        if (lws_hdr_copy(wsi, auth, sizeof(auth), WSI_TOKEN_HTTP_AUTHORIZATION) != (int)strlen(expected) ||
            CRYPTO_memcmp(auth, expected, strlen(expected)))
            return reject(wsi, 401);
        for (it = wm.connections; it; it = it->next)
            if (it->server && !it->dead)
                count++;
        if (count >= wm.cfg.max_connections)
            return reject(wsi, 503);
        c = calloc(1, sizeof(*c));
        if (!c)
            return reject(wsi, 503);
        c->server = 1;
        c->wsi = wsi;
        c->id = ++wm.next_connection;
        c->since = switch_micro_time_now();
        lws_get_peer_simple(wsi, c->peer, sizeof(c->peer));
        c->next = wm.connections;
        wm.connections = c;
        lws_set_opaque_user_data(wsi, c);
        break;
    }
    case LWS_CALLBACK_ESTABLISHED: {
        cJSON *j;
        if (!c)
            return -1;
        c->established = 1;
        j = cJSON_CreateObject();
        char id[32];
        snprintf(id, sizeof(id), "%llu", (unsigned long long)c->id);
        cJSON_AddStringToObject(j, "event", "ready");
        cJSON_AddStringToObject(j, "version", "1");
        cJSON_AddStringToObject(j, "connection_id", id);
        reply(c, j);
        break;
    }
    case LWS_CALLBACK_CLIENT_ESTABLISHED:
        if (!c || !c->stream)
            return -1;
        c->established = 1;
        c->start_pending = 1;
        c->stream->retries = 0;
        c->stream->bypass = 0;
        lws_callback_on_writable(wsi);
        break;
    case LWS_CALLBACK_CLIENT_APPEND_HANDSHAKE_HEADER:
        if (c && c->stream && c->stream->cfg.auth_user[0]) {
            char plain[300], encoded[420], auth[440];
            unsigned char **p = in, *end = *p + len;
            snprintf(plain, sizeof(plain), "%s:%s", c->stream->cfg.auth_user, c->stream->cfg.auth_pass);
            lws_b64_encode_string(plain, (int)strlen(plain), encoded, sizeof(encoded));
            snprintf(auth, sizeof(auth), "Basic %s", encoded);
            if (lws_add_http_header_by_token(wsi, WSI_TOKEN_HTTP_AUTHORIZATION, (unsigned char *)auth,
                                             (int)strlen(auth), p, end))
                return -1;
        }
        break;
    case LWS_CALLBACK_RECEIVE:
        if (!c || !c->server || c->closing)
            return -1;
        if (lws_frame_is_binary(wsi)) {
            lws_close_reason(wsi, LWS_CLOSE_STATUS_UNACCEPTABLE_OPCODE, NULL, 0);
            return -1;
        }
        if (len > WM_CONTROL_LIMIT - c->rx_len || memchr(in, 0, len)) {
            lws_close_reason(wsi, LWS_CLOSE_STATUS_MESSAGE_TOO_LARGE, NULL, 0);
            return -1;
        }
        memcpy(c->rx + c->rx_len, in, len);
        c->rx_len += len;
        if (lws_is_final_fragment(wsi) && !lws_remaining_packet_payload(wsi)) {
            c->rx[c->rx_len] = 0;
            control(c);
            c->rx_len = 0;
        }
        break;
    case LWS_CALLBACK_CLIENT_RECEIVE: /* Legacy tap: application data is ignored. */
        break;
    case LWS_CALLBACK_SERVER_WRITEABLE:
    case LWS_CALLBACK_CLIENT_WRITEABLE:
        if (c)
            return writable(c);
        break;
    case LWS_CALLBACK_WS_PEER_INITIATED_CLOSE:
        if (c)
            c->peer_closed = 1;
        break;
    case LWS_CALLBACK_CLIENT_CONNECTION_ERROR:
    case LWS_CALLBACK_CLIENT_CLOSED:
    case LWS_CALLBACK_CLOSED:
    case LWS_CALLBACK_WSI_DESTROY:
        if (c) {
            connection_lost(c);
            lws_set_opaque_user_data(wsi, NULL);
        }
        break;
    case LWS_CALLBACK_HTTP:
        return reject(wsi, 404);
    default:
        break;
    }
    return 0;
}
static void client_connect(wm_stream *s)
{
    struct lws_client_connect_info i;
    wm_conn *c;
    char path[1600], host[300];
    c = calloc(1, sizeof(*c));
    if (!c) {
        s->retry_at = switch_micro_time_now() + 1000000;
        return;
    }
    c->stream = s;
    c->id = ++wm.next_connection;
    c->since = switch_micro_time_now();
    snprintf(c->peer, sizeof(c->peer), "%.110s:%d", s->cfg.host, s->cfg.port);
    c->next = wm.connections;
    wm.connections = c;
    s->conn = c;
    memset(&i, 0, sizeof(i));
    snprintf(path, sizeof(path), "%s%s%s", s->cfg.path,
             s->cfg.query[0] ? (strchr(s->cfg.path, '?') ? "&" : "?") : "", s->cfg.query);
    snprintf(host, sizeof(host), strchr(s->cfg.host, ':') ? "[%s]:%d" : "%s:%d", s->cfg.host, s->cfg.port);
    i.context = wm.context;
    i.vhost = wm.client_vhost;
    i.address = s->cfg.host;
    i.port = s->cfg.port;
    i.path = path;
    i.host = host;
    i.origin = host;
    i.local_protocol_name = WM_PROTOCOL; /* no new wire subprotocol for legacy peers */
    i.opaque_user_data = c;
    i.pwsi = &c->wsi;
    if (s->cfg.ssl) {
        i.ssl_connection = LCCSCF_USE_SSL;
        if (!s->cfg.verify)
            i.ssl_connection |= LCCSCF_ALLOW_SELFSIGNED | LCCSCF_SKIP_SERVER_CERT_HOSTNAME_CHECK |
                                LCCSCF_ALLOW_EXPIRED | LCCSCF_ALLOW_INSECURE;
    }
    if (!lws_client_connect_via_info(&i))
        connection_lost(c);
}
static void tick(lws_sorted_usec_list_t *sul)
{
    wm_stream *s;
    wm_conn *c;
    wm_conn **cp;
    wm_job *job;
    switch_time_t now = switch_micro_time_now();
    (void)sul;
    for (;;) {
        pthread_mutex_lock(&wm.lock);
        job = wm.jobs_head;
        if (job) {
            wm.jobs_head = job->next;
            if (!wm.jobs_head)
                wm.jobs_tail = NULL;
        }
        pthread_mutex_unlock(&wm.lock);
        if (!job)
            break;
        job->result =
            wm.shutdown ? strdup("-ERR shutting_down\n") : wm_execute(job->cmd, job->connection_api);
        pthread_mutex_lock(&wm.lock);
        job->done = 1;
        pthread_cond_signal(&job->ready);
        pthread_mutex_unlock(&wm.lock);
    }
    if (wm.shutdown && !wm.shutdown_at) {
        wm.shutdown_at = now;
        for (s = wm.streams; s; s = s->next)
            wm_stop(s, "module_shutdown");
        for (c = wm.connections; c; c = c->next)
            if (!c->dead)
                wm_close_conn(c);
    }
    for (s = wm.streams; s; s = s->next) {
        if (wm_stream_closed(s)) {
            if (s->conn && !s->conn->stop_pending && !s->stop_announced) {
                c = s->conn;
                c->stop_pending = 1;
                if (!c->close_at)
                    c->close_at = now + (switch_time_t)wm.cfg.close_ms * 1000;
            }
            continue;
        }
        if (!s->server && !s->conn && !wm.shutdown && now >= s->retry_at) {
            if (s->bypass) {
                s->bypass = 0;
                s->retries = 0;
                s->attempted = 0;
            }
            if (s->attempted && s->retries >= s->cfg.retries) {
                s->bypass = 1;
                s->retry_at =
                    s->cfg.recovery_sec ? now + (switch_time_t)s->cfg.recovery_sec * 1000000 : INT64_MAX;
                wm_event(s, "ws_media::error", "max retries, bypass");
                continue;
            }
            if (s->attempted)
                s->retries++;
            s->attempted = 1;
            client_connect(s);
        }
    }
    for (c = wm.connections; c; c = c->next) {
        if (c->dead || !c->wsi)
            continue;
        if (c->close_at && now >= c->close_at) {
            lws_set_timeout(c->wsi, PENDING_TIMEOUT_USER_OK, LWS_TO_KILL_ASYNC);
            continue;
        }
        if (c->established && (c->stop_pending || c->start_pending || c->reply_count || c->closing))
            lws_callback_on_writable(c->wsi);
    }
    cp = &wm.connections;
    while (*cp) {
        c = *cp;
        if (!c->dead) {
            cp = &c->next;
            continue;
        }
        *cp = c->next;
        for (unsigned n = 0; n < WM_REPLY_LIMIT; n++)
            free(c->replies[n]);
        free(c);
    }
    wm_collect();
    lws_sul_schedule(wm.context, 0, &wm.tick, tick, 10000);
}
static void *service(void *unused)
{
    (void)unused;
    lws_sul_schedule(wm.context, 0, &wm.tick, tick, 1);
    for (;;) {
        lws_service(wm.context, 0);
        if (wm.shutdown && !wm.streams && !wm.connections)
            break;
    }
    lws_sul_cancel(&wm.tick);
    lws_context_destroy(wm.context);
    wm.context = NULL;
    return NULL;
}
int wm_transport_start(void)
{
    struct lws_context_creation_info i;
    memset(&i, 0, sizeof(i));
    i.options = LWS_SERVER_OPTION_DO_SSL_GLOBAL_INIT | LWS_SERVER_OPTION_EXPLICIT_VHOSTS;
    i.fd_limit_per_thread = (unsigned)wm.cfg.max_connections * 2 + 32;
    i.max_http_header_data = WM_CONTROL_LIMIT;
    i.max_http_header_pool = (unsigned short)(wm.cfg.max_connections < 64 ? wm.cfg.max_connections : 64);
    i.timeout_secs = wm.cfg.handshake_sec;
    i.connect_timeout_secs = wm.cfg.reconnect_sec;
    i.timeout_secs_ah_idle = wm.cfg.handshake_sec;
    i.retry_and_idle_policy = &idle_policy;
    wm.context = lws_create_context(&i);
    if (!wm.context)
        return -1;
    i.protocols = protocols;
    /* Keep legacy outbound connections direct. A NULL proxy address makes
     * lws import the process environment; port zero disables the proxy. */
    i.http_proxy_address = ":0";
#ifdef LWS_WITH_SOCKS5
    i.socks_proxy_address = ":0";
#endif
    i.port = CONTEXT_PORT_NO_LISTEN;
    i.vhost_name = "ws-media-client";
    wm.client_vhost = lws_create_vhost(wm.context, &i);
    if (!wm.client_vhost)
        goto fail;
    for (int tls = 0; tls < 2; tls++) {
        int port = tls ? wm.cfg.wss_port : wm.cfg.ws_port;
        if (!port)
            continue;
        i.port = port;
        i.iface = wm.cfg.bind;
        i.vhost_name = tls ? "ws-media-wss" : "ws-media-ws";
        i.ssl_cert_filepath = tls ? wm.cfg.cert : NULL;
        i.ssl_private_key_filepath = tls ? wm.cfg.key : NULL;
        if (!lws_create_vhost(wm.context, &i))
            goto fail;
    }
    wm.accepting = 1;
    if (pthread_create(&wm.thread, NULL, service, NULL))
        goto fail;
    return 0;
fail:
    wm.accepting = 0;
    lws_context_destroy(wm.context);
    wm.context = NULL;
    return -1;
}
void wm_transport_stop(void)
{
    pthread_mutex_lock(&wm.lock);
    wm.accepting = 0;
    wm.shutdown = 1;
    pthread_mutex_unlock(&wm.lock);
    pthread_join(wm.thread, NULL);
}
char *wm_submit(const char *cmd, int connection_api)
{
    wm_job j;
    memset(&j, 0, sizeof(j));
    j.cmd = strdup(cmd ? cmd : "");
    j.connection_api = connection_api;
    if (!j.cmd)
        return strdup("-ERR out_of_memory\n");
    pthread_cond_init(&j.ready, NULL);
    pthread_mutex_lock(&wm.lock);
    if (!wm.accepting) {
        pthread_mutex_unlock(&wm.lock);
        pthread_cond_destroy(&j.ready);
        free(j.cmd);
        return strdup("-ERR shutting_down\n");
    }
    if (wm.jobs_tail)
        wm.jobs_tail->next = &j;
    else
        wm.jobs_head = &j;
    wm.jobs_tail = &j;
    while (!j.done)
        pthread_cond_wait(&j.ready, &wm.lock);
    pthread_mutex_unlock(&wm.lock);
    pthread_cond_destroy(&j.ready);
    free(j.cmd);
    return j.result;
}

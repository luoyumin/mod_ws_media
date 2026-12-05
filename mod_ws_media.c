/* SPDX-License-Identifier: MPL-1.1
 * FreeSWITCH WebSocket media export: shared libwebsockets transport.
 * Copyright (C) 2024-2026
 * Original authors: LUOYUMIN <luoyumin@meiqia.com> and Claude (Anthropic).
 * See git history for subsequent contributions.
 */
#include "src/ws_media.h"
#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <limits.h>
#include <openssl/ssl.h>

SWITCH_MODULE_LOAD_FUNCTION(mod_ws_media_load);
SWITCH_MODULE_SHUTDOWN_FUNCTION(mod_ws_media_shutdown);
SWITCH_MODULE_DEFINITION(mod_ws_media, mod_ws_media_load, mod_ws_media_shutdown, NULL);
wm_runtime wm;

static char *format_error(const char *error)
{
    char buf[256];
    snprintf(buf, sizeof(buf), "-ERR %s\n", error);
    return strdup(buf);
}
static cJSON *connection_stats(wm_conn *c)
{
    cJSON *j = cJSON_CreateObject();
    char id[32];
    snprintf(id, sizeof(id), "%llu", (unsigned long long)c->id);
    cJSON_AddStringToObject(j, "connection_id", id);
    cJSON_AddStringToObject(j, "transport", c->server ? "server" : "client");
    cJSON_AddStringToObject(j, "peer", c->peer);
    cJSON_AddStringToObject(j, "state",
                            c->closing        ? "closing"
                            : !c->established ? "connecting"
                            : c->stop_pending ? "stopping"
                            : c->stream       ? "bound"
                                              : "idle");
    if (c->stream)
        cJSON_AddStringToObject(j, "leg_uuid", c->stream->uuid);
    cJSON_AddNumberToObject(j, "uptime_sec", (double)((switch_micro_time_now() - c->since) / 1000000));
    cJSON_AddNumberToObject(j, "bytes_sent", (double)c->bytes_sent);
    cJSON_AddNumberToObject(j, "frames_sent", (double)c->frames_sent);
    return j;
}
char *wm_execute(const char *cmd, int connection_api)
{
    char *copy = strdup(cmd), *argv[20] = {0}, *out = NULL;
    int argc;
    wm_stream *s;
    wm_conn *c;
    cJSON *j = NULL;
    if (!copy)
        return format_error("out_of_memory");
    argc = switch_separate_string(copy, ' ', argv, 20);
    if (connection_api) {
        if (argc == 1 && !strcmp(argv[0], "connections")) {
            j = cJSON_CreateArray();
            for (c = wm.connections; c; c = c->next)
                if (!c->dead)
                    cJSON_AddItemToArray(j, connection_stats(c));
        } else if (argc == 2 && (!strcmp(argv[0], "stats") || !strcmp(argv[0], "close"))) {
            char *end;
            unsigned long long id;
            errno = 0;
            id = strtoull(argv[1], &end, 10);
            if (errno || !*argv[1] || *end || argv[1][0] == '-') {
                out = format_error("invalid_connection_id");
                goto done;
            }
            for (c = wm.connections; c; c = c->next)
                if (!c->dead && c->id == id)
                    break;
            if (!c)
                out = format_error("no_such_connection");
            else if (!strcmp(argv[0], "close")) {
                wm_close_conn(c);
                out = strdup("+OK closing\n");
            } else
                j = connection_stats(c);
        } else
            out = strdup("-USAGE: ws_media connections | stats <connection_id> | close <connection_id>\n");
    } else {
        if (argc < 2) {
            out = strdup("-USAGE: uuid_ws_media <uuid> start [ws-url] [in=..] [role=..] [call_id=..] | stop "
                         "| stats\n");
            goto done;
        }
        for (s = wm.streams; s; s = s->next)
            if (!strcmp(s->uuid, argv[0]))
                break;
        if (!strcmp(argv[1], "start")) {
            size_t required_queue_bytes;
            const char *err = wm_attach(argv[0], argc - 2, argv + 2, NULL, NULL, &s, &required_queue_bytes);
            if (required_queue_bytes)
                out = switch_mprintf("-ERR %s required_queue_bytes=%lu\n", err,
                                     (unsigned long)required_queue_bytes);
            else
                out = err ? format_error(err) : strdup("+OK\n");
        } else if (!strcmp(argv[1], "stop") && argc == 2) {
            if (!s || wm_stream_closed(s))
                out = format_error("not_running");
            else {
                wm_stop(s, s->server ? "admin_stop" : "call_ended");
                out = strdup("+OK\n");
            }
        } else if (!strcmp(argv[1], "stats") && argc == 2) {
            if (!s)
                out = format_error("not_running");
            else {
                switch_stream_handle_t st = {0};
                cJSON *it;
                SWITCH_STANDARD_STREAM(st);
                j = wm_stream_stats(s);
                for (it = j->child; it; it = it->next) {
                    if (cJSON_IsString(it))
                        st.write_function(&st, "%-15s: %s\n", it->string, it->valuestring);
                    else if (cJSON_IsNumber(it))
                        st.write_function(&st, "%-15s: %.0f\n", it->string, it->valuedouble);
                }
                out = st.data;
                cJSON_Delete(j);
                j = NULL;
            }
        } else
            out = format_error("invalid_command");
    }
    if (j) {
        out = cJSON_PrintUnformatted(j);
        cJSON_Delete(j);
    }
done:
    free(copy);
    return out ? out : format_error("out_of_memory");
}
SWITCH_STANDARD_API(media_api)
{
    char *r = wm_submit(cmd, 0);
    if (r) {
        stream->write_function(stream, "%s", r);
        free(r);
    }
    return SWITCH_STATUS_SUCCESS;
}
SWITCH_STANDARD_API(connection_api)
{
    char *r = wm_submit(cmd, 1);
    if (r) {
        stream->write_function(stream, "%s\n", r);
        free(r);
    }
    return SWITCH_STATUS_SUCCESS;
}
SWITCH_STANDARD_APP(start_app)
{
    char *cmd = switch_mprintf("%s start %s", switch_core_session_get_uuid(session), data ? data : "");
    char *r = wm_submit(cmd, 0);
    if (r && strncmp(r, "+OK", 3))
        switch_log_printf(SWITCH_CHANNEL_SESSION_LOG(session), SWITCH_LOG_ERROR, "ws_media: %s", r);
    free(cmd);
    free(r);
}
SWITCH_STANDARD_APP(stop_app)
{
    char *cmd = switch_mprintf("%s stop", switch_core_session_get_uuid(session)), *r = wm_submit(cmd, 0);
    free(cmd);
    free(r);
}
static int integer(const char *v, int min, int max, int *out)
{
    char *end;
    long n;
    errno = 0;
    n = strtol(v, &end, 10);
    if (!*v || *end || errno || n < min || n > max)
        return -1;
    *out = (int)n;
    return 0;
}
static int text_setting(char *dst, size_t cap, const char *v)
{
    if (strlen(v) >= cap || strpbrk(v, "\r\n"))
        return -1;
    snprintf(dst, cap, "%s", v);
    return 0;
}
static int boolean_setting(const char *v, int *out)
{
    if (!strcasecmp(v, "true") || !strcasecmp(v, "yes") || !strcasecmp(v, "on") || !strcmp(v, "1")) {
        *out = 1;
        return 0;
    }
    if (!strcasecmp(v, "false") || !strcasecmp(v, "no") || !strcasecmp(v, "off") || !strcmp(v, "0")) {
        *out = 0;
        return 0;
    }
    return -1;
}
static int load_config(void)
{
    switch_xml_t xml, cfg, settings, p;
    int bad = 0;
    wm_config *c = &wm.cfg;
    strcpy(c->host, "localhost");
    c->port = 8080;
    strcpy(c->path, "/media");
    c->queue_size = 8192;
    c->drop_threshold = 4096;
    c->reconnect_sec = 5;
    c->retries = 3;
    c->recovery_sec = 30;
    strcpy(c->bind, "127.0.0.1");
    strcpy(c->server_path, "/media");
    c->max_connections = 256;
    c->handshake_sec = 5;
    c->close_ms = 1000;
    xml = switch_xml_open_cfg("ws_media.conf", &cfg, NULL);
    if (!xml)
        return 0; /* Original client defaults, no listener. */
    settings = switch_xml_child(cfg, "settings");
    for (p = settings ? switch_xml_child(settings, "param") : NULL; p; p = p->next) {
        const char *n = switch_xml_attr_soft(p, "name"), *v = switch_xml_attr_soft(p, "value");
        int rc = 0;
#define TEXT(name, field)                                                                                    \
    if (!strcmp(n, name))                                                                                    \
    rc = text_setting(c->field, sizeof(c->field), v)
#define INT(name, field, low, high)                                                                          \
    if (!strcmp(n, name))                                                                                    \
    rc = integer(v, low, high, &c->field)
        TEXT("ws-host", host);
        else TEXT("ws-path", path);
        else TEXT("ws-auth-user", auth_user);
        else TEXT("ws-auth-pass", auth_pass);
        else TEXT("ws-query-params", query);
        else INT("ws-port", port, 1, 65535);
        else if (!strcmp(n, "ws-ssl")) rc = boolean_setting(v, &c->ssl);
        else if (!strcmp(n, "ws-ssl-verify")) rc = boolean_setting(v, &c->verify);
        else INT("max-queue-size", queue_size, 1024, 16777216);
        else INT("drop-threshold", drop_threshold, 1, 16777215);
        else INT("reconnect-interval", reconnect_sec, 1, 3600);
        else INT("max-retry-count", retries, 1, 100000);
        else INT("bypass-recovery-interval", recovery_sec, 0, 86400);
        else TEXT("server-listen-ip", bind);
        else TEXT("server-path", server_path);
        else TEXT("server-auth-token", token);
        else TEXT("server-cert-file", cert);
        else TEXT("server-key-file", key);
        else INT("server-ws-port", ws_port, 0, 65535);
        else INT("server-wss-port", wss_port, 0, 65535);
        else INT("max-connections", max_connections, 1, 16384);
        else INT("handshake-timeout", handshake_sec, 1, 120);
        else INT("close-timeout-ms", close_ms, 100, 10000);
        else switch_log_printf(SWITCH_CHANNEL_LOG, SWITCH_LOG_WARNING, "ws_media: unknown setting %s\n", n);
#undef TEXT
#undef INT
        if (rc) {
            bad = 1;
            switch_log_printf(SWITCH_CHANNEL_LOG, SWITCH_LOG_ERROR, "ws_media: invalid setting %s\n", n);
        }
    }
    switch_xml_free(xml);
    if (c->drop_threshold >= c->queue_size || c->path[0] != '/' || c->server_path[0] != '/')
        bad = 1;
    if ((c->ws_port || c->wss_port) && (!c->token[0] || !c->bind[0]))
        bad = 1;
    if (c->wss_port && (!c->cert[0] || !c->key[0] || c->wss_port == c->ws_port))
        bad = 1;
    if (c->wss_port && !bad) {
        SSL_CTX *ctx = SSL_CTX_new(TLS_server_method());
        if (!ctx || SSL_CTX_use_certificate_chain_file(ctx, c->cert) != 1 ||
            SSL_CTX_use_PrivateKey_file(ctx, c->key, SSL_FILETYPE_PEM) != 1 ||
            SSL_CTX_check_private_key(ctx) != 1)
            bad = 1;
        if (ctx)
            SSL_CTX_free(ctx);
    }
    if (bad)
        switch_log_printf(SWITCH_CHANNEL_LOG, SWITCH_LOG_ERROR,
                          "ws_media: invalid config; listeners require authentication, WSS requires "
                          "certificate and key, queue threshold must be below limit\n");
    return bad ? -1 : 0;
}
SWITCH_MODULE_LOAD_FUNCTION(mod_ws_media_load)
{
    switch_api_interface_t *api_interface;
    switch_application_interface_t *app_interface;
    memset(&wm, 0, sizeof(wm));
    pthread_mutex_init(&wm.lock, NULL);
    if (load_config() || wm_transport_start()) {
        pthread_mutex_destroy(&wm.lock);
        return SWITCH_STATUS_FALSE;
    }
    *module_interface = switch_loadable_module_create_module_interface(pool, modname);
    SWITCH_ADD_API(api_interface, "uuid_ws_media", "WebSocket media tap", media_api,
                   "<uuid> start [ws-url] [in=..] [role=..] [call_id=..] | stop | stats");
    SWITCH_ADD_API(api_interface, "ws_media", "WebSocket connections", connection_api,
                   "connections | stats <connection_id> | close <connection_id>");
    SWITCH_ADD_APP(app_interface, "ws_media_start", "Start WebSocket media tap", "Start WebSocket media tap",
                   start_app, "[ws-url] [in=..] [role=..] [call_id=..]", SAF_NONE);
    SWITCH_ADD_APP(app_interface, "ws_media_stop", "Stop WebSocket media tap", "Stop WebSocket media tap",
                   stop_app, "", SAF_NONE);
    switch_console_set_complete("add uuid_ws_media ::console::list_uuid start");
    switch_console_set_complete("add uuid_ws_media ::console::list_uuid start in=read");
    switch_console_set_complete("add uuid_ws_media ::console::list_uuid start in=write");
    switch_console_set_complete("add uuid_ws_media ::console::list_uuid start in=mixed");
    switch_console_set_complete("add uuid_ws_media ::console::list_uuid start in=stereo");
    switch_console_set_complete("add uuid_ws_media ::console::list_uuid stop");
    switch_console_set_complete("add uuid_ws_media ::console::list_uuid stats");
    switch_console_set_complete("add ws_media connections");
    switch_log_printf(SWITCH_CHANNEL_LOG, SWITCH_LOG_NOTICE, "mod_ws_media loaded (libwebsockets %s)\n",
                      lws_get_library_version());
    return SWITCH_STATUS_SUCCESS;
}
SWITCH_MODULE_SHUTDOWN_FUNCTION(mod_ws_media_shutdown)
{
    switch_console_set_complete("del uuid_ws_media");
    switch_console_set_complete("del ws_media");
    wm_transport_stop();
    pthread_mutex_destroy(&wm.lock);
    return SWITCH_STATUS_SUCCESS;
}

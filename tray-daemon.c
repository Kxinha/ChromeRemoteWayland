#define _GNU_SOURCE
/* ChromeRemoteWayland Ultra-Light Native System Tray Daemon (MIT License).
 *
 * Pure C + GLib/GIO + libsystemd:
 *  - ZERO resident Python, ZERO resident Qt6, ZERO polling loops.
 *  - Speaks org.kde.StatusNotifierItem + com.canonical.dbusmenu directly over D-Bus
 *    (works natively on KDE Plasma Wayland and GNOME Wayland with AppIndicator).
 *  - Event-driven via systemd D-Bus PropertiesChanged, GFileMonitor (inotify),
 *    and active user sd_journal fd watching (~2-5 MiB RAM, ~0.00% idle CPU).
 *  - Spawns Python/Qt6 windows/dialogs strictly on-demand when clicked.
 */
#include <gio/gio.h>
#include <glib-unix.h>
#include <systemd/sd-journal.h>

#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define APP_VERSION "2.3.2"
#define HOST_UNIT "app-local.crd.WaylandMonitor.service"
#define WATCHDOG_UNIT "crd-wayland-watchdog.service"
#define WATCHDOG_TIMER "crd-wayland-watchdog.timer"
#define TRAY_UNIT "crd-wayland-tray.service"
#define HOST_BINARY "/opt/google/chrome-remote-desktop/chrome-remote-desktop-host"
#define START_HOST_BINARY "/opt/google/chrome-remote-desktop/start-host"
#define ACCESS_URL "https://remotedesktop.google.com/access"
#define HEADLESS_URL "https://remotedesktop.google.com/headless"
#define UPDATE_INTERVAL_SEC (6 * 3600)

/* DBusMenu item IDs */
enum {
    ID_ROOT = 0,
    ID_UPDATE_BANNER = 1,
    ID_STATUS = 2,
    ID_CLIENT = 3,
    ID_WATCHDOG_DETAIL = 4,
    ID_SEP1 = 5,
    ID_OPEN_WINDOW = 6,
    ID_TOGGLE_HOST = 7,
    ID_RESTART_HOST = 8,
    ID_RUN_WATCHDOG = 9,
    ID_SEP2 = 10,
    ID_AUTOSTART_HOST = 11,
    ID_WATCHDOG_TOGGLE = 12,
    ID_AUTOSTART_TRAY = 13,
    ID_AUTO_AUDIO = 14,
    ID_NOTIFY_TOGGLE = 15,
    ID_AUTO_UPDATE = 16,
    ID_SEP3 = 17,
    ID_ACCOUNT_SUB = 18,
    ID_REGISTER = 19,
    ID_REMOVE_REG = 20,
    ID_RESET_PORTAL = 21,
    ID_SEP_ACCT = 22,
    ID_OPEN_ACCESS = 23,
    ID_OPEN_HEADLESS = 24,
    ID_CHECK_UPDATES = 25,
    ID_VIEW_LOGS = 26,
    ID_ABOUT = 27,
    ID_SEP4 = 28,
    ID_QUIT = 29,
    ID_STOP_ALL_QUIT = 30,
};

typedef struct {
    char *jid;
    char *email;
    char *connection;
    double connected_at;
} RemoteClient;

typedef struct {
    GMainLoop *loop;
    GDBusConnection *bus;
    guint sni_reg_id;
    guint menu_reg_id;
    guint watcher_watch_id;
    guint systemd_props_sub_id;
    guint systemd_mgr_sub_id;
    guint32 menu_revision;
    int lock_fd;

    char *root_dir;
    char *icon_dir;
    char *state_dir;
    char *crd_config_dir;
    char *portal_name;
    char *desktop_id;

    /* Systemd unit paths */
    char *host_unit_path;
    char *wd_timer_path;
    char *tray_unit_path;

    /* Live host/unit state */
    char host_active[32];
    char host_enabled[32];
    char wd_active[32];
    char wd_enabled[32];
    char tray_enabled[32];
    char invocation_id[64];

    /* Host registration & watchdog state */
    bool pkg_installed;
    bool has_host;
    char host_name[128];
    bool has_portal_token;
    bool paused_by_user;
    char monitor_name[64];

    char wd_last_status[32];
    char wd_last_reason[160];
    int64_t wd_last_check_ts;
    int wd_total_recoveries;

    /* Preferences */
    bool notify_connections;
    bool check_updates;
    bool auto_route_audio;
    char notified_update_version[32];

    /* Update cache */
    bool update_available;
    char latest_version[32];

    /* Active remote clients */
    GPtrArray *clients; /* RemoteClient* */
    double last_denied_ts;
    char last_denied_email[128];
    bool journal_initial_done;

    /* Journal watcher (active user journal file only -> minimal RAM) */
    sd_journal *journal;
    guint journal_src_id;

    /* File monitors */
    GFileMonitor *state_mon;
    GFileMonitor *crd_mon;
    guint fs_debounce_id;
    guint monitor_probe_id;

    /* Computed presentation */
    char level[24];
    char icon_name[64];
    char headline[256];
    char title[256];
    char tooltip_sub[256];
} AppState;

static void client_free(gpointer p) {
    RemoteClient *c = (RemoteClient *)p;
    if (!c) return;
    g_free(c->jid);
    g_free(c->email);
    g_free(c->connection);
    g_free(c);
}

/* ---------- Minimal safe JSON string/bool/int extraction helpers ---------- */

static bool json_get_string(const char *json, const char *key, char *out, size_t out_sz) {
    if (!json || !key || !out || out_sz == 0) return false;
    char needle[128];
    g_snprintf(needle, sizeof(needle), "\"%s\"", key);
    const char *p = strstr(json, needle);
    if (!p) return false;
    p += strlen(needle);
    while (*p && (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n' || *p == ':')) p++;
    if (*p != '"') return false;
    p++;
    size_t i = 0;
    while (*p && *p != '"' && i + 1 < out_sz) {
        if (*p == '\\' && p[1]) {
            p++;
            switch (*p) {
                case 'n': out[i++] = '\n'; break;
                case 't': out[i++] = '\t'; break;
                case '"': out[i++] = '"'; break;
                case '\\': out[i++] = '\\'; break;
                default: out[i++] = *p; break;
            }
        } else {
            out[i++] = *p;
        }
        p++;
    }
    out[i] = '\0';
    return true;
}

static bool json_get_bool(const char *json, const char *key, bool *out) {
    if (!json || !key || !out) return false;
    char needle[128];
    g_snprintf(needle, sizeof(needle), "\"%s\"", key);
    const char *p = strstr(json, needle);
    if (!p) return false;
    p += strlen(needle);
    while (*p && (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n' || *p == ':')) p++;
    if (g_str_has_prefix(p, "true")) { *out = true; return true; }
    if (g_str_has_prefix(p, "false")) { *out = false; return true; }
    return false;
}

static bool json_get_int64(const char *json, const char *key, int64_t *out) {
    if (!json || !key || !out) return false;
    char needle[128];
    g_snprintf(needle, sizeof(needle), "\"%s\"", key);
    const char *p = strstr(json, needle);
    if (!p) return false;
    p += strlen(needle);
    while (*p && (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n' || *p == ':')) p++;
    if (!(*p == '-' || g_ascii_isdigit(*p))) return false;
    *out = g_ascii_strtoll(p, NULL, 10);
    return true;
}

static int compare_semver(const char *a, const char *b) {
    int a1 = 0, a2 = 0, a3 = 0, b1 = 0, b2 = 0, b3 = 0;
    if (a && (*a == 'v' || *a == 'V')) a++;
    if (b && (*b == 'v' || *b == 'V')) b++;
    if (a) sscanf(a, "%d.%d.%d", &a1, &a2, &a3);
    if (b) sscanf(b, "%d.%d.%d", &b1, &b2, &b3);
    if (a1 != b1) return a1 - b1;
    if (a2 != b2) return a2 - b2;
    return a3 - b3;
}

static void format_bytes_hex(const uint8_t *bytes, size_t n, char *out, size_t out_sz) {
    static const char hex[] = "0123456789abcdef";
    size_t pos = 0;
    for (size_t i = 0; i < n && pos + 2 < out_sz; i++) {
        out[pos++] = hex[(bytes[i] >> 4) & 0xF];
        out[pos++] = hex[bytes[i] & 0xF];
    }
    out[pos] = '\0';
}

/* ---------- Client journal line parser ---------- */

static RemoteClient *find_client_by_jid(GPtrArray *clients, const char *jid, guint *out_idx) {
    for (guint i = 0; i < clients->len; i++) {
        RemoteClient *c = g_ptr_array_index(clients, i);
        if (g_strcmp0(c->jid, jid) == 0) {
            if (out_idx) *out_idx = i;
            return c;
        }
    }
    return NULL;
}

static bool extract_token_after(const char *msg, const char *prefix, char *out, size_t out_sz) {
    const char *p = strstr(msg, prefix);
    if (!p) return false;
    p += strlen(prefix);
    while (*p == ' ' || *p == '\t') p++;
    size_t i = 0;
    while (*p && !g_ascii_isspace(*p) && *p != ';' && i + 1 < out_sz) {
        out[i++] = *p++;
    }
    out[i] = '\0';
    return i > 0;
}

/* Returns bitmask: 1=client_added, 2=client_removed, 4=client_updated, 8=access_denied */
static unsigned parse_client_log_line(AppState *st, double ts, const char *msg,
                                      char *event_email, size_t email_sz,
                                      char *event_route, size_t route_sz) {
    if (!msg) return 0;
    char jid[256];
    if (event_email && email_sz) event_email[0] = '\0';
    if (event_route && route_sz) event_route[0] = '\0';

    if (extract_token_after(msg, "Client authenticated:", jid, sizeof(jid))) {
        RemoteClient *existing = find_client_by_jid(st->clients, jid, NULL);
        const char *slash = strchr(jid, '/');
        char *email = slash ? g_strndup(jid, (gsize)(slash - jid)) : g_strdup(jid);
        if (existing) {
            existing->connected_at = ts;
            g_free(email);
            return 4;
        }
        RemoteClient *c = g_new0(RemoteClient, 1);
        c->jid = g_strdup(jid);
        c->email = email;
        c->connection = g_strdup("");
        c->connected_at = ts;
        g_ptr_array_add(st->clients, c);
        if (event_email && email_sz) g_strlcpy(event_email, c->email, email_sz);
        return 1;
    }

    if (extract_token_after(msg, "Channel IP for client:", jid, sizeof(jid))) {
        RemoteClient *c = find_client_by_jid(st->clients, jid, NULL);
        if (!c) return 0;
        const char *conn = strstr(msg, "connection='");
        if (conn) {
            conn += strlen("connection='");
            const char *end = strchr(conn, '\'');
            if (end && end > conn) {
                g_free(c->connection);
                c->connection = g_strndup(conn, (gsize)(end - conn));
                if (event_email && email_sz) g_strlcpy(event_email, c->email, email_sz);
                if (event_route && route_sz) g_strlcpy(event_route, c->connection, route_sz);
                return 4;
            }
        }
        return 0;
    }

    if (extract_token_after(msg, "Client disconnected:", jid, sizeof(jid))) {
        guint idx = 0;
        RemoteClient *c = find_client_by_jid(st->clients, jid, &idx);
        if (!c) return 0;
        if (event_email && email_sz) g_strlcpy(event_email, c->email, email_sz);
        g_ptr_array_remove_index(st->clients, idx);
        return 2;
    }

    if (extract_token_after(msg, "Access denied for client:", jid, sizeof(jid))) {
        const char *slash = strchr(jid, '/');
        char *email = slash ? g_strndup(jid, (gsize)(slash - jid)) : g_strdup(jid);
        st->last_denied_ts = ts;
        g_strlcpy(st->last_denied_email, email, sizeof(st->last_denied_email));
        if (event_email && email_sz) g_strlcpy(event_email, email, email_sz);
        g_free(email);
        return 8;
    }

    return 0;
}

#ifndef SELF_TEST

/* ---------- Process spawning helpers (strictly on-demand!) ---------- */

static void spawn_detached(const char *const *argv) {
    GError *err = NULL;
    if (!g_spawn_async(NULL, (char **)argv, NULL,
                       G_SPAWN_SEARCH_PATH | G_SPAWN_STDOUT_TO_DEV_NULL | G_SPAWN_STDERR_TO_DEV_NULL,
                       NULL, NULL, NULL, &err)) {
        g_warning("crd-tray: spawn failed: %s", err ? err->message : "unknown");
        g_clear_error(&err);
    }
}

static void spawn_tray_ui(AppState *st, const char *flag) {
    char *script = g_build_filename(st->root_dir, "tray.py", NULL);
    const char *argv[4] = { "/usr/bin/python3", script, flag, NULL };
    spawn_detached(argv);
    g_free(script);
}

static void spawn_cli(AppState *st, const char *cmd, const char *arg1) {
    char *script = g_build_filename(st->root_dir, "cli.py", NULL);
    const char *argv[5] = { "/usr/bin/python3", script, cmd, arg1, NULL };
    spawn_detached(argv);
    g_free(script);
}

static void open_url_detached(const char *url) {
    const char *argv[3] = { "xdg-open", url, NULL };
    spawn_detached(argv);
}

/* ---------- Pure D-Bus desktop notification (ZERO notify-send fork!) ---------- */

static void send_dbus_notification(AppState *st, const char *summary, const char *body,
                                   const char *icon_name, guint8 urgency) {
    if (!st->bus) return;
    char *icon_file = g_strdup_printf("%s/%s.svg", st->icon_dir, icon_name ? icon_name : "crd-wayland-online");
    const char *icon_arg = g_file_test(icon_file, G_FILE_TEST_IS_REGULAR)
                               ? icon_file
                               : "preferences-desktop-remote-desktop";

    GVariantBuilder hints;
    g_variant_builder_init(&hints, G_VARIANT_TYPE("a{sv}"));
    g_variant_builder_add(&hints, "{sv}", "urgency", g_variant_new_byte(urgency));

    GVariantBuilder actions;
    g_variant_builder_init(&actions, G_VARIANT_TYPE("as"));

    g_dbus_connection_call(
        st->bus,
        "org.freedesktop.Notifications",
        "/org/freedesktop/Notifications",
        "org.freedesktop.Notifications",
        "Notify",
        g_variant_new("(susssasa{sv}i)",
                      "ChromeRemoteWayland",
                      (guint32)0,
                      icon_arg,
                      summary,
                      body,
                      &actions,
                      &hints,
                      (gint32)-1),
        NULL,
        G_DBUS_CALL_FLAGS_NONE,
        2000,
        NULL, NULL, NULL);
    g_free(icon_file);
}

/* ---------- State file readers & writers ---------- */

static void write_prefs_file(AppState *st) {
    g_mkdir_with_parents(st->state_dir, 0700);
    char *path = g_build_filename(st->state_dir, "tray-prefs.json", NULL);
    char *content = g_strdup_printf(
        "{\n"
        "  \"notify_connections\": %s,\n"
        "  \"check_updates\": %s,\n"
        "  \"auto_route_audio\": %s,\n"
        "  \"notified_update_version\": \"%s\"\n"
        "}\n",
        st->notify_connections ? "true" : "false",
        st->check_updates ? "true" : "false",
        st->auto_route_audio ? "true" : "false",
        st->notified_update_version);
    g_file_set_contents_full(path, content, -1, G_FILE_SET_CONTENTS_CONSISTENT, 0600, NULL);
    g_free(content);
    g_free(path);
}

static void reload_local_files(AppState *st) {
    st->pkg_installed = g_file_test(HOST_BINARY, G_FILE_TEST_EXISTS) &&
                        g_file_test(START_HOST_BINARY, G_FILE_TEST_EXISTS);

    char *tok_path = g_build_filename(st->state_dir, "portal-token", NULL);
    st->has_portal_token = g_file_test(tok_path, G_FILE_TEST_IS_REGULAR);
    g_free(tok_path);

    char *paused_path = g_build_filename(st->state_dir, "paused-by-user", NULL);
    st->paused_by_user = g_file_test(paused_path, G_FILE_TEST_EXISTS);
    g_free(paused_path);

    /* Read prefs */
    st->notify_connections = true;
    st->check_updates = true;
    st->auto_route_audio = true;
    st->notified_update_version[0] = '\0';
    char *prefs_path = g_build_filename(st->state_dir, "tray-prefs.json", NULL);
    char *txt = NULL;
    if (g_file_get_contents(prefs_path, &txt, NULL, NULL)) {
        json_get_bool(txt, "notify_connections", &st->notify_connections);
        json_get_bool(txt, "check_updates", &st->check_updates);
        json_get_bool(txt, "auto_route_audio", &st->auto_route_audio);
        json_get_string(txt, "notified_update_version", st->notified_update_version,
                        sizeof(st->notified_update_version));
        g_free(txt);
        txt = NULL;
    }
    g_free(prefs_path);

    /* Read watchdog state */
    st->wd_last_status[0] = '\0';
    st->wd_last_reason[0] = '\0';
    st->wd_last_check_ts = 0;
    st->wd_total_recoveries = 0;
    char *wd_path = g_build_filename(st->state_dir, "watchdog-state.json", NULL);
    if (g_file_get_contents(wd_path, &txt, NULL, NULL)) {
        json_get_string(txt, "last_status", st->wd_last_status, sizeof(st->wd_last_status));
        json_get_string(txt, "last_reason", st->wd_last_reason, sizeof(st->wd_last_reason));
        json_get_int64(txt, "last_check_ts", &st->wd_last_check_ts);
        int64_t rec = 0;
        if (json_get_int64(txt, "total_recoveries", &rec)) st->wd_total_recoveries = (int)rec;
        g_free(txt);
        txt = NULL;
    }
    g_free(wd_path);

    /* Read update cache */
    st->update_available = false;
    st->latest_version[0] = '\0';
    char *upd_path = g_build_filename(st->state_dir, "update-cache.json", NULL);
    if (g_file_get_contents(upd_path, &txt, NULL, NULL)) {
        if (json_get_string(txt, "latest_version", st->latest_version, sizeof(st->latest_version))) {
            st->update_available = compare_semver(st->latest_version, APP_VERSION) > 0;
        }
        g_free(txt);
        txt = NULL;
    }
    g_free(upd_path);

    if (st->update_available && st->check_updates &&
        g_strcmp0(st->notified_update_version, st->latest_version) != 0) {
        g_strlcpy(st->notified_update_version, st->latest_version, sizeof(st->notified_update_version));
        write_prefs_file(st);
        char *summary = g_strdup_printf("ChromeRemoteWayland v%s available", st->latest_version);
        send_dbus_notification(st, summary,
                               "Open ChromeRemoteWayland → Check for Updates to install.",
                               "crd-wayland-online", 1);
        g_free(summary);
    }

    /* Resolve registered host info */
    st->has_host = false;
    st->host_name[0] = '\0';
    char cfg_path[512] = "";
    char *set_candidates[3] = {
        g_build_filename(st->state_dir, "settings.json", NULL),
        g_build_filename(g_get_home_dir(), ".local/lib/crd-wayland-monitor/settings.json", NULL),
        g_build_filename(st->root_dir, "settings.json", NULL),
    };
    for (int i = 0; i < 3 && !cfg_path[0]; i++) {
        if (g_file_get_contents(set_candidates[i], &txt, NULL, NULL)) {
            json_get_string(txt, "host_config", cfg_path, sizeof(cfg_path));
            g_free(txt);
            txt = NULL;
        }
    }
    for (int i = 0; i < 3; i++) g_free(set_candidates[i]);

    if (cfg_path[0] && g_file_get_contents(cfg_path, &txt, NULL, NULL)) {
        char hid[128] = "";
        if (json_get_string(txt, "host_id", hid, sizeof(hid)) &&
            json_get_string(txt, "host_name", st->host_name, sizeof(st->host_name)) &&
            strstr(txt, "\"private_key\"")) {
            st->has_host = true;
        }
        g_free(txt);
        txt = NULL;
    } else {
        GDir *dir = g_dir_open(st->crd_config_dir, 0, NULL);
        if (dir) {
            const char *name;
            int valid_count = 0;
            char found_name[128] = "";
            while ((name = g_dir_read_name(dir)) != NULL) {
                if (!g_str_has_prefix(name, "host#") || !g_str_has_suffix(name, ".json")) continue;
                char *full = g_build_filename(st->crd_config_dir, name, NULL);
                if (g_file_get_contents(full, &txt, NULL, NULL)) {
                    char hid[128] = "", hname[128] = "";
                    if (json_get_string(txt, "host_id", hid, sizeof(hid)) &&
                        json_get_string(txt, "host_name", hname, sizeof(hname)) &&
                        strstr(txt, "\"private_key\"")) {
                        valid_count++;
                        g_strlcpy(found_name, hname, sizeof(found_name));
                    }
                    g_free(txt);
                    txt = NULL;
                }
                g_free(full);
            }
            g_dir_close(dir);
            if (valid_count == 1) {
                st->has_host = true;
                g_strlcpy(st->host_name, found_name, sizeof(st->host_name));
            }
        }
    }
}

/* ---------- On-demand single-shot PipeWire monitor name probe ---------- */

/* Names of the screens handed to CRD (written by portal-monitor.so). */
static void shared_screen_names(AppState *st, char *out, size_t size) {
    out[0] = '\0';
    char *path = g_build_filename(st->state_dir, "portal-streams", NULL);
    char *list = NULL;
    gboolean ok = g_file_get_contents(path, &list, NULL, NULL);
    g_free(path);
    if (!ok) return;
    guint64 selected = 0;
    char *sel_path = g_build_filename(st->state_dir, "monitor-number", NULL);
    char *sel = NULL;
    if (g_file_get_contents(sel_path, &sel, NULL, NULL))
        g_ascii_string_to_unsigned(g_strstrip(sel), 10, 1, 64, &selected, NULL);
    g_free(sel);
    g_free(sel_path);
    char **lines = g_strsplit(list, "\n", -1);
    for (int pass = 0; pass < 2 && !out[0]; pass++) {
        for (char **line = lines; *line; line++) {
            char **field = g_strsplit(*line, "\t", 3);
            if (field[0] && field[1] && (pass || !selected ||
                    g_ascii_strtoull(field[0], NULL, 10) == selected)) {
                if (out[0]) g_strlcat(out, ", ", size);
                g_strlcat(out, field[1], size);
            }
            g_strfreev(field);
        }
    }
    g_strfreev(lines);
    g_free(list);
}

static void probe_monitor_once(AppState *st) {
    st->monitor_name[0] = '\0';
    if (g_strcmp0(st->host_active, "active") != 0) return;
    char *stdout_buf = NULL;
    int exit_status = 0;
    const char *argv[2] = { "pw-dump", NULL };
    if (g_spawn_sync(NULL, (char **)argv, NULL, G_SPAWN_SEARCH_PATH | G_SPAWN_STDERR_TO_DEV_NULL,
                     NULL, NULL, &stdout_buf, NULL, &exit_status, NULL) &&
        exit_status == 0 && stdout_buf) {
        if (strstr(stdout_buf, "kwin-screencast-")) {
            shared_screen_names(st, st->monitor_name, sizeof(st->monitor_name));
            if (!st->monitor_name[0])
                g_strlcpy(st->monitor_name, "Physical display", sizeof(st->monitor_name));
        } else if (strstr(stdout_buf, "meta-screen-cast")) {
            g_strlcpy(st->monitor_name, "GNOME Display", sizeof(st->monitor_name));
        }
    }
    g_free(stdout_buf);
}

/* ---------- Forward declarations ---------- */
static void recompute_and_emit(AppState *st);

static gboolean on_monitor_probe_timer(gpointer data) {
    AppState *st = (AppState *)data;
    st->monitor_probe_id = 0;
    probe_monitor_once(st);
    recompute_and_emit(st);
    return G_SOURCE_REMOVE;
}

static void schedule_monitor_probe(AppState *st, guint delay_sec) {
    if (st->monitor_probe_id) {
        g_source_remove(st->monitor_probe_id);
        st->monitor_probe_id = 0;
    }
    if (g_strcmp0(st->host_active, "active") == 0) {
        st->monitor_probe_id = g_timeout_add_seconds(delay_sec, on_monitor_probe_timer, st);
    } else {
        st->monitor_name[0] = '\0';
    }
}

/* ---------- Event-driven sd_journal watcher (active user journal ONLY!) ---------- */

static void close_journal(AppState *st) {
    if (st->journal_src_id) {
        g_source_remove(st->journal_src_id);
        st->journal_src_id = 0;
    }
    if (st->journal) {
        sd_journal_close(st->journal);
        st->journal = NULL;
    }
}

static void drain_journal_entries(AppState *st, bool notify_and_route) {
    if (!st->journal) return;
    bool changed = false;
    guint prev_count = st->clients->len;

    while (sd_journal_next(st->journal) > 0) {
        const void *data = NULL;
        size_t len = 0;
        if (sd_journal_get_data(st->journal, "MESSAGE", &data, &len) < 0 || !data || len <= 8)
            continue;
        if (memcmp(data, "MESSAGE=", 8) != 0) continue;
        char *msg = g_strndup((const char *)data + 8, len - 8);
        uint64_t usec = 0;
        sd_journal_get_realtime_usec(st->journal, &usec);
        double ts = (double)usec / 1000000.0;

        char email[128] = "", route[64] = "";
        unsigned ev = parse_client_log_line(st, ts, msg, email, sizeof(email), route, sizeof(route));
        g_free(msg);

        if (ev) {
            changed = true;
            if (notify_and_route && st->notify_connections) {
                if ((ev & 1) && email[0]) {
                    char *body = g_strdup_printf("%s connected.", email);
                    send_dbus_notification(st, "Remote client connected", body, "crd-wayland-connected", 1);
                    g_free(body);
                } else if ((ev & 2) && email[0]) {
                    char *body = g_strdup_printf("%s ended the remote session.", email);
                    send_dbus_notification(st, "Remote client disconnected", body, "crd-wayland-online", 1);
                    g_free(body);
                } else if ((ev & 8) && email[0]) {
                    char *body = g_strdup_printf("Rejected connection attempt from %s.", email);
                    send_dbus_notification(st, "Remote access denied (invalid PIN)", body, "crd-wayland-warn", 2);
                    g_free(body);
                }
            }
        }
    }

    if (notify_and_route && st->auto_route_audio) {
        if (prev_count == 0 && st->clients->len > 0) {
            spawn_cli(st, "audio", "connect");
        } else if (prev_count > 0 && st->clients->len == 0) {
            spawn_cli(st, "audio", "disconnect");
        }
    }

    if (changed) {
        recompute_and_emit(st);
    }
}

static void open_journal_for_invocation(AppState *st);

static gboolean on_journal_fd_ready(gint fd, GIOCondition cond, gpointer user_data) {
    (void)fd;
    (void)cond;
    AppState *st = (AppState *)user_data;
    if (!st->journal) return G_SOURCE_REMOVE;
    int rc = sd_journal_process(st->journal);
    if (rc == SD_JOURNAL_INVALIDATE) {
        open_journal_for_invocation(st);
        return G_SOURCE_REMOVE;
    }
    if (rc == SD_JOURNAL_APPEND) {
        drain_journal_entries(st, st->journal_initial_done);
    }
    return G_SOURCE_CONTINUE;
}

static char *find_active_user_journal_path(void) {
    char *mid = NULL;
    if (!g_file_get_contents("/etc/machine-id", &mid, NULL, NULL)) return NULL;
    g_strstrip(mid);
    uid_t uid = getuid();
    char *p1 = g_strdup_printf("/var/log/journal/%s/user-%u.journal", mid, (unsigned)uid);
    if (g_file_test(p1, G_FILE_TEST_IS_REGULAR)) {
        g_free(mid);
        return p1;
    }
    g_free(p1);
    char *p2 = g_strdup_printf("/run/log/journal/%s/user-%u.journal", mid, (unsigned)uid);
    g_free(mid);
    if (g_file_test(p2, G_FILE_TEST_IS_REGULAR)) return p2;
    g_free(p2);
    return NULL;
}

static void open_journal_for_invocation(AppState *st) {
    close_journal(st);
    g_ptr_array_set_size(st->clients, 0);

    if (g_strcmp0(st->host_active, "active") != 0 || !st->invocation_id[0]) {
        st->journal_initial_done = true;
        return;
    }

    /* Open ONLY the single active user journal file to avoid mmapping gigabytes
     * of rotated historical logs (keeps cgroup memory ultra-low!). */
    char *active_path = find_active_user_journal_path();
    int rc = -1;
    if (active_path) {
        const char *files[2] = { active_path, NULL };
        rc = sd_journal_open_files(&st->journal, files, 0);
        g_free(active_path);
    }
    if (rc < 0) {
        rc = sd_journal_open(&st->journal, SD_JOURNAL_CURRENT_USER | SD_JOURNAL_LOCAL_ONLY);
    }
    if (rc < 0 || !st->journal) return;

    char match[128];
    g_snprintf(match, sizeof(match), "_SYSTEMD_INVOCATION_ID=%s", st->invocation_id);
    sd_journal_add_match(st->journal, match, 0);
    sd_journal_seek_head(st->journal);

    /* Initial scan catches already-connected clients without re-notifying */
    drain_journal_entries(st, false);
    st->journal_initial_done = true;

    int fd = sd_journal_get_fd(st->journal);
    if (fd >= 0) {
        st->journal_src_id = g_unix_fd_add(fd, G_IO_IN | G_IO_HUP | G_IO_ERR, on_journal_fd_ready, st);
    }
}

/* ---------- Pure D-Bus systemd user queries & actions ---------- */

static char *systemd_load_unit(AppState *st, const char *unit_name) {
    GVariant *res = g_dbus_connection_call_sync(
        st->bus, "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
        "org.freedesktop.systemd1.Manager", "LoadUnit",
        g_variant_new("(s)", unit_name), G_VARIANT_TYPE("(o)"),
        G_DBUS_CALL_FLAGS_NONE, 3000, NULL, NULL);
    if (!res) return NULL;
    char *path = NULL;
    g_variant_get(res, "(o)", &path);
    g_variant_unref(res);
    return path;
}

static void systemd_read_unit_props(AppState *st, const char *unit_path,
                                    char *active_out, size_t active_sz,
                                    char *enabled_out, size_t enabled_sz,
                                    char *inv_out, size_t inv_sz) {
    if (!unit_path) return;
    GVariant *res = g_dbus_connection_call_sync(
        st->bus, "org.freedesktop.systemd1", unit_path,
        "org.freedesktop.DBus.Properties", "GetAll",
        g_variant_new("(s)", "org.freedesktop.systemd1.Unit"), G_VARIANT_TYPE("(a{sv})"),
        G_DBUS_CALL_FLAGS_NONE, 3000, NULL, NULL);
    if (!res) return;
    GVariant *dict = g_variant_get_child_value(res, 0);
    const char *s = NULL;
    if (active_out && g_variant_lookup(dict, "ActiveState", "&s", &s))
        g_strlcpy(active_out, s, active_sz);
    if (enabled_out && g_variant_lookup(dict, "UnitFileState", "&s", &s))
        g_strlcpy(enabled_out, s, enabled_sz);
    if (inv_out) {
        GVariant *inv_v = g_variant_lookup_value(dict, "InvocationID", G_VARIANT_TYPE("ay"));
        if (inv_v) {
            gsize n = 0;
            const uint8_t *bytes = (const uint8_t *)g_variant_get_fixed_array(inv_v, &n, 1);
            if (bytes && n > 0) format_bytes_hex(bytes, n, inv_out, inv_sz);
            else inv_out[0] = '\0';
            g_variant_unref(inv_v);
        }
    }
    g_variant_unref(dict);
    g_variant_unref(res);
}

static void refresh_systemd_units(AppState *st) {
    char old_inv[64];
    char old_active[32];
    g_strlcpy(old_inv, st->invocation_id, sizeof(old_inv));
    g_strlcpy(old_active, st->host_active, sizeof(old_active));

    systemd_read_unit_props(st, st->host_unit_path,
                            st->host_active, sizeof(st->host_active),
                            st->host_enabled, sizeof(st->host_enabled),
                            st->invocation_id, sizeof(st->invocation_id));
    systemd_read_unit_props(st, st->wd_timer_path,
                            st->wd_active, sizeof(st->wd_active),
                            st->wd_enabled, sizeof(st->wd_enabled),
                            NULL, 0);
    systemd_read_unit_props(st, st->tray_unit_path,
                            NULL, 0,
                            st->tray_enabled, sizeof(st->tray_enabled),
                            NULL, 0);

    if (g_strcmp0(old_inv, st->invocation_id) != 0 || g_strcmp0(old_active, st->host_active) != 0) {
        bool was_connected = st->clients->len > 0;
        open_journal_for_invocation(st);
        if (was_connected && st->clients->len == 0 && st->auto_route_audio) {
            spawn_cli(st, "audio", "disconnect");
        }
        schedule_monitor_probe(st, 2);
    }
}

static void systemd_unit_action(AppState *st, const char *method, const char *unit_name) {
    if (g_strcmp0(unit_name, HOST_UNIT) == 0) {
        char *paused = g_build_filename(st->state_dir, "paused-by-user", NULL);
        if (g_strcmp0(method, "StopUnit") == 0) {
            g_mkdir_with_parents(st->state_dir, 0700);
            char ts[32];
            g_snprintf(ts, sizeof(ts), "%lld\n", (long long)time(NULL));
            g_file_set_contents_full(paused, ts, -1, G_FILE_SET_CONTENTS_CONSISTENT, 0600, NULL);
        } else {
            unlink(paused);
        }
        g_free(paused);
    }
    g_dbus_connection_call(
        st->bus, "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
        "org.freedesktop.systemd1.Manager", method,
        g_variant_new("(ss)", unit_name, "replace"), NULL,
        G_DBUS_CALL_FLAGS_NONE, 15000, NULL, NULL, NULL);
}

static void systemd_set_enabled(AppState *st, const char *unit_name, bool enable, bool also_toggle_now) {
    const char *files[2] = { unit_name, NULL };
    if (enable) {
        g_dbus_connection_call(
            st->bus, "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager", "EnableUnitFiles",
            g_variant_new("(^asbb)", files, FALSE, TRUE), NULL,
            G_DBUS_CALL_FLAGS_NONE, 10000, NULL, NULL, NULL);
        if (also_toggle_now) systemd_unit_action(st, "StartUnit", unit_name);
    } else {
        g_dbus_connection_call(
            st->bus, "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager", "DisableUnitFiles",
            g_variant_new("(^asb)", files, FALSE), NULL,
            G_DBUS_CALL_FLAGS_NONE, 10000, NULL, NULL, NULL);
        if (also_toggle_now) systemd_unit_action(st, "StopUnit", unit_name);
    }
}

/* ---------- Presentation state computation & D-Bus notifications ---------- */

static void format_age_str(int64_t ts, char *out, size_t sz) {
    if (ts <= 0) { g_strlcpy(out, "never", sz); return; }
    int64_t d = (int64_t)time(NULL) - ts;
    if (d < 0) d = 0;
    if (d < 60) g_snprintf(out, sz, "%llds ago", (long long)d);
    else if (d < 3600) g_snprintf(out, sz, "%lldm ago", (long long)(d / 60));
    else g_snprintf(out, sz, "%lldh ago", (long long)(d / 3600));
}

static void format_dur_str(double since_ts, char *out, size_t sz) {
    if (since_ts <= 0) { g_strlcpy(out, "just now", sz); return; }
    int64_t d = (int64_t)time(NULL) - (int64_t)since_ts;
    if (d < 0) d = 0;
    if (d < 60) g_snprintf(out, sz, "%llds", (long long)d);
    else if (d < 3600) g_snprintf(out, sz, "%lldm", (long long)(d / 60));
    else g_snprintf(out, sz, "%lldh %lldm", (long long)(d / 3600), (long long)((d % 3600) / 60));
}

static void compute_presentation(AppState *st) {
    if (!st->pkg_installed) {
        g_strlcpy(st->level, "unregistered", sizeof(st->level));
        g_strlcpy(st->headline, "Chrome Remote Desktop package missing", sizeof(st->headline));
    } else if (!st->has_host) {
        g_strlcpy(st->level, "unregistered", sizeof(st->level));
        g_strlcpy(st->headline, "Not registered to a Google account", sizeof(st->headline));
    } else if (g_strcmp0(st->host_active, "active") == 0) {
        if (strstr(st->wd_last_reason, "waiting for initial user portal approval") || !st->has_portal_token) {
            g_strlcpy(st->level, "warn", sizeof(st->level));
            g_snprintf(st->headline, sizeof(st->headline), "Waiting for %s screen-share approval — %s",
                       st->portal_name, st->host_name);
        } else if (g_strcmp0(st->wd_last_status, "cooldown") == 0 ||
                   g_strcmp0(st->wd_last_status, "storm-guard") == 0) {
            g_strlcpy(st->level, "warn", sizeof(st->level));
            g_snprintf(st->headline, sizeof(st->headline), "Recovering — %s", st->host_name);
        } else if (st->clients->len > 0) {
            g_strlcpy(st->level, "connected", sizeof(st->level));
            char mon[80] = "";
            if (st->monitor_name[0]) g_snprintf(mon, sizeof(mon), " (%s)", st->monitor_name);
            if (st->clients->len == 1)
                g_snprintf(st->headline, sizeof(st->headline), "In Use (1 client) — %s%s", st->host_name, mon);
            else
                g_snprintf(st->headline, sizeof(st->headline), "In Use (%u clients) — %s%s", st->clients->len, st->host_name, mon);
        } else {
            g_strlcpy(st->level, "online", sizeof(st->level));
            char mon[80] = "";
            if (st->monitor_name[0]) g_snprintf(mon, sizeof(mon), " (%s)", st->monitor_name);
            g_snprintf(st->headline, sizeof(st->headline), "Online — %s%s", st->host_name, mon);
        }
    } else if (g_strcmp0(st->host_active, "activating") == 0 || g_strcmp0(st->host_active, "reloading") == 0) {
        g_strlcpy(st->level, "warn", sizeof(st->level));
        g_snprintf(st->headline, sizeof(st->headline), "Starting — %s", st->host_name);
    } else {
        g_strlcpy(st->level, "offline", sizeof(st->level));
        g_snprintf(st->headline, sizeof(st->headline), "Stopped%s — %s",
                   st->paused_by_user ? " (Paused)" : "", st->host_name);
    }

    g_snprintf(st->icon_name, sizeof(st->icon_name), "crd-wayland-%s", st->level);

    if (st->clients->len > 0) {
        RemoteClient *c0 = g_ptr_array_index(st->clients, 0);
        char route[80] = "";
        if (c0->connection && c0->connection[0]) g_snprintf(route, sizeof(route), " · %s", c0->connection);
        char extra[32] = "";
        if (st->clients->len > 1) g_snprintf(extra, sizeof(extra), " (+%u)", st->clients->len - 1);
        g_snprintf(st->title, sizeof(st->title), "ChromeRemoteWayland — In Use: %s%s%s", c0->email, route, extra);
        g_snprintf(st->tooltip_sub, sizeof(st->tooltip_sub), "In Use: %s%s%s", c0->email, route, extra);
    } else {
        g_snprintf(st->title, sizeof(st->title), "ChromeRemoteWayland — %s", st->headline);
        g_strlcpy(st->tooltip_sub, st->headline, sizeof(st->tooltip_sub));
    }
}

static void recompute_and_emit(AppState *st) {
    char old_icon[64], old_title[256];
    g_strlcpy(old_icon, st->icon_name, sizeof(old_icon));
    g_strlcpy(old_title, st->title, sizeof(old_title));

    compute_presentation(st);
    st->menu_revision++;

    if (!st->bus) return;
    if (g_strcmp0(old_icon, st->icon_name) != 0) {
        g_dbus_connection_emit_signal(st->bus, NULL, "/StatusNotifierItem",
                                      "org.kde.StatusNotifierItem", "NewIcon", NULL, NULL);
    }
    if (g_strcmp0(old_title, st->title) != 0) {
        g_dbus_connection_emit_signal(st->bus, NULL, "/StatusNotifierItem",
                                      "org.kde.StatusNotifierItem", "NewTitle", NULL, NULL);
        g_dbus_connection_emit_signal(st->bus, NULL, "/StatusNotifierItem",
                                      "org.kde.StatusNotifierItem", "NewToolTip", NULL, NULL);
    }
    g_dbus_connection_emit_signal(st->bus, NULL, "/MenuBar",
                                  "com.canonical.dbusmenu", "LayoutUpdated",
                                  g_variant_new("(ui)", st->menu_revision, (gint32)0), NULL);
}

/* ---------- DBusMenu layout builder ---------- */

static GVariant *menu_props_label(const char *label, bool enabled, bool visible) {
    GVariantBuilder b;
    g_variant_builder_init(&b, G_VARIANT_TYPE("a{sv}"));
    g_variant_builder_add(&b, "{sv}", "label", g_variant_new_string(label));
    g_variant_builder_add(&b, "{sv}", "enabled", g_variant_new_boolean(enabled));
    g_variant_builder_add(&b, "{sv}", "visible", g_variant_new_boolean(visible));
    return g_variant_builder_end(&b);
}

static GVariant *menu_props_check(const char *label, bool active, bool enabled) {
    GVariantBuilder b;
    g_variant_builder_init(&b, G_VARIANT_TYPE("a{sv}"));
    g_variant_builder_add(&b, "{sv}", "label", g_variant_new_string(label));
    g_variant_builder_add(&b, "{sv}", "toggle-type", g_variant_new_string("checkmark"));
    g_variant_builder_add(&b, "{sv}", "toggle-state", g_variant_new_int32(active ? 1 : 0));
    g_variant_builder_add(&b, "{sv}", "enabled", g_variant_new_boolean(enabled));
    g_variant_builder_add(&b, "{sv}", "visible", g_variant_new_boolean(TRUE));
    return g_variant_builder_end(&b);
}

static GVariant *menu_props_sep(void) {
    GVariantBuilder b;
    g_variant_builder_init(&b, G_VARIANT_TYPE("a{sv}"));
    g_variant_builder_add(&b, "{sv}", "type", g_variant_new_string("separator"));
    g_variant_builder_add(&b, "{sv}", "visible", g_variant_new_boolean(TRUE));
    return g_variant_builder_end(&b);
}

static GVariant *menu_leaf(gint32 id, GVariant *props) {
    GVariantBuilder kids;
    g_variant_builder_init(&kids, G_VARIANT_TYPE("av"));
    return g_variant_new("(i@a{sv}@av)", id, props, g_variant_builder_end(&kids));
}

static void add_child(GVariantBuilder *kids, GVariant *node) {
    g_variant_builder_add(kids, "v", node);
}

static GVariant *build_account_submenu(AppState *st, bool has_host) {
    GVariantBuilder props;
    g_variant_builder_init(&props, G_VARIANT_TYPE("a{sv}"));
    g_variant_builder_add(&props, "{sv}", "label", g_variant_new_string("Google Account & Machine"));
    g_variant_builder_add(&props, "{sv}", "children-display", g_variant_new_string("submenu"));
    g_variant_builder_add(&props, "{sv}", "enabled", g_variant_new_boolean(TRUE));
    g_variant_builder_add(&props, "{sv}", "visible", g_variant_new_boolean(TRUE));

    GVariantBuilder kids;
    g_variant_builder_init(&kids, G_VARIANT_TYPE("av"));
    add_child(&kids, menu_leaf(ID_REGISTER, menu_props_label("Register / Switch Google Account...", true, true)));
    add_child(&kids, menu_leaf(ID_REMOVE_REG, menu_props_label("Remove Machine Registration...", st->has_host, true)));
    add_child(&kids, menu_leaf(ID_RESET_PORTAL, menu_props_label("Reset Monitor Permission (Pick Display)...", has_host, true)));
    add_child(&kids, menu_leaf(ID_SEP_ACCT, menu_props_sep()));
    add_child(&kids, menu_leaf(ID_OPEN_ACCESS, menu_props_label("Open Chrome Remote Desktop Web", true, true)));
    add_child(&kids, menu_leaf(ID_OPEN_HEADLESS, menu_props_label("Open Google Headless Setup Page", true, true)));

    return g_variant_new("(i@a{sv}@av)", (gint32)ID_ACCOUNT_SUB,
                         g_variant_builder_end(&props), g_variant_builder_end(&kids));
}

static GVariant *build_menu_layout(AppState *st, gint32 parent_id) {
    bool has_host = st->pkg_installed && st->has_host;
    bool running = (g_strcmp0(st->host_active, "active") == 0 ||
                    g_strcmp0(st->host_active, "activating") == 0 ||
                    g_strcmp0(st->host_active, "reloading") == 0);
    bool wd_on = (g_strcmp0(st->wd_enabled, "enabled") == 0 || g_strcmp0(st->wd_active, "active") == 0);

    if (parent_id == ID_ACCOUNT_SUB) {
        return build_account_submenu(st, has_host);
    }

    const char *bullet = "○";
    if (g_strcmp0(st->level, "connected") == 0) bullet = "◉";
    else if (g_strcmp0(st->level, "online") == 0) bullet = "●";
    else if (g_strcmp0(st->level, "warn") == 0) bullet = "◐";
    else if (g_strcmp0(st->level, "unregistered") == 0) bullet = "◌";

    char status_lbl[300];
    g_snprintf(status_lbl, sizeof(status_lbl), "%s %s", bullet, st->headline);

    char client_lbl[256];
    if (st->clients->len > 0) {
        RemoteClient *c = g_ptr_array_index(st->clients, 0);
        char dur[32];
        format_dur_str(c->connected_at, dur, sizeof(dur));
        char route[64] = "";
        if (c->connection && c->connection[0]) g_snprintf(route, sizeof(route), " · %s", c->connection);
        char extra[32] = "";
        if (st->clients->len > 1) g_snprintf(extra, sizeof(extra), " (+%u more)", st->clients->len - 1);
        g_snprintf(client_lbl, sizeof(client_lbl), "Client: %s%s · %s%s", c->email, route, dur, extra);
    } else if (g_strcmp0(st->host_active, "active") == 0) {
        g_strlcpy(client_lbl, "Client: No active remote session", sizeof(client_lbl));
    } else {
        g_strlcpy(client_lbl, "Client: Host not running", sizeof(client_lbl));
    }

    char wd_lbl[256];
    if (!wd_on) {
        g_strlcpy(wd_lbl, "Watchdog: Disabled", sizeof(wd_lbl));
    } else {
        char age[32];
        format_age_str(st->wd_last_check_ts, age, sizeof(age));
        char rec[48] = "";
        if (st->wd_total_recoveries > 0)
            g_snprintf(rec, sizeof(rec), " · %d auto-recoveries", st->wd_total_recoveries);
        g_snprintf(wd_lbl, sizeof(wd_lbl), "Watchdog: %s (%s)%s",
                   st->wd_last_reason[0] ? st->wd_last_reason : "active", age, rec);
    }

    GVariantBuilder root_props;
    g_variant_builder_init(&root_props, G_VARIANT_TYPE("a{sv}"));
    g_variant_builder_add(&root_props, "{sv}", "children-display", g_variant_new_string("submenu"));

    GVariantBuilder kids;
    g_variant_builder_init(&kids, G_VARIANT_TYPE("av"));

    if (st->update_available && st->latest_version[0]) {
        char upd_lbl[96];
        g_snprintf(upd_lbl, sizeof(upd_lbl), "⬆ Update Available: v%s...", st->latest_version);
        add_child(&kids, menu_leaf(ID_UPDATE_BANNER, menu_props_label(upd_lbl, true, true)));
    }

    add_child(&kids, menu_leaf(ID_STATUS, menu_props_label(status_lbl, false, true)));
    add_child(&kids, menu_leaf(ID_CLIENT, menu_props_label(client_lbl, false, true)));
    add_child(&kids, menu_leaf(ID_WATCHDOG_DETAIL, menu_props_label(wd_lbl, false, true)));
    add_child(&kids, menu_leaf(ID_SEP1, menu_props_sep()));

    add_child(&kids, menu_leaf(ID_OPEN_WINDOW, menu_props_label("Open Control Center...", true, true)));
    add_child(&kids, menu_leaf(ID_TOGGLE_HOST, menu_props_label(running ? "Stop Remote Access" : "Start Remote Access", has_host, true)));
    add_child(&kids, menu_leaf(ID_RESTART_HOST, menu_props_label("Restart Remote Access", has_host, true)));
    add_child(&kids, menu_leaf(ID_RUN_WATCHDOG, menu_props_label("Run Watchdog Health Check Now", has_host, true)));
    add_child(&kids, menu_leaf(ID_SEP2, menu_props_sep()));

    add_child(&kids, menu_leaf(ID_AUTOSTART_HOST, menu_props_check("Start Remote Access on Login", g_strcmp0(st->host_enabled, "enabled") == 0, has_host)));
    add_child(&kids, menu_leaf(ID_WATCHDOG_TOGGLE, menu_props_check("Self-Healing Watchdog (60s)", wd_on, true)));
    add_child(&kids, menu_leaf(ID_AUTOSTART_TRAY, menu_props_check("Start Tray Icon on Login", g_strcmp0(st->tray_enabled, "enabled") == 0, true)));
    add_child(&kids, menu_leaf(ID_AUTO_AUDIO, menu_props_check("Auto-Route Audio to Remote Session", st->auto_route_audio, true)));
    add_child(&kids, menu_leaf(ID_NOTIFY_TOGGLE, menu_props_check("Notify on Client Connect / Disconnect", st->notify_connections, true)));
    add_child(&kids, menu_leaf(ID_AUTO_UPDATE, menu_props_check("Check for Updates Automatically", st->check_updates, true)));
    add_child(&kids, menu_leaf(ID_SEP3, menu_props_sep()));

    add_child(&kids, build_account_submenu(st, has_host));
    add_child(&kids, menu_leaf(ID_CHECK_UPDATES, menu_props_label("Check for Updates...", true, true)));
    add_child(&kids, menu_leaf(ID_VIEW_LOGS, menu_props_label("View Logs...", true, true)));
    add_child(&kids, menu_leaf(ID_ABOUT, menu_props_label("About ChromeRemoteWayland...", true, true)));
    add_child(&kids, menu_leaf(ID_SEP4, menu_props_sep()));
    add_child(&kids, menu_leaf(ID_QUIT, menu_props_label("Quit Tray Icon (Keep Running in Background)", true, true)));
    add_child(&kids, menu_leaf(ID_STOP_ALL_QUIT, menu_props_label("Stop All Services & Quit", true, true)));

    return g_variant_new("(i@a{sv}@av)", (gint32)0,
                         g_variant_builder_end(&root_props), g_variant_builder_end(&kids));
}

static void handle_menu_click(AppState *st, gint32 id) {
    bool running = (g_strcmp0(st->host_active, "active") == 0 ||
                    g_strcmp0(st->host_active, "activating") == 0 ||
                    g_strcmp0(st->host_active, "reloading") == 0);
    switch (id) {
        case ID_UPDATE_BANNER:
        case ID_CHECK_UPDATES:
            spawn_tray_ui(st, "--check-updates");
            break;
        case ID_OPEN_WINDOW:
            spawn_tray_ui(st, "--window");
            break;
        case ID_TOGGLE_HOST:
            if (running) {
                if (st->clients->len > 0) spawn_tray_ui(st, "--confirm-stop");
                else systemd_unit_action(st, "StopUnit", HOST_UNIT);
            } else {
                spawn_cli(st, "start", NULL);
            }
            break;
        case ID_RESTART_HOST:
            if (st->clients->len > 0) spawn_tray_ui(st, "--confirm-restart");
            else spawn_cli(st, "restart", NULL);
            break;
        case ID_RUN_WATCHDOG:
            systemd_unit_action(st, "StartUnit", WATCHDOG_UNIT);
            break;
        case ID_AUTOSTART_HOST:
            systemd_set_enabled(st, HOST_UNIT, g_strcmp0(st->host_enabled, "enabled") != 0, false);
            break;
        case ID_WATCHDOG_TOGGLE: {
            bool wd_on = (g_strcmp0(st->wd_enabled, "enabled") == 0 || g_strcmp0(st->wd_active, "active") == 0);
            systemd_set_enabled(st, WATCHDOG_TIMER, !wd_on, true);
            break;
        }
        case ID_AUTOSTART_TRAY:
            systemd_set_enabled(st, TRAY_UNIT, g_strcmp0(st->tray_enabled, "enabled") != 0, false);
            break;
        case ID_AUTO_AUDIO:
            st->auto_route_audio = !st->auto_route_audio;
            write_prefs_file(st);
            if (st->clients->len > 0) {
                spawn_cli(st, "audio", st->auto_route_audio ? "connect" : "disconnect");
            }
            recompute_and_emit(st);
            break;
        case ID_NOTIFY_TOGGLE:
            st->notify_connections = !st->notify_connections;
            write_prefs_file(st);
            recompute_and_emit(st);
            break;
        case ID_AUTO_UPDATE:
            st->check_updates = !st->check_updates;
            write_prefs_file(st);
            recompute_and_emit(st);
            break;
        case ID_REGISTER:
            spawn_tray_ui(st, "--setup");
            break;
        case ID_REMOVE_REG:
            spawn_tray_ui(st, "--remove-reg");
            break;
        case ID_RESET_PORTAL:
            spawn_tray_ui(st, "--reset-portal");
            break;
        case ID_OPEN_ACCESS:
            open_url_detached(ACCESS_URL);
            break;
        case ID_OPEN_HEADLESS:
            open_url_detached(HEADLESS_URL);
            break;
        case ID_VIEW_LOGS:
            spawn_tray_ui(st, "--logs");
            break;
        case ID_ABOUT:
            spawn_tray_ui(st, "--about");
            break;
        case ID_QUIT:
            if (st->loop) g_main_loop_quit(st->loop);
            break;
        case ID_STOP_ALL_QUIT:
            if (st->clients->len > 0) {
                spawn_tray_ui(st, "--confirm-stop-all");
            } else {
                systemd_unit_action(st, "StopUnit", HOST_UNIT);
                systemd_unit_action(st, "StopUnit", WATCHDOG_TIMER);
                systemd_unit_action(st, "StopUnit", WATCHDOG_UNIT);
                if (st->auto_route_audio) spawn_cli(st, "audio", "disconnect");
                g_dbus_connection_flush_sync(st->bus, NULL, NULL);
                if (st->loop) g_main_loop_quit(st->loop);
            }
            break;
        default:
            break;
    }
}

/* ---------- D-Bus XML & Interface Handlers ---------- */

static const char SNI_XML[] =
    "<node>"
    "  <interface name='org.kde.StatusNotifierItem'>"
    "    <method name='ContextMenu'><arg name='x' type='i' direction='in'/><arg name='y' type='i' direction='in'/></method>"
    "    <method name='Activate'><arg name='x' type='i' direction='in'/><arg name='y' type='i' direction='in'/></method>"
    "    <method name='SecondaryActivate'><arg name='x' type='i' direction='in'/><arg name='y' type='i' direction='in'/></method>"
    "    <method name='Scroll'><arg name='delta' type='i' direction='in'/><arg name='orientation' type='s' direction='in'/></method>"
    "    <signal name='NewTitle'/>"
    "    <signal name='NewIcon'/>"
    "    <signal name='NewAttentionIcon'/>"
    "    <signal name='NewOverlayIcon'/>"
    "    <signal name='NewToolTip'/>"
    "    <signal name='NewStatus'><arg name='status' type='s'/></signal>"
    "    <property name='Category' type='s' access='read'/>"
    "    <property name='Id' type='s' access='read'/>"
    "    <property name='Title' type='s' access='read'/>"
    "    <property name='Status' type='s' access='read'/>"
    "    <property name='WindowId' type='u' access='read'/>"
    "    <property name='IconThemePath' type='s' access='read'/>"
    "    <property name='IconName' type='s' access='read'/>"
    "    <property name='IconPixmap' type='a(iiay)' access='read'/>"
    "    <property name='OverlayIconName' type='s' access='read'/>"
    "    <property name='OverlayIconPixmap' type='a(iiay)' access='read'/>"
    "    <property name='AttentionIconName' type='s' access='read'/>"
    "    <property name='AttentionIconPixmap' type='a(iiay)' access='read'/>"
    "    <property name='AttentionMovieName' type='s' access='read'/>"
    "    <property name='ToolTip' type='(sa(iiay)ss)' access='read'/>"
    "    <property name='ItemIsMenu' type='b' access='read'/>"
    "    <property name='Menu' type='o' access='read'/>"
    "  </interface>"
    "</node>";

static const char MENU_XML[] =
    "<node>"
    "  <interface name='com.canonical.dbusmenu'>"
    "    <method name='GetLayout'>"
    "      <arg name='parentId' type='i' direction='in'/>"
    "      <arg name='recursionDepth' type='i' direction='in'/>"
    "      <arg name='propertyNames' type='as' direction='in'/>"
    "      <arg name='revision' type='u' direction='out'/>"
    "      <arg name='layout' type='(ia{sv}av)' direction='out'/>"
    "    </method>"
    "    <method name='GetGroupProperties'>"
    "      <arg name='ids' type='ai' direction='in'/>"
    "      <arg name='propertyNames' type='as' direction='in'/>"
    "      <arg name='properties' type='a(ia{sv})' direction='out'/>"
    "    </method>"
    "    <method name='GetProperty'>"
    "      <arg name='id' type='i' direction='in'/>"
    "      <arg name='name' type='s' direction='in'/>"
    "      <arg name='value' type='v' direction='out'/>"
    "    </method>"
    "    <method name='Event'>"
    "      <arg name='id' type='i' direction='in'/>"
    "      <arg name='eventId' type='s' direction='in'/>"
    "      <arg name='data' type='v' direction='in'/>"
    "      <arg name='timestamp' type='u' direction='in'/>"
    "    </method>"
    "    <method name='EventGroup'>"
    "      <arg name='events' type='a(isvu)' direction='in'/>"
    "      <arg name='idErrors' type='ai' direction='out'/>"
    "    </method>"
    "    <method name='AboutToShow'>"
    "      <arg name='id' type='i' direction='in'/>"
    "      <arg name='needUpdate' type='b' direction='out'/>"
    "    </method>"
    "    <method name='AboutToShowGroup'>"
    "      <arg name='ids' type='ai' direction='in'/>"
    "      <arg name='updatesNeeded' type='ai' direction='out'/>"
    "      <arg name='idErrors' type='ai' direction='out'/>"
    "    </method>"
    "    <signal name='ItemsPropertiesUpdated'>"
    "      <arg name='updatedProps' type='a(ia{sv})'/>"
    "      <arg name='removedProps' type='a(ias)'/>"
    "    </signal>"
    "    <signal name='LayoutUpdated'>"
    "      <arg name='revision' type='u'/>"
    "      <arg name='parent' type='i'/>"
    "    </signal>"
    "    <signal name='ItemActivationRequested'>"
    "      <arg name='id' type='i'/>"
    "      <arg name='timestamp' type='u'/>"
    "    </signal>"
    "    <property name='Version' type='u' access='read'/>"
    "    <property name='TextDirection' type='s' access='read'/>"
    "    <property name='Status' type='s' access='read'/>"
    "    <property name='IconThemePath' type='as' access='read'/>"
    "  </interface>"
    "</node>";

static void sni_method_call(GDBusConnection *conn, const gchar *sender, const gchar *obj_path,
                            const gchar *iface, const gchar *method, GVariant *params,
                            GDBusMethodInvocation *inv, gpointer user_data) {
    (void)conn; (void)sender; (void)obj_path; (void)iface; (void)params;
    AppState *st = (AppState *)user_data;
    if (g_strcmp0(method, "Activate") == 0) {
        spawn_tray_ui(st, "--window");
    }
    g_dbus_method_invocation_return_value(inv, NULL);
}

static GVariant *sni_get_prop(GDBusConnection *conn, const gchar *sender, const gchar *obj_path,
                              const gchar *iface, const gchar *prop, GError **error, gpointer user_data) {
    (void)conn; (void)sender; (void)obj_path; (void)iface; (void)error;
    AppState *st = (AppState *)user_data;
    if (g_strcmp0(prop, "Category") == 0) return g_variant_new_string("SystemServices");
    if (g_strcmp0(prop, "Id") == 0) return g_variant_new_string("chrome-remote-wayland");
    if (g_strcmp0(prop, "Title") == 0) return g_variant_new_string(st->title);
    if (g_strcmp0(prop, "Status") == 0) return g_variant_new_string("Active");
    if (g_strcmp0(prop, "WindowId") == 0) return g_variant_new_uint32(0);
    if (g_strcmp0(prop, "IconThemePath") == 0) return g_variant_new_string(st->icon_dir);
    if (g_strcmp0(prop, "IconName") == 0) return g_variant_new_string(st->icon_name);
    if (g_strcmp0(prop, "ItemIsMenu") == 0) return g_variant_new_boolean(TRUE);
    if (g_strcmp0(prop, "Menu") == 0) return g_variant_new_object_path("/MenuBar");
    if (g_strcmp0(prop, "OverlayIconName") == 0 || g_strcmp0(prop, "AttentionIconName") == 0 ||
        g_strcmp0(prop, "AttentionMovieName") == 0)
        return g_variant_new_string("");
    if (g_strcmp0(prop, "IconPixmap") == 0 || g_strcmp0(prop, "OverlayIconPixmap") == 0 ||
        g_strcmp0(prop, "AttentionIconPixmap") == 0) {
        GVariantBuilder b;
        g_variant_builder_init(&b, G_VARIANT_TYPE("a(iiay)"));
        return g_variant_builder_end(&b);
    }
    if (g_strcmp0(prop, "ToolTip") == 0) {
        GVariantBuilder pix;
        g_variant_builder_init(&pix, G_VARIANT_TYPE("a(iiay)"));
        return g_variant_new("(s@a(iiay)ss)", st->icon_name, g_variant_builder_end(&pix),
                             "ChromeRemoteWayland", st->tooltip_sub);
    }
    return NULL;
}

static void menu_method_call(GDBusConnection *conn, const gchar *sender, const gchar *obj_path,
                             const gchar *iface, const gchar *method, GVariant *params,
                             GDBusMethodInvocation *inv, gpointer user_data) {
    (void)conn; (void)sender; (void)obj_path; (void)iface;
    AppState *st = (AppState *)user_data;

    if (g_strcmp0(method, "GetLayout") == 0) {
        gint32 parent_id = 0, depth = -1;
        GVariant *prop_names = NULL;
        g_variant_get(params, "(ii@as)", &parent_id, &depth, &prop_names);
        g_variant_unref(prop_names);
        GVariant *layout = build_menu_layout(st, parent_id);
        g_dbus_method_invocation_return_value(inv, g_variant_new("(u@(ia{sv}av))", st->menu_revision, layout));
        return;
    }
    if (g_strcmp0(method, "AboutToShow") == 0) {
        gint32 id = 0;
        g_variant_get(params, "(i)", &id);
        if (id == 0) {
            if (g_strcmp0(st->host_active, "active") == 0 && !st->monitor_name[0]) {
                probe_monitor_once(st);
            }
            reload_local_files(st);
            compute_presentation(st);
            st->menu_revision++;
            g_dbus_method_invocation_return_value(inv, g_variant_new("(b)", TRUE));
        } else {
            g_dbus_method_invocation_return_value(inv, g_variant_new("(b)", FALSE));
        }
        return;
    }
    if (g_strcmp0(method, "AboutToShowGroup") == 0) {
        GVariantBuilder upd, errs;
        g_variant_builder_init(&upd, G_VARIANT_TYPE("ai"));
        g_variant_builder_init(&errs, G_VARIANT_TYPE("ai"));
        reload_local_files(st);
        compute_presentation(st);
        st->menu_revision++;
        g_variant_builder_add(&upd, "i", (gint32)0);
        g_dbus_method_invocation_return_value(inv, g_variant_new("(@ai@ai)",
                                                                 g_variant_builder_end(&upd),
                                                                 g_variant_builder_end(&errs)));
        return;
    }
    if (g_strcmp0(method, "Event") == 0) {
        gint32 id = 0;
        const char *event_id = NULL;
        GVariant *data = NULL;
        guint32 ts = 0;
        g_variant_get(params, "(i&svu)", &id, &event_id, &data, &ts);
        if (g_strcmp0(event_id, "clicked") == 0) {
            handle_menu_click(st, id);
        }
        if (data) g_variant_unref(data);
        g_dbus_method_invocation_return_value(inv, NULL);
        return;
    }
    if (g_strcmp0(method, "EventGroup") == 0) {
        GVariantIter *iter = NULL;
        g_variant_get(params, "(a(isvu))", &iter);
        gint32 id = 0;
        const char *ev = NULL;
        GVariant *data = NULL;
        guint32 ts = 0;
        while (g_variant_iter_loop(iter, "(i&svu)", &id, &ev, &data, &ts)) {
            if (g_strcmp0(ev, "clicked") == 0) handle_menu_click(st, id);
        }
        g_variant_iter_free(iter);
        GVariantBuilder errs;
        g_variant_builder_init(&errs, G_VARIANT_TYPE("ai"));
        g_dbus_method_invocation_return_value(inv, g_variant_new("(@ai)", g_variant_builder_end(&errs)));
        return;
    }
    if (g_strcmp0(method, "GetGroupProperties") == 0) {
        GVariantBuilder out;
        g_variant_builder_init(&out, G_VARIANT_TYPE("a(ia{sv})"));
        g_dbus_method_invocation_return_value(inv, g_variant_new("(@a(ia{sv}))", g_variant_builder_end(&out)));
        return;
    }
    if (g_strcmp0(method, "GetProperty") == 0) {
        g_dbus_method_invocation_return_value(inv, g_variant_new("(v)", g_variant_new_string("")));
        return;
    }
    g_dbus_method_invocation_return_value(inv, NULL);
}

static GVariant *menu_get_prop(GDBusConnection *conn, const gchar *sender, const gchar *obj_path,
                               const gchar *iface, const gchar *prop, GError **error, gpointer user_data) {
    (void)conn; (void)sender; (void)obj_path; (void)iface; (void)error;
    AppState *st = (AppState *)user_data;
    if (g_strcmp0(prop, "Version") == 0) return g_variant_new_uint32(3);
    if (g_strcmp0(prop, "TextDirection") == 0) return g_variant_new_string("ltr");
    if (g_strcmp0(prop, "Status") == 0) return g_variant_new_string("normal");
    if (g_strcmp0(prop, "IconThemePath") == 0) {
        const char *paths[2] = { st->icon_dir, NULL };
        return g_variant_new_strv(paths, 1);
    }
    return NULL;
}

static const GDBusInterfaceVTable SNI_VTABLE = { sni_method_call, sni_get_prop, NULL, {0} };
static const GDBusInterfaceVTable MENU_VTABLE = { menu_method_call, menu_get_prop, NULL, {0} };

/* ---------- Event callbacks (100% event-driven, ZERO polling) ---------- */

static void register_with_watcher(AppState *st) {
    if (!st->bus) return;
    g_dbus_connection_call(
        st->bus,
        "org.kde.StatusNotifierWatcher",
        "/StatusNotifierWatcher",
        "org.kde.StatusNotifierWatcher",
        "RegisterStatusNotifierItem",
        g_variant_new("(s)", "/StatusNotifierItem"),
        NULL, G_DBUS_CALL_FLAGS_NONE, 3000, NULL, NULL, NULL);
}

static void on_watcher_appeared(GDBusConnection *conn, const gchar *name,
                                const gchar *owner, gpointer user_data) {
    (void)conn; (void)name; (void)owner;
    register_with_watcher((AppState *)user_data);
}

static void on_systemd_signal(GDBusConnection *conn, const gchar *sender, const gchar *obj_path,
                              const gchar *iface, const gchar *sig, GVariant *params, gpointer user_data) {
    (void)conn; (void)sender; (void)iface; (void)sig; (void)params;
    AppState *st = (AppState *)user_data;
    if (g_strcmp0(sig, "UnitFilesChanged") == 0 ||
        g_strcmp0(obj_path, st->host_unit_path) == 0 ||
        g_strcmp0(obj_path, st->wd_timer_path) == 0 ||
        g_strcmp0(obj_path, st->tray_unit_path) == 0) {
        refresh_systemd_units(st);
        reload_local_files(st);
        recompute_and_emit(st);
    }
}

static gboolean on_fs_debounce(gpointer user_data) {
    AppState *st = (AppState *)user_data;
    st->fs_debounce_id = 0;
    reload_local_files(st);
    recompute_and_emit(st);
    return G_SOURCE_REMOVE;
}

static void on_dir_changed(GFileMonitor *mon, GFile *file, GFile *other,
                           GFileMonitorEvent ev, gpointer user_data) {
    (void)mon; (void)file; (void)other; (void)ev;
    AppState *st = (AppState *)user_data;
    if (!st->fs_debounce_id) {
        st->fs_debounce_id = g_timeout_add(300, on_fs_debounce, st);
    }
}

static gboolean on_initial_update_check(gpointer user_data) {
    AppState *st = (AppState *)user_data;
    if (st->check_updates) spawn_cli(st, "check-update", "--quiet");
    return G_SOURCE_REMOVE;
}

static gboolean on_periodic_update_check(gpointer user_data) {
    AppState *st = (AppState *)user_data;
    if (st->check_updates) spawn_cli(st, "check-update", "--quiet");
    return G_SOURCE_CONTINUE;
}

static gboolean on_sig_quit(gpointer user_data) {
    AppState *st = (AppState *)user_data;
    if (st->loop) g_main_loop_quit(st->loop);
    return G_SOURCE_REMOVE;
}

static gboolean on_sig_setup(gpointer user_data) {
    spawn_tray_ui((AppState *)user_data, "--setup");
    return G_SOURCE_CONTINUE;
}

static gboolean on_sig_window(gpointer user_data) {
    spawn_tray_ui((AppState *)user_data, "--window");
    return G_SOURCE_CONTINUE;
}

static int acquire_lock(void) {
    char *path = g_strdup_printf("/run/user/%u/crd-wayland-tray.lock", (unsigned)getuid());
    int fd = open(path, O_CREAT | O_RDWR | O_CLOEXEC, 0600);
    g_free(path);
    if (fd < 0) return -1;
    if (flock(fd, LOCK_EX | LOCK_NB) < 0) {
        close(fd);
        return -1;
    }
    if (ftruncate(fd, 0) == 0) {
        char pid_s[32];
        int n = g_snprintf(pid_s, sizeof(pid_s), "%d\n", (int)getpid());
        (void)write(fd, pid_s, (size_t)n);
    }
    return fd;
}

static char *resolve_self_dir(void) {
    char buf[4096];
    ssize_t n = readlink("/proc/self/exe", buf, sizeof(buf) - 1);
    if (n > 0) {
        buf[n] = '\0';
        return g_path_get_dirname(buf);
    }
    return g_build_filename(g_get_home_dir(), ".local/lib/crd-wayland-monitor", NULL);
}

int main(int argc, char **argv) {
    bool open_setup = false, open_window = false;
    for (int i = 1; i < argc; i++) {
        if (g_strcmp0(argv[i], "--setup") == 0) open_setup = true;
        else if (g_strcmp0(argv[i], "--window") == 0) open_window = true;
        else if (g_strcmp0(argv[i], "--version") == 0) {
            g_print("ChromeRemoteWayland crd-tray %s\n", APP_VERSION);
            return 0;
        }
    }

    int lock_fd = acquire_lock();
    if (lock_fd < 0) {
        char *lock_path = g_strdup_printf("/run/user/%u/crd-wayland-tray.lock", (unsigned)getuid());
        char *txt = NULL;
        if (g_file_get_contents(lock_path, &txt, NULL, NULL)) {
            pid_t pid = (pid_t)atoi(txt);
            if (pid > 1) {
                if (open_setup) kill(pid, SIGUSR1);
                else if (open_window) kill(pid, SIGUSR2);
            }
            g_free(txt);
        }
        g_free(lock_path);
        return 0;
    }

    AppState st;
    memset(&st, 0, sizeof(st));
    st.lock_fd = lock_fd;
    st.clients = g_ptr_array_new_with_free_func(client_free);
    st.root_dir = resolve_self_dir();
    st.icon_dir = g_build_filename(st.root_dir, "icons", NULL);
    const char *xdg_state = g_getenv("XDG_STATE_HOME");
    st.state_dir = xdg_state && *xdg_state
                       ? g_build_filename(xdg_state, "crd-wayland-monitor", NULL)
                       : g_build_filename(g_get_home_dir(), ".local/state/crd-wayland-monitor", NULL);
    st.crd_config_dir = g_build_filename(g_get_home_dir(), ".config/chrome-remote-desktop", NULL);

    const char *desk = g_getenv("XDG_CURRENT_DESKTOP");
    if (desk && g_ascii_strcasecmp(desk, "") != 0 &&
        (strstr(desk, "GNOME") || strstr(desk, "gnome"))) {
        st.portal_name = g_strdup("GNOME");
        st.desktop_id = g_strdup("gnome");
    } else if (desk && (strstr(desk, "KDE") || strstr(desk, "kde") || strstr(desk, "Plasma"))) {
        st.portal_name = g_strdup("KDE");
        st.desktop_id = g_strdup("kde");
    } else {
        st.portal_name = g_strdup("Wayland");
        st.desktop_id = g_strdup("wayland");
    }

    GError *err = NULL;
    st.bus = g_bus_get_sync(G_BUS_TYPE_SESSION, NULL, &err);
    if (!st.bus) {
        g_printerr("crd-tray: could not connect to session D-Bus: %s\n", err ? err->message : "unknown");
        g_clear_error(&err);
        close(lock_fd);
        return 1;
    }

    /* Subscribe to systemd user manager signals (zero polling!) */
    g_dbus_connection_call_sync(
        st.bus, "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
        "org.freedesktop.systemd1.Manager", "Subscribe", NULL, NULL,
        G_DBUS_CALL_FLAGS_NONE, 3000, NULL, NULL);

    st.host_unit_path = systemd_load_unit(&st, HOST_UNIT);
    st.wd_timer_path = systemd_load_unit(&st, WATCHDOG_TIMER);
    st.tray_unit_path = systemd_load_unit(&st, TRAY_UNIT);

    reload_local_files(&st);
    refresh_systemd_units(&st);
    probe_monitor_once(&st);
    compute_presentation(&st);

    /* Export org.kde.StatusNotifierItem and com.canonical.dbusmenu */
    GDBusNodeInfo *sni_info = g_dbus_node_info_new_for_xml(SNI_XML, &err);
    g_assert_no_error(err);
    GDBusNodeInfo *menu_info = g_dbus_node_info_new_for_xml(MENU_XML, &err);
    g_assert_no_error(err);

    st.sni_reg_id = g_dbus_connection_register_object(
        st.bus, "/StatusNotifierItem", sni_info->interfaces[0], &SNI_VTABLE, &st, NULL, &err);
    g_assert_no_error(err);
    st.menu_reg_id = g_dbus_connection_register_object(
        st.bus, "/MenuBar", menu_info->interfaces[0], &MENU_VTABLE, &st, NULL, &err);
    g_assert_no_error(err);

    g_dbus_node_info_unref(sni_info);
    g_dbus_node_info_unref(menu_info);

    st.watcher_watch_id = g_bus_watch_name_on_connection(
        st.bus, "org.kde.StatusNotifierWatcher", G_BUS_NAME_WATCHER_FLAGS_NONE,
        on_watcher_appeared, NULL, &st, NULL);

    st.systemd_props_sub_id = g_dbus_connection_signal_subscribe(
        st.bus, "org.freedesktop.systemd1", "org.freedesktop.DBus.Properties", "PropertiesChanged",
        NULL, "org.freedesktop.systemd1.Unit", G_DBUS_SIGNAL_FLAGS_NONE,
        on_systemd_signal, &st, NULL);
    st.systemd_mgr_sub_id = g_dbus_connection_signal_subscribe(
        st.bus, "org.freedesktop.systemd1", "org.freedesktop.systemd1.Manager", "UnitFilesChanged",
        "/org/freedesktop/systemd1", NULL, G_DBUS_SIGNAL_FLAGS_NONE,
        on_systemd_signal, &st, NULL);

    /* Kernel inotify file watches on state & CRD config dirs */
    g_mkdir_with_parents(st.state_dir, 0700);
    GFile *sf = g_file_new_for_path(st.state_dir);
    st.state_mon = g_file_monitor_directory(sf, G_FILE_MONITOR_NONE, NULL, NULL);
    if (st.state_mon) g_signal_connect(st.state_mon, "changed", G_CALLBACK(on_dir_changed), &st);
    g_object_unref(sf);

    g_mkdir_with_parents(st.crd_config_dir, 0700);
    GFile *cf = g_file_new_for_path(st.crd_config_dir);
    st.crd_mon = g_file_monitor_directory(cf, G_FILE_MONITOR_NONE, NULL, NULL);
    if (st.crd_mon) g_signal_connect(st.crd_mon, "changed", G_CALLBACK(on_dir_changed), &st);
    g_object_unref(cf);

    /* Rare 6-hour background update check (0% CPU in between) */
    g_timeout_add_seconds(20, on_initial_update_check, &st);
    g_timeout_add_seconds(UPDATE_INTERVAL_SEC, on_periodic_update_check, &st);

    g_unix_signal_add(SIGINT, on_sig_quit, &st);
    g_unix_signal_add(SIGTERM, on_sig_quit, &st);
    g_unix_signal_add(SIGUSR1, on_sig_setup, &st);
    g_unix_signal_add(SIGUSR2, on_sig_window, &st);

    if (open_window) spawn_tray_ui(&st, "--window");
    if (open_setup) spawn_tray_ui(&st, "--setup");

    st.loop = g_main_loop_new(NULL, FALSE);
    g_main_loop_run(st.loop);

    /* Clean shutdown */
    close_journal(&st);
    if (st.fs_debounce_id) g_source_remove(st.fs_debounce_id);
    if (st.monitor_probe_id) g_source_remove(st.monitor_probe_id);
    if (st.state_mon) g_object_unref(st.state_mon);
    if (st.crd_mon) g_object_unref(st.crd_mon);
    if (st.watcher_watch_id) g_bus_unwatch_name(st.watcher_watch_id);
    if (st.systemd_props_sub_id) g_dbus_connection_signal_unsubscribe(st.bus, st.systemd_props_sub_id);
    if (st.systemd_mgr_sub_id) g_dbus_connection_signal_unsubscribe(st.bus, st.systemd_mgr_sub_id);
    if (st.sni_reg_id) g_dbus_connection_unregister_object(st.bus, st.sni_reg_id);
    if (st.menu_reg_id) g_dbus_connection_unregister_object(st.bus, st.menu_reg_id);
    g_object_unref(st.bus);
    g_main_loop_unref(st.loop);
    g_ptr_array_free(st.clients, TRUE);
    g_free(st.root_dir);
    g_free(st.icon_dir);
    g_free(st.state_dir);
    g_free(st.crd_config_dir);
    g_free(st.portal_name);
    g_free(st.desktop_id);
    g_free(st.host_unit_path);
    g_free(st.wd_timer_path);
    g_free(st.tray_unit_path);
    close(lock_fd);
    return 0;
}

#else /* SELF_TEST */

int main(void) {
    AppState st;
    memset(&st, 0, sizeof(st));
    st.clients = g_ptr_array_new_with_free_func(client_free);

    char email[128], route[64];
    /* Pre-auth line must be ignored */
    g_assert_cmpuint(parse_client_log_line(&st, 100.0, "Client connected: pre@example.com/ftl_0", email, sizeof(email), route, sizeof(route)), ==, 0);
    g_assert_cmpuint(st.clients->len, ==, 0);

    /* Authenticated client */
    g_assert_cmpuint(parse_client_log_line(&st, 101.0, "Client authenticated: alice@example.com/chromoting_ftl_abc", email, sizeof(email), route, sizeof(route)), ==, 1);
    g_assert_cmpstr(email, ==, "alice@example.com");
    g_assert_cmpuint(st.clients->len, ==, 1);

    /* Channel IP / route update */
    g_assert_cmpuint(parse_client_log_line(&st, 102.0, "Channel IP for client: alice@example.com/chromoting_ftl_abc ip='198.51.100.1:2000' connection='relay'", email, sizeof(email), route, sizeof(route)), ==, 4);
    g_assert_cmpstr(route, ==, "relay");

    /* Access denied */
    g_assert_cmpuint(parse_client_log_line(&st, 103.0, "Access denied for client: bad@example.com/chromoting_ftl_bad", email, sizeof(email), route, sizeof(route)), ==, 8);
    g_assert_cmpstr(st.last_denied_email, ==, "bad@example.com");
    g_assert_cmpuint(st.clients->len, ==, 1);

    /* Disconnect clears client */
    g_assert_cmpuint(parse_client_log_line(&st, 110.0, "Client disconnected: alice@example.com/chromoting_ftl_abc; error = OK", email, sizeof(email), route, sizeof(route)), ==, 2);
    g_assert_cmpuint(st.clients->len, ==, 0);

    /* JSON helpers + semver + hex */
    const char *sample = "{\"notify_connections\": false, \"total_recoveries\": 3, \"latest_version\": \"2.2.0\"}";
    bool bval = true;
    int64_t ival = 0;
    char sval[32] = "";
    g_assert_true(json_get_bool(sample, "notify_connections", &bval));
    g_assert_false(bval);
    g_assert_true(json_get_int64(sample, "total_recoveries", &ival));
    g_assert_cmpint(ival, ==, 3);
    g_assert_true(json_get_string(sample, "latest_version", sval, sizeof(sval)));
    g_assert_cmpstr(sval, ==, "2.2.0");
    g_assert_cmpint(compare_semver("2.2.0", "2.1.0"), >, 0);
    g_assert_cmpint(compare_semver("2.1.0", "2.1.0"), ==, 0);

    uint8_t raw[4] = { 0xfe, 0xb4, 0x08, 0x00 };
    char hex[16];
    format_bytes_hex(raw, 4, hex, sizeof(hex));
    g_assert_cmpstr(hex, ==, "feb40800");

    g_ptr_array_free(st.clients, TRUE);
    g_print("PASS: crd-tray C daemon parser, JSON helpers, semver, and hex ID self-test\n");
    return 0;
}

#endif

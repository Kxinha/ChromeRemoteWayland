#define _GNU_SOURCE
#include <gio/gio.h>
#include <gio/gunixfdlist.h>
#include <spa/param/format.h>
#include <spa/param/param.h>
#include <spa/param/video/format.h>
#include <spa/pod/builder.h>
#include <spa/pod/iter.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <stdint.h>
#include <sys/stat.h>
#include <unistd.h>
#include <string.h>

/* ChromeRemoteWayland portal & PipeWire helper (MIT License).
 * Originally based on Nyvrane/crd-wayland-monitor.
 *
 * Only the explicitly preloaded Chrome Remote Desktop host process is affected.
 * Authentication, transport, and input injection remain implemented by Google's
 * unmodified binary.
 *
 * Additions in ChromeRemoteWayland:
 *  - Multi-monitor PipeWire deadlock fix: CRD hands one portal PipeWire socket
 *    (dup'ed) to every monitor stream, so several PipeWire clients talk over
 *    one connection. Each stream now gets its own OpenPipeWireRemote socket.
 *  - Optional single display mode (CRD_MONITOR_NUMBER).
 *  - PipeWire fixed-size format relaxation via dlopen("libpipewire-0.3.so.0")
 *    to prevent KWin "no more input formats" failures on client resize-to-fit.
 */
static GMutex lock;
static char *start_path;
static char *rd_session;
static GDBusConnection *rd_connection;
static const char *token_path(void) { return g_getenv("CRD_MONITOR_TOKEN_FILE"); }

static char *read_token(void) {
    const char *path = token_path();
    if (!path) return NULL;
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) return NULL;
    struct stat st;
    if (fstat(fd, &st) || st.st_uid != getuid() || (st.st_mode & 077) ||
        !S_ISREG(st.st_mode) || st.st_size < 1 || st.st_size > 4096) {
        close(fd); return NULL;
    }
    char *value = g_malloc(st.st_size + 1);
    ssize_t count = read(fd, value, st.st_size);
    close(fd);
    if (count != st.st_size) { g_free(value); return NULL; }
    value[count] = 0;
    return value;
}

static void save_token(const char *value) {
    const char *path = token_path();
    if (!path || !value || !*value) return;
    GError *error = NULL;
    if (!g_file_set_contents_full(path, value, -1,
            G_FILE_SET_CONTENTS_CONSISTENT | G_FILE_SET_CONTENTS_DURABLE,
            0600, &error)) {
        g_warning("crd-monitor: permission token could not be saved: %s", error->message);
        g_clear_error(&error);
    } else {
        g_message("crd-monitor: persistent portal permission saved");
    }
}

static void save_stream_list(GVariant *streams) {
    const char *path = g_getenv("CRD_MONITOR_STREAMS_FILE");
    if (!path) return;
    GString *text = g_string_new(NULL);
    gsize count = g_variant_n_children(streams);
    for (gsize i = 0; i < count; i++) {
        guint node; GVariant *props;
        g_variant_get_child(streams, i, "(u@a{sv})", &node, &props);
        const char *name = NULL;
        gint32 x = 0, y = 0, w = 0, h = 0;
        gboolean has_pos = g_variant_lookup(props, "position", "(ii)", &x, &y);
        gboolean has_size = g_variant_lookup(props, "size", "(ii)", &w, &h);
        g_variant_lookup(props, "mapping_id", "&s", &name);
        g_string_append_printf(text, "%zu\t%s", i + 1, name && *name ? name : "screen");
        if (has_size) g_string_append_printf(text, "\t%dx%d", w, h);
        if (has_pos) g_string_append_printf(text, "\t%d,%d", x, y);
        g_string_append_c(text, '\n');
        g_variant_unref(props);
    }
    g_file_set_contents_full(path, text->str, text->len, G_FILE_SET_CONTENTS_CONSISTENT, 0600, NULL);
    g_string_free(text, TRUE);
}

static GDBusMessage *select_streams(GDBusMessage *message, guint code, GVariant *results) {
    GVariant *streams = g_variant_lookup_value(results, "streams", G_VARIANT_TYPE("a(ua{sv})"));
    if (!streams) return message;
    gsize count = g_variant_n_children(streams);
    save_stream_list(streams);
    const char *number = g_getenv("CRD_MONITOR_NUMBER");
    guint64 selected = 0;
    if (number && !g_ascii_string_to_unsigned(number, 10, 1, 64, &selected, NULL)) selected = 0;
    if (!selected || count <= 1) {
        g_message("crd-monitor: sharing %zu display(s); pick one in the Chrome Remote Desktop side panel",
                  (size_t)count);
        g_variant_unref(streams);
        return message;
    }
    if (selected > count) {
        /* A monitor was unplugged: keep the host usable instead of failing. */
        g_warning("crd-monitor: display %s not present (%zu screens); sharing all of them",
                  number, (size_t)count);
        g_variant_unref(streams);
        return message;
    }
    GError *error = NULL;
    GDBusMessage *copy = g_dbus_message_copy(message, &error);
    if (!copy) {
        g_warning("crd-monitor: failed to copy portal response message: %s",
                  error ? error->message : "unknown");
        g_clear_error(&error);
        g_variant_unref(streams);
        return message;
    }
    GVariant *chosen = g_variant_get_child_value(streams, selected - 1);
    GVariantBuilder arr;
    g_variant_builder_init(&arr, G_VARIANT_TYPE("a(ua{sv})"));
    g_variant_builder_add_value(&arr, chosen);
    g_variant_unref(chosen);
    g_variant_unref(streams);

    GVariantDict dict;
    g_variant_dict_init(&dict, results);
    g_variant_dict_insert_value(&dict, "streams", g_variant_builder_end(&arr));
    g_dbus_message_set_body(copy, g_variant_new("(u@a{sv})", code, g_variant_dict_end(&dict)));
    g_object_unref(message);
    g_message("crd-monitor: sharing only display %" G_GUINT64_FORMAT " of %zu",
              selected, (size_t)count);
    return copy;
}

/* Returns a new PipeWire socket for the running RemoteDesktop session, or -1. */
G_GNUC_UNUSED static int open_private_remote(void) {
    g_mutex_lock(&lock);
    GDBusConnection *connection = rd_connection ? g_object_ref(rd_connection) : NULL;
    char *session = g_strdup(rd_session);
    g_mutex_unlock(&lock);
    int fd = -1;
    if (connection && session) {
        GUnixFDList *fds = NULL;
        GError *error = NULL;
        GVariant *reply = g_dbus_connection_call_with_unix_fd_list_sync(connection,
            "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
            "org.freedesktop.portal.ScreenCast", "OpenPipeWireRemote",
            g_variant_new("(oa{sv})", session, NULL), G_VARIANT_TYPE("(h)"),
            G_DBUS_CALL_FLAGS_NONE, 5000, NULL, &fds, NULL, &error);
        if (reply) {
            gint32 handle = -1;
            g_variant_get(reply, "(h)", &handle);
            fd = fds ? g_unix_fd_list_get(fds, handle, &error) : -1;
            g_variant_unref(reply);
        }
        if (fd < 0)
            g_warning("crd-monitor: could not open a separate PipeWire connection: %s",
                      error ? error->message : "no fd");
        g_clear_error(&error);
        g_clear_object(&fds);
    }
    g_clear_object(&connection);
    g_free(session);
    return fd;
}

static GDBusMessage *observe_response(GDBusConnection *connection,
        GDBusMessage *message, gboolean incoming, gpointer data) {
    (void)connection; (void)data;
    if (!incoming || g_dbus_message_get_message_type(message) != G_DBUS_MESSAGE_TYPE_SIGNAL ||
        g_strcmp0(g_dbus_message_get_interface(message), "org.freedesktop.portal.Request") ||
        g_strcmp0(g_dbus_message_get_member(message), "Response")) return message;
    g_mutex_lock(&lock);
    gboolean matches = start_path && !g_strcmp0(start_path, g_dbus_message_get_path(message));
    g_mutex_unlock(&lock);
    GVariant *body = g_dbus_message_get_body(message);
    if (!matches || !body || !g_variant_is_of_type(body, G_VARIANT_TYPE("(ua{sv})"))) return message;
    guint code; GVariant *results;
    g_variant_get(body, "(u@a{sv})", &code, &results);
    if (code == 0) {
        const char *token = NULL;
        if (g_variant_lookup(results, "restore_token", "&s", &token)) save_token(token);
        else g_message("crd-monitor: session approved; portal returned no persistent token");
        message = select_streams(message, code, results);
    } else g_message("crd-monitor: portal permission was not granted (response %u)", code);
    g_variant_unref(results);
    return message;
}

static GVariant *transform(GDBusConnection *connection, const char *destination,
        const char *object_path, const char *interface, const char *method,
        GVariant *parameters) {
    if (g_strcmp0(destination, "org.freedesktop.portal.Desktop") ||
        g_strcmp0(object_path, "/org/freedesktop/portal/desktop") ||
        !parameters || !interface || !method) return NULL;
    gboolean devices = !strcmp(interface, "org.freedesktop.portal.RemoteDesktop") && !strcmp(method, "SelectDevices");
    gboolean sources = !strcmp(interface, "org.freedesktop.portal.ScreenCast") && !strcmp(method, "SelectSources");
    gboolean start = !strcmp(interface, "org.freedesktop.portal.RemoteDesktop") && !strcmp(method, "Start");
    if (!devices && !sources && !start) return NULL;
    const char *signature = start ? "(osa{sv})" : "(oa{sv})";
    if (!g_variant_is_of_type(parameters, G_VARIANT_TYPE(signature))) return NULL;
    if (connection) {
        g_mutex_lock(&lock);
        if (!g_object_get_data(G_OBJECT(connection), "crd-monitor-filter")) {
            guint id = g_dbus_connection_add_filter(connection, observe_response, NULL, NULL);
            g_object_set_data(G_OBJECT(connection), "crd-monitor-filter", GUINT_TO_POINTER(id));
        }
        g_mutex_unlock(&lock);
    }
    GVariant *options = g_variant_get_child_value(parameters, start ? 2 : 1);
    if (start) {
        const char *token = NULL;
        const char *session_path = NULL;
        g_variant_get_child(parameters, 0, "&o", &session_path);
        g_mutex_lock(&lock);
        g_free(rd_session);
        rd_session = g_strdup(session_path);
        if (connection) g_set_object(&rd_connection, connection);
        g_mutex_unlock(&lock);
        const char *unique = connection ? g_dbus_connection_get_unique_name(connection) : ":1.42";
        if (unique && g_variant_lookup(options, "handle_token", "&s", &token)) {
            char *sender = g_strdup(unique + 1);
            for (char *p = sender; *p; p++) if (*p == '.') *p = '_';
            g_mutex_lock(&lock);
            g_free(start_path);
            start_path = g_strdup_printf("/org/freedesktop/portal/desktop/request/%s/%s", sender, token);
            g_mutex_unlock(&lock);
            g_free(sender);
        }
        g_variant_unref(options);
        return NULL;
    }
    GVariantDict dict;
    g_variant_dict_init(&dict, options);
    if (devices) {
        g_variant_dict_insert(&dict, "persist_mode", "u", 2u);
        char *token = read_token();
        if (token) {
            g_variant_dict_insert(&dict, "restore_token", "s", token);
            g_free(token);
            g_message("crd-monitor: restoring saved portal permission");
        } else g_message("crd-monitor: requesting initial persistent portal permission");
    } else {
        /* Physical monitor only: no virtual monitor and no separate session.
         * Per XDG Desktop Portal spec (strictly enforced by xdg-desktop-portal-gnome),
         * combined RemoteDesktop+ScreenCast sessions must only pass persist_mode and
         * restore_token on RemoteDesktop.SelectDevices, never on ScreenCast.SelectSources.
         */
        g_variant_dict_remove(&dict, "persist_mode");
        g_variant_dict_remove(&dict, "restore_token");
        g_variant_dict_insert(&dict, "types", "u", 1u);
        /* xdg-desktop-portal-kde merges every screen into one "workspace" stream
         * without position or mapping_id when multiple is false; the pointer then
         * cannot be mapped. Ask for one stream per physical monitor instead. */
        g_variant_dict_insert(&dict, "multiple", "b", TRUE);
        g_message("crd-monitor: requesting one stream per physical monitor");
    }
    GVariant *session = g_variant_get_child_value(parameters, 0);
    GVariant *result = g_variant_ref_sink(g_variant_new("(@o@a{sv})", session, g_variant_dict_end(&dict)));
    g_variant_unref(options);
    return result;
}

static gboolean pod_has_fixed_video_size(const struct spa_pod *pod, struct spa_rectangle *out_rect) {
    if (!pod || !spa_pod_is_object_type(pod, SPA_TYPE_OBJECT_Format) ||
        !spa_pod_is_object_id(pod, SPA_PARAM_EnumFormat)) {
        return FALSE;
    }
    const struct spa_pod_prop *prop =
        spa_pod_object_find_prop((const struct spa_pod_object *)pod, NULL, SPA_FORMAT_VIDEO_size);
    if (!prop || prop->value.type != SPA_TYPE_Rectangle) {
        return FALSE;
    }
    if (out_rect) {
        (void)spa_pod_get_rectangle(&prop->value, out_rect);
    }
    return TRUE;
}

static gboolean relax_fixed_video_sizes(const struct spa_pod **params, uint32_t n_params,
        const struct spa_pod ***out_params, uint8_t **out_buf) {
    if (!params || n_params == 0) return FALSE;
    size_t total = 0;
    uint32_t fixed_count = 0;
    struct spa_rectangle sample = {0, 0};
    for (uint32_t i = 0; i < n_params; i++) {
        if (!params[i]) continue;
        if (pod_has_fixed_video_size(params[i], fixed_count == 0 ? &sample : NULL)) {
            fixed_count++;
            total += SPA_POD_SIZE(params[i]) + 128;
        }
    }
    if (fixed_count == 0) return FALSE;

    size_t cap = total + 4096;
    uint8_t *buf = g_malloc(cap);
    const struct spa_pod **rewritten = g_malloc(sizeof(*rewritten) * n_params);
    struct spa_pod_builder b = SPA_POD_BUILDER_INIT(buf, (uint32_t)cap);

    for (uint32_t i = 0; i < n_params; i++) {
        if (!pod_has_fixed_video_size(params[i], NULL)) {
            rewritten[i] = params[i];
            continue;
        }
        uint32_t start = b.state.offset;
        struct spa_pod_frame obj_frame;
        spa_pod_builder_push_object(&b, &obj_frame,
            SPA_POD_OBJECT_TYPE(params[i]), SPA_POD_OBJECT_ID(params[i]));
        const struct spa_pod_object *obj = (const struct spa_pod_object *)params[i];
        const struct spa_pod_prop *prop;
        SPA_POD_OBJECT_FOREACH(obj, prop) {
            if (prop->key == SPA_FORMAT_VIDEO_size && prop->value.type == SPA_TYPE_Rectangle) {
                struct spa_pod_frame choice_frame;
                spa_pod_builder_prop(&b, SPA_FORMAT_VIDEO_size, prop->flags);
                spa_pod_builder_push_choice(&b, &choice_frame, SPA_CHOICE_Range, 0);
                spa_pod_builder_rectangle(&b, 1, 1);
                spa_pod_builder_rectangle(&b, 1, 1);
                spa_pod_builder_rectangle(&b, UINT32_MAX, UINT32_MAX);
                spa_pod_builder_pop(&b, &choice_frame);
            } else {
                spa_pod_builder_prop(&b, prop->key, prop->flags);
                spa_pod_builder_primitive(&b, &prop->value);
            }
        }
        if (!spa_pod_builder_pop(&b, &obj_frame)) {
            g_free(rewritten);
            g_free(buf);
            return FALSE;
        }
        rewritten[i] = (const struct spa_pod *)(buf + start);
    }

    g_message("crd-monitor: relaxed fixed PipeWire size %ux%u across %u format pod(s) for physical monitor compatibility",
              sample.width, sample.height, fixed_count);
    *out_params = rewritten;
    *out_buf = buf;
    return TRUE;
}

#ifndef SELF_TEST
int pw_stream_connect(void *stream, int direction, uint32_t target_id,
        int flags, const struct spa_pod **params, uint32_t n_params) {
    typedef int (*Function)(void *, int, uint32_t, int, const struct spa_pod **, uint32_t);
    Function real = (Function)dlsym(RTLD_NEXT, "pw_stream_connect");
    const struct spa_pod **rewritten = NULL;
    uint8_t *buf = NULL;
    gboolean changed = relax_fixed_video_sizes(params, n_params, &rewritten, &buf);
    int rc = real(stream, direction, target_id, flags, changed ? rewritten : params, n_params);
    g_free(rewritten);
    g_free(buf);
    return rc;
}

int pw_stream_update_params(void *stream,
        const struct spa_pod **params, uint32_t n_params) {
    typedef int (*Function)(void *, const struct spa_pod **, uint32_t);
    Function real = (Function)dlsym(RTLD_NEXT, "pw_stream_update_params");
    const struct spa_pod **rewritten = NULL;
    uint8_t *buf = NULL;
    gboolean changed = relax_fixed_video_sizes(params, n_params, &rewritten, &buf);
    int rc = real(stream, changed ? rewritten : params, n_params);
    g_free(rewritten);
    g_free(buf);
    return rc;
}

void *pw_context_connect_fd(void *context, int fd, void *properties, size_t user_data_size) {
    typedef void *(*Function)(void *, int, void *, size_t);
    Function real = (Function)dlsym(RTLD_NEXT, "pw_context_connect_fd");
    int own = open_private_remote();
    if (own >= 0) {
        close(fd);
        fd = own;
        g_message("crd-monitor: PipeWire stream got its own portal connection");
    }
    return real(context, fd, properties, user_data_size);
}

void *dlopen(const char *filename, int flags) {
    typedef void *(*Function)(const char *, int);
    Function real = (Function)dlsym(RTLD_NEXT, "dlopen");
    if (filename && strstr(filename, "libpipewire-0.3.so")) {
        Dl_info info;
        if (dladdr((void *)pw_stream_connect, &info) && info.dli_fname) {
            void *self = real(info.dli_fname, flags);
            if (self) return self;
        }
    }
    return real(filename, flags);
}
#endif

void g_dbus_connection_call_with_unix_fd_list(GDBusConnection *connection,
        const gchar *destination, const gchar *object_path, const gchar *interface,
        const gchar *method, GVariant *parameters, const GVariantType *reply_type,
        GDBusCallFlags flags, gint timeout, GUnixFDList *fd_list,
        GCancellable *cancellable, GAsyncReadyCallback callback, gpointer user_data) {
    typedef void (*Function)(GDBusConnection *, const gchar *, const gchar *, const gchar *,
        const gchar *, GVariant *, const GVariantType *, GDBusCallFlags, gint,
        GUnixFDList *, GCancellable *, GAsyncReadyCallback, gpointer);
    Function real = (Function)dlsym(RTLD_NEXT, "g_dbus_connection_call_with_unix_fd_list");
    GVariant *changed = transform(connection, destination, object_path, interface, method, parameters);
    real(connection, destination, object_path, interface, method, changed ? changed : parameters,
        reply_type, flags, timeout, fd_list, cancellable, callback, user_data);
    if (changed) g_variant_unref(changed);
}

void g_dbus_connection_call(GDBusConnection *connection,
        const gchar *destination, const gchar *object_path, const gchar *interface,
        const gchar *method, GVariant *parameters, const GVariantType *reply_type,
        GDBusCallFlags flags, gint timeout, GCancellable *cancellable,
        GAsyncReadyCallback callback, gpointer user_data) {
    typedef void (*Function)(GDBusConnection *, const gchar *, const gchar *, const gchar *,
        const gchar *, GVariant *, const GVariantType *, GDBusCallFlags, gint,
        GCancellable *, GAsyncReadyCallback, gpointer);
    Function real = (Function)dlsym(RTLD_NEXT, "g_dbus_connection_call");
    GVariant *changed = transform(connection, destination, object_path, interface, method, parameters);
    real(connection, destination, object_path, interface, method, changed ? changed : parameters,
        reply_type, flags, timeout, cancellable, callback, user_data);
    if (changed) g_variant_unref(changed);
}

#ifdef SELF_TEST
static GVariant *request(const char *method, const char *interface, GVariant *p) {
    return transform(NULL, "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop", interface, method, p);
}
int main(void) {
    const char *rd = "org.freedesktop.portal.RemoteDesktop";
    const char *sc = "org.freedesktop.portal.ScreenCast";
    GVariantBuilder b;
    g_variant_builder_init(&b, G_VARIANT_TYPE_VARDICT);
    g_variant_builder_add(&b, "{sv}", "types", g_variant_new_uint32(4));
    g_variant_builder_add(&b, "{sv}", "cursor_mode", g_variant_new_uint32(4));
    g_variant_builder_add(&b, "{sv}", "persist_mode", g_variant_new_uint32(2));
    g_variant_builder_add(&b, "{sv}", "restore_token", g_variant_new_string("should-be-stripped"));
    GVariant *p = g_variant_ref_sink(g_variant_new("(oa{sv})", "/session/test", &b));
    GVariant *r = request("SelectSources", sc, p);
    GVariant *o = g_variant_get_child_value(r, 1); guint v = 0;
    g_assert(g_variant_lookup(o,"types","u",&v)); g_assert_cmpuint(v,==,1);
    g_assert(g_variant_lookup(o,"cursor_mode","u",&v)); g_assert_cmpuint(v,==,4);
    g_assert_false(g_variant_lookup(o, "persist_mode", "u", &v));
    g_assert_false(g_variant_lookup(o, "restore_token", "&s", NULL));
    g_variant_unref(o); g_variant_unref(r);
    g_assert_null(request("SelectDevices", "unrelated.interface", p));
    GVariant *bad = g_variant_ref_sink(g_variant_new("(s)", "invalid"));
    g_assert_null(request("SelectDevices", rd, bad)); g_variant_unref(bad);
    r = request("SelectDevices", rd, p); o = g_variant_get_child_value(r,1);
    g_assert(g_variant_lookup(o,"persist_mode","u",&v)); g_assert_cmpuint(v,==,2);
    g_variant_unref(o); g_variant_unref(r);
    g_variant_builder_init(&b,G_VARIANT_TYPE_VARDICT);
    g_variant_builder_add(&b,"{sv}","handle_token",g_variant_new_string("test_start"));
    GVariant *s = g_variant_ref_sink(g_variant_new("(osa{sv})","/session/test","",&b));
    request("Start",rd,s);
    GDBusMessage *message = g_dbus_message_new_signal(start_path,"org.freedesktop.portal.Request","Response");
    g_variant_builder_init(&b,G_VARIANT_TYPE_VARDICT);
    g_variant_builder_add(&b,"{sv}","restore_token",g_variant_new_string("test-only-token"));
    GVariantBuilder sb;
    g_variant_builder_init(&sb, G_VARIANT_TYPE("a(ua{sv})"));
    GVariantBuilder m1; g_variant_builder_init(&m1, G_VARIANT_TYPE_VARDICT);
    g_variant_builder_add(&sb, "(ua{sv})", 117u, &m1);
    GVariantBuilder m2; g_variant_builder_init(&m2, G_VARIANT_TYPE_VARDICT);
    g_variant_builder_add(&m2, "{sv}", "mapping_id", g_variant_new_string("HDMI-A-2"));
    g_variant_builder_add(&m2, "{sv}", "size", g_variant_new("(ii)", 1920, 1080));
    g_variant_builder_add(&m2, "{sv}", "position", g_variant_new("(ii)", 1920, 0));
    g_variant_builder_add(&sb, "(ua{sv})", 119u, &m2);
    g_assert_cmpstr(rd_session, ==, "/session/test");
    g_variant_builder_add(&b, "{sv}", "streams", g_variant_builder_end(&sb));
    g_dbus_message_set_body(message,g_variant_new("(ua{sv})",0u,&b));
    g_setenv("CRD_MONITOR_NUMBER", "3", TRUE);
    /* Unplugged display: keep every stream instead of failing the session. */
    GDBusMessage *missing = observe_response(NULL, g_object_ref(message), TRUE, NULL);
    guint failure;
    g_variant_get_child(g_dbus_message_get_body(missing), 0, "u", &failure);
    g_assert_cmpuint(failure, ==, 0);
    g_assert_true(missing == message);
    g_object_unref(missing);
    /* Default: every display goes to CRD so the client can pick one. */
    g_unsetenv("CRD_MONITOR_NUMBER");
    GDBusMessage *all = observe_response(NULL, g_object_ref(message), TRUE, NULL);
    g_assert_true(all == message);
    g_object_unref(all);
    char *list = NULL;
    g_assert_true(g_file_get_contents(g_getenv("CRD_MONITOR_STREAMS_FILE"), &list, NULL, NULL));
    g_assert_nonnull(strstr(list, "2\tHDMI-A-2\t1920x1080\t1920,0\n"));
    g_free(list);
    g_setenv("CRD_MONITOR_NUMBER", "2", TRUE);
    GVariant *multi = request("SelectSources", sc, p);
    GVariant *opts = g_variant_get_child_value(multi, 1);
    gboolean multiple = FALSE;
    g_assert(g_variant_lookup(opts, "multiple", "b", &multiple));
    g_assert_true(multiple);
    g_variant_unref(opts);
    g_variant_unref(multi);
    message = observe_response(NULL,message,TRUE,NULL);
    GVariant *resp_results = NULL; guint resp_code = 1;
    g_variant_get(g_dbus_message_get_body(message), "(u@a{sv})", &resp_code, &resp_results);
    g_assert_cmpuint(resp_code, ==, 0);
    GVariant *trimmed = g_variant_lookup_value(resp_results, "streams", G_VARIANT_TYPE("a(ua{sv})"));
    g_assert_nonnull(trimmed);
    g_assert_cmpuint(g_variant_n_children(trimmed), ==, 1);
    GVariant *chosen = g_variant_get_child_value(trimmed, 0);
    guint node;
    g_variant_get_child(chosen, 0, "u", &node);
    g_assert_cmpuint(node, ==, 119);
    g_variant_unref(chosen);
    g_unsetenv("CRD_MONITOR_NUMBER");
    GVariant *single = request("SelectSources", sc, p);
    opts = g_variant_get_child_value(single, 1);
    g_assert(g_variant_lookup(opts, "multiple", "b", &multiple));
    g_assert_true(multiple);
    g_variant_unref(opts);
    g_variant_unref(single);
    g_variant_unref(trimmed); g_variant_unref(resp_results);
    g_object_unref(message);
    r=request("SelectDevices",rd,p); o=g_variant_get_child_value(r,1);
    const char *saved=NULL;
    g_assert(g_variant_lookup(o,"restore_token","&s",&saved));
    g_assert_cmpstr(saved,==,"test-only-token");
    g_variant_unref(o); g_variant_unref(r); g_variant_unref(p); g_variant_unref(s);

    /* Test PipeWire fixed-size format relaxation (prevents KWin "no more input formats") */
    uint8_t pw_raw[1024];
    struct spa_pod_builder pb = SPA_POD_BUILDER_INIT(pw_raw, sizeof(pw_raw));
    struct spa_pod_frame pf, mf;
    spa_pod_builder_push_object(&pb, &pf, SPA_TYPE_OBJECT_Format, SPA_PARAM_EnumFormat);
    spa_pod_builder_prop(&pb, SPA_FORMAT_mediaType, 0);
    spa_pod_builder_id(&pb, SPA_MEDIA_TYPE_video);
    spa_pod_builder_prop(&pb, SPA_FORMAT_mediaSubtype, 0);
    spa_pod_builder_id(&pb, SPA_MEDIA_SUBTYPE_raw);
    spa_pod_builder_prop(&pb, SPA_FORMAT_VIDEO_format, 0);
    spa_pod_builder_id(&pb, SPA_VIDEO_FORMAT_BGRA);
    spa_pod_builder_prop(&pb, SPA_FORMAT_VIDEO_size, 0);
    spa_pod_builder_rectangle(&pb, 1920, 945);
    spa_pod_builder_prop(&pb, SPA_FORMAT_VIDEO_modifier, SPA_POD_PROP_FLAG_MANDATORY | SPA_POD_PROP_FLAG_DONT_FIXATE);
    spa_pod_builder_push_choice(&pb, &mf, SPA_CHOICE_Enum, 0);
    spa_pod_builder_long(&pb, 0);
    spa_pod_builder_long(&pb, 0);
    spa_pod_builder_long(&pb, 72057594037927935LL);
    spa_pod_builder_pop(&pb, &mf);
    const struct spa_pod *fixed_pod = (const struct spa_pod *)spa_pod_builder_pop(&pb, &pf);
    g_assert_nonnull(fixed_pod);

    const struct spa_pod *in_arr[1] = { fixed_pod };
    const struct spa_pod **out_arr = NULL;
    uint8_t *out_buf = NULL;
    g_assert_true(relax_fixed_video_sizes(in_arr, 1, &out_arr, &out_buf));
    g_assert_nonnull(out_arr);
    g_assert_false(pod_has_fixed_video_size(out_arr[0], NULL));
    const struct spa_pod_prop *sz_prop = spa_pod_object_find_prop(
        (const struct spa_pod_object *)out_arr[0], NULL, SPA_FORMAT_VIDEO_size);
    g_assert_nonnull(sz_prop);
    g_assert_cmpuint(sz_prop->value.type, ==, SPA_TYPE_Choice);
    const struct spa_pod_prop *mod_prop = spa_pod_object_find_prop(
        (const struct spa_pod_object *)out_arr[0], NULL, SPA_FORMAT_VIDEO_modifier);
    g_assert_nonnull(mod_prop);
    g_assert_cmpuint(mod_prop->value.type, ==, SPA_TYPE_Choice);
    /* Already relaxed pod must pass through without copying */
    const struct spa_pod **out_arr2 = NULL;
    uint8_t *out_buf2 = NULL;
    g_assert_false(relax_fixed_video_sizes(out_arr, 1, &out_arr2, &out_buf2));
    g_free(out_arr);
    g_free(out_buf);

    g_print("PASS: physical monitor, unchanged cursor, isolation, malformed request, permission persistence, stream trim and PipeWire resize guard\n");
    return 0;
}
#endif

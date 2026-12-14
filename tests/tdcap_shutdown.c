#include <pipewire/pipewire.h>
#include <pthread.h>

static struct pw_core *connect_fixture_core(struct pw_context *, struct pw_properties *, size_t);
static struct pw_context *create_fixture_context(struct pw_loop *, struct pw_properties *, size_t);
static struct pw_stream *create_fixture_stream(struct pw_core *, const char *, struct pw_properties *);
static void add_fixture_listener(struct pw_stream *, struct spa_hook *,
                                 const struct pw_stream_events *, void *);
static int connect_fixture(struct pw_stream *, enum pw_direction, uint32_t,
                           enum pw_stream_flags, const struct spa_pod **, uint32_t);
static int join_encoder(pthread_t, void **);
static void stop_fixture_loop(struct pw_thread_loop *);

#define pw_context_new create_fixture_context
#define pw_context_connect connect_fixture_core
#define pw_stream_new create_fixture_stream
#define pw_stream_add_listener add_fixture_listener
#define pw_context_destroy(ctx) assert(ctx == context)
#define pw_core_disconnect(c) assert(c == core)
#define pw_stream_destroy(s) assert(s == stream)
#define pw_stream_connect connect_fixture
#define pthread_join join_encoder
#define pw_thread_loop_stop stop_fixture_loop
#define main tdcap_main
#include <assert.h>
#include "../host/tdcap.c"
#undef main
#undef pthread_join
#undef pw_thread_loop_stop
#undef pw_stream_connect
#undef pw_context_connect

static int negotiated, joined, released;

static void stop_fixture_loop(struct pw_thread_loop *thread_loop)
{
    struct pollfd wake = { .fd = stop_fd, .events = POLLIN };
    assert(poll(&wake, 1, 0) == 1 && (wake.revents & POLLIN));
    pw_thread_loop_stop(thread_loop);
}

static struct pw_context *create_fixture_context(struct pw_loop *pw_loop,
                                                struct pw_properties *props, size_t size)
{
    assert(pw_loop && !props && size == 0);
    return (struct pw_context *)&context;
}

static struct pw_core *connect_fixture_core(struct pw_context *ctx,
                                           struct pw_properties *props, size_t size)
{
    assert(ctx == context && !props && size == 0);
    return (struct pw_core *)&core;
}

static struct pw_stream *create_fixture_stream(struct pw_core *c, const char *name,
                                               struct pw_properties *props)
{
    assert(c == core && name);
    pw_properties_free(props);
    return (struct pw_stream *)&stream;
}

static void add_fixture_listener(struct pw_stream *s, struct spa_hook *hook,
                                 const struct pw_stream_events *events, void *data)
{
    assert(s == stream && hook == &stream_listener && events && !data);
    spa_list_init(&hook->link);
}

static void *wait_for_shutdown(void *unused)
{
    (void)unused;
    pthread_mutex_lock(&mbox_lock);
    while (!quitting)
        pthread_cond_wait(&mbox_cond, &mbox_lock);
    pthread_mutex_unlock(&mbox_lock);
    return NULL;
}

static int join_encoder(pthread_t thread, void **result)
{
    assert(negotiated && !joined && pthread_equal(thread, encoder));
    int rc = pthread_join(thread, result);
    assert(rc == 0);
    joined = 1;
    return rc;
}

static void release_device(void *unused, uint8_t *data)
{
    (void)unused;
    assert(joined);
    released = 1;
    av_free(data);
}

static int connect_fixture(struct pw_stream *s, enum pw_direction direction, uint32_t node,
                           enum pw_stream_flags flags, const struct spa_pod **params,
                           uint32_t n_params)
{
    (void)s; (void)direction; (void)node;
    assert(flags & PW_STREAM_FLAG_MAP_BUFFERS);
    assert(n_params == 1);
    assert(!spa_pod_find_prop(params[0], NULL, SPA_FORMAT_VIDEO_modifier));
    if (negotiated) {
        drm_dev = av_buffer_create(av_malloc(1), 1, release_device, NULL, 0);
        assert(drm_dev);
        have_format = 1;
        assert(pthread_create(&encoder, NULL, wait_for_shutdown, NULL) == 0);
    }
    return 0;
}

int main(int argc, char **argv)
{
    assert(argc == 2);
    negotiated = strcmp(argv[1], "negotiated") == 0;
    char *args[] = {argv[0], "--node", "1", "--size", "1280x800",
                    "--encoder", "x264", NULL};
    assert(tdcap_main(7, args) == 0);
    assert(joined == negotiated && released == negotiated);
    assert(fcntl(stop_fd, F_GETFD) < 0 && errno == EBADF);
    return 0;
}

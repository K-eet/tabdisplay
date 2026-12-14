#include <pipewire/pipewire.h>
#include <pthread.h>
#include <libavutil/dict.h>

static struct pw_core *connect_fixture_core(struct pw_context *, struct pw_properties *, size_t);
static struct pw_context *create_fixture_context(struct pw_loop *, struct pw_properties *, size_t);
static struct pw_stream *create_fixture_stream(struct pw_core *, const char *, struct pw_properties *);
static void add_fixture_listener(struct pw_stream *, struct spa_hook *,
                                 const struct pw_stream_events *, void *);
static int connect_fixture(struct pw_stream *, enum pw_direction, uint32_t,
                           enum pw_stream_flags, const struct spa_pod **, uint32_t);
static int update_fixture_params(struct pw_stream *, const struct spa_pod **, uint32_t);
static struct pw_buffer *dequeue_fixture_buffer(struct pw_stream *);
static int queue_fixture_buffer(struct pw_stream *, struct pw_buffer *);
static int join_encoder(pthread_t, void **);
static void stop_fixture_loop(struct pw_thread_loop *);
static int set_fixture_option(AVDictionary **, const char *, const char *, int);

#define av_dict_set set_fixture_option
#define pw_context_new create_fixture_context
#define pw_context_connect connect_fixture_core
#define pw_stream_new create_fixture_stream
#define pw_stream_add_listener add_fixture_listener
#define pw_context_destroy(ctx) assert(ctx == context)
#define pw_core_disconnect(c) assert(c == core)
#define pw_stream_destroy(s) assert(s == stream)
#define pw_stream_connect connect_fixture
#define pw_stream_update_params update_fixture_params
#define pw_stream_dequeue_buffer dequeue_fixture_buffer
#define pw_stream_queue_buffer queue_fixture_buffer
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
#undef av_dict_set

enum { WIDTH = 128, HEIGHT = 96, STRIDE = WIDTH * 4 + 16, OFFSET = 32,
       FRAME_COUNT = 6, RESET_AT = 3 };

static int negotiated, joined, released, live;
static const char *option_fault;
static int command_fd, records_fd, buffer_params_seen;
static pthread_t controller;
static const struct pw_stream_events *callbacks;
static struct pw_buffer *dequeue_next, *returned;

static int set_fixture_option(AVDictionary **opts, const char *key,
                              const char *value, int flags)
{
    if (option_fault && !strcmp(key, "preset")) {
        if (!strcmp(option_fault, "option-oom")) return AVERROR(ENOMEM);
        key = "unknown-preset";
    }
    return av_dict_set(opts, key, value, flags);
}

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
    callbacks = events;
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

static int update_fixture_params(struct pw_stream *s, const struct spa_pod **params,
                                 uint32_t n_params)
{
    assert(s == stream && n_params == 3);
    assert(spa_pod_is_object_type(params[0], SPA_TYPE_OBJECT_ParamBuffers));
    const struct spa_pod_prop *type =
        spa_pod_find_prop(params[0], NULL, SPA_PARAM_BUFFERS_dataType);
    int32_t types;
    assert(type && spa_pod_get_int(&type->value, &types) == 0);
    assert(types == ((1 << SPA_DATA_MemFd) | (1 << SPA_DATA_MemPtr)));
    buffer_params_seen = 1;
    return 0;
}

static struct pw_buffer *dequeue_fixture_buffer(struct pw_stream *s)
{
    assert(s == stream);
    struct pw_buffer *b = dequeue_next;
    dequeue_next = NULL;
    return b;
}

static int queue_fixture_buffer(struct pw_stream *s, struct pw_buffer *b)
{
    assert(s == stream && !returned);
    returned = b;
    return 0;
}

static void submit_pixels(struct pw_buffer *b, int queue)
{
    pw_thread_loop_lock(loop);
    slot_us = queue ? now_us() + interval_us : 0;
    dequeue_next = b;
    returned = NULL;
    callbacks->process(NULL);
    assert(!queue || held == b);
    if (held) on_pace_timer(NULL, 1);
    assert(returned == b);
    pw_thread_loop_unlock(loop);
}

static void read_record_bytes(void *data, size_t size)
{
    uint8_t *next = data;
    while (size) {
        ssize_t n = read(records_fd, next, size);
        if (n < 0 && errno == EINTR) continue;
        assert(n > 0);
        next += n;
        size -= n;
    }
}

static AVCodecContext *open_decoder(void)
{
    const AVCodec *decoder = avcodec_find_decoder(AV_CODEC_ID_H264);
    assert(decoder);
    AVCodecContext *dec = avcodec_alloc_context3(decoder);
    assert(dec);
    dec->thread_count = 1;
    assert(avcodec_open2(dec, decoder, NULL) == 0);
    return dec;
}

static void check_video(AVCodecContext *dec, AVPacket *packet, AVFrame *frame,
                        int shade, int key, uint64_t captured_us, uint64_t cutoff)
{
    uint8_t record[5], video[21];
    uint32_t size;
    read_record_bytes(record, sizeof record);
    assert(record[0] == 'V');
    memcpy(&size, record + 1, sizeof size);
    assert(size > sizeof video + 4 && size <= WIDTH * HEIGHT * 4);
    read_record_bytes(video, sizeof video);
    assert(video[12] == key);
    uint64_t ts, origin;
    memcpy(&ts, video, sizeof ts);
    memcpy(&origin, video + 13, sizeof origin);
    assert(origin == captured_us);
    if (cutoff) assert(origin < cutoff && cutoff < ts);
    assert(av_new_packet(packet, size - sizeof video) == 0);
    read_record_bytes(packet->data, packet->size);
    assert(memcmp(packet->data, "\0\0\0\1", 4) == 0);

    assert(avcodec_send_packet(dec, packet) == 0);
    av_packet_unref(packet);
    assert(avcodec_receive_frame(dec, frame) == 0);
    assert(frame->width == WIDTH && frame->height == HEIGHT);
    int luma = 16 + shade * 219 / 255;
    assert(abs(frame->data[0][(HEIGHT - 1) * frame->linesize[0] +
                             WIDTH - 1] - luma) <= 4);
    assert(avcodec_receive_frame(dec, frame) == AVERROR(EAGAIN));
}

static void *exercise_stream(void *unused)
{
    (void)unused;
    AVCodecContext *dec = open_decoder();
    AVPacket *packet = av_packet_alloc();
    AVFrame *frame = av_frame_alloc();
    assert(packet && frame);

    uint8_t pixels[OFFSET + STRIDE * HEIGHT] = { 0 };
    struct spa_chunk chunk = { .offset = OFFSET, .size = STRIDE * HEIGHT,
                               .stride = STRIDE };
    struct spa_data data = { .type = SPA_DATA_MemFd, .data = pixels,
                             .maxsize = sizeof pixels, .chunk = &chunk };
    struct spa_meta_header header = {0};
    struct spa_meta meta = { .type = SPA_META_Header, .size = sizeof header,
                             .data = &header };
    struct spa_buffer buffer = { .n_datas = 1, .datas = &data, .metas = &meta };
    struct pw_buffer pw_buffer = { .buffer = &buffer };
    assert(has_video(&buffer));
    chunk.size = WIDTH * 4;
    assert(!has_video(&buffer));
    chunk.size = STRIDE * HEIGHT;

    int shade = 0;
    for (int i = 0; i < FRAME_COUNT; i++) {
        if (i == RESET_AT) {
            assert(write(command_fd, "refine\n", 7) == 7);
            check_video(dec, packet, frame, shade, 0, 0, 0);
            avcodec_free_context(&dec);
            dec = open_decoder();
            assert(write(command_fd, "idr\n", 4) == 4);
            check_video(dec, packet, frame, shade, 1, 0, 0);
        }
        shade = 32 + i * 32;
        for (int y = 0; y < HEIGHT; y++)
            memset(pixels + OFFSET + y * STRIDE, shade, WIDTH * 4);
        uint64_t produced = now_us(), cutoff = 0;
        header.pts = produced * SPA_NSEC_PER_USEC;
        buffer.n_metas = i == 3 ? 0 : 1;
        if (i == 4) header.pts = SPA_TIME_INVALID;
        if (i == 5) header.pts += SPA_NSEC_PER_SEC;
        if (i == 1 || i == 2) {
            cutoff = produced + 1;
            while (now_us() <= cutoff) {}
        }
        submit_pixels(&pw_buffer, i == 1);
        if (i == 0) {
            uint8_t encoder_record[11];
            read_record_bytes(encoder_record, sizeof encoder_record);
            assert(memcmp(encoder_record, "E\6\0\0\0" "2:x264", sizeof encoder_record) == 0);
        }
        check_video(dec, packet, frame, shade, i == 0, i < 3 ? produced : 0, cutoff);
    }

    av_frame_free(&frame);
    av_packet_free(&packet);
    avcodec_free_context(&dec);
    assert(close(command_fd) == 0);
    return NULL;
}

static int connect_fixture(struct pw_stream *s, enum pw_direction direction, uint32_t node,
                           enum pw_stream_flags flags, const struct spa_pod **params,
                           uint32_t n_params)
{
    (void)s; (void)direction; (void)node;
    assert(flags & PW_STREAM_FLAG_MAP_BUFFERS);
    assert(n_params == 1);
    assert(!spa_pod_find_prop(params[0], NULL, SPA_FORMAT_VIDEO_modifier));
    if (live) {
        callbacks->param_changed(NULL, SPA_PARAM_Format, params[0]);
        assert(buffer_params_seen && have_format);
        assert(pthread_create(&controller, NULL, exercise_stream, NULL) == 0);
    } else if (negotiated) {
        drm_dev = av_buffer_create(av_malloc(1), 1, release_device, NULL, 0);
        assert(drm_dev);
        have_format = 1;
        assert(pthread_create(&encoder, NULL, wait_for_shutdown, NULL) == 0);
    }
    return 0;
}

int main(int argc, char **argv)
{
    assert(argc >= 2);
    live = strcmp(argv[1], "stream") == 0;
    if (live) {
        assert(argc == 3);
        negotiated = 1;
        int commands[2], records[2];
        assert(pipe(commands) == 0 && pipe(records) == 0);
        assert(dup2(commands[0], STDIN_FILENO) == STDIN_FILENO);
        assert(dup2(records[1], STDOUT_FILENO) == STDOUT_FILENO);
        assert(close(commands[0]) == 0 && close(records[1]) == 0);
        command_fd = commands[1];
        records_fd = records[0];
        char *args[] = {argv[0], "--node", "1", "--size", "128x96",
                        "--device", argv[2], "--pipe-version", "2", NULL};
        assert(tdcap_main(9, args) == 0);
        assert(pthread_join(controller, NULL) == 0);
        assert(close(records_fd) == 0);
    } else {
        assert(argc == 2);
        negotiated = strcmp(argv[1], "negotiated") == 0;
        if (!strncmp(argv[1], "option-", 7)) option_fault = argv[1];
        char *args[] = {argv[0], "--node", "1", "--size", "1280x800",
                        "--encoder", "x264", "--pipe-version", "2", NULL};
        assert(tdcap_main(9, args) == 0);
        assert(!option_fault);
        assert(released == negotiated);
    }
    assert(joined == negotiated);
    assert(fcntl(stop_fd, F_GETFD) < 0 && errno == EBADF);
    return 0;
}

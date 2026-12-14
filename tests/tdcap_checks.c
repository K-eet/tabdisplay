#define main tdcap_main
#include "../host/tdcap.c"
#undef main
#include <assert.h>

struct record_body {
    uint8_t *data;
    size_t len;
};

static void *write_record(void *data)
{
    const struct record_body *body = data;
    emit('S', NULL, 0, body->data, body->len);
    return NULL;
}

int main(void)
{
    int output[2];
    assert(pipe2(output, O_NONBLOCK) == 0);
    assert(dup2(output[1], STDOUT_FILENO) == STDOUT_FILENO);
    close(output[1]);

    struct {
        struct spa_meta_cursor cursor;
        struct spa_meta_bitmap bitmap;
        uint8_t pixels[12];
    } sprite = {
        .cursor.bitmap_offset = sizeof(struct spa_meta_cursor),
        .bitmap = {
            .format = SPA_VIDEO_FORMAT_BGRA,
            .size = SPA_RECTANGLE(1, 2),
            .stride = 8,
            .offset = sizeof(struct spa_meta_bitmap),
        },
        .pixels = {1, 2, 3, 4, 0, 0, 0, 0, 5, 6, 7, 8},
    };
    struct spa_meta meta = { .size = sizeof sprite, .data = &sprite };
    uint8_t record[29];
    handle_bitmap(&meta, &sprite.cursor);
    assert(read(output[0], record, sizeof record) == sizeof record);
    assert(record[0] == 'S');
    assert(memcmp(record + 21, (uint8_t[]){3, 2, 1, 4, 7, 6, 5, 8}, 8) == 0);

    struct spa_meta_bitmap bitmap = sprite.bitmap;
    sprite.bitmap = (struct spa_meta_bitmap){0};
    handle_bitmap(&meta, &sprite.cursor);
    assert(read(output[0], record, sizeof record) == 21);
    assert(record[0] == 'S');
    assert(memcmp(record + 5, (uint8_t[16]){0}, 16) == 0);
    sprite.bitmap.format = SPA_VIDEO_FORMAT_RGBA;
    sprite.bitmap.offset = sizeof sprite.bitmap;
    handle_bitmap(&meta, &sprite.cursor);
    assert(read(output[0], record, sizeof record) == 21);
    assert(record[0] == 'S');
    assert(memcmp(record + 5, (uint8_t[16]){0}, 16) == 0);
    sprite.bitmap.format = SPA_VIDEO_FORMAT_BGRx;
    handle_bitmap(&meta, &sprite.cursor);
    sprite.bitmap = bitmap;
    sprite.bitmap.size.width = 0;
    sprite.bitmap.offset = UINT32_MAX;
    handle_bitmap(&meta, &sprite.cursor);
    sprite.bitmap.offset = sizeof sprite.bitmap;
    handle_bitmap(&meta, &sprite.cursor);
    sprite.cursor.bitmap_offset = 0;
    handle_bitmap(&meta, &sprite.cursor);
    assert(read(output[0], record, sizeof record) < 0 && errno == EAGAIN);
    sprite.cursor.bitmap_offset = sizeof sprite.cursor;
    sprite.bitmap = bitmap;

    sprite.bitmap.stride = -8;
    handle_bitmap(&meta, &sprite.cursor);
    sprite.bitmap.stride = 12;
    handle_bitmap(&meta, &sprite.cursor);
    sprite.bitmap.offset = UINT32_MAX;
    handle_bitmap(&meta, &sprite.cursor);
    sprite.cursor.bitmap_offset = UINT32_MAX;
    handle_bitmap(&meta, &sprite.cursor);
    assert(read(output[0], record, sizeof record) < 0 && errno == EAGAIN);

    struct spa_chunk chunk = { .size = 12 };
    struct spa_data data = { .type = SPA_DATA_DmaBuf, .fd = 1, .chunk = &chunk };
    struct spa_buffer video = { .datas = &data };
    assert(!has_video(&video));
    video.n_datas = 2;
    assert(!has_video(&video));
    video.n_datas = 1;
    assert(has_video(&video));

    int capacity = fcntl(STDOUT_FILENO, F_GETPIPE_SZ);
    assert(capacity > 0);
    struct record_body large = { .len = (size_t)capacity + 8 };
    large.data = calloc(1, large.len);
    assert(large.data);
    stop_fd = eventfd(0, 0);
    assert(stop_fd >= 0);
    pthread_t writer;
    assert(pthread_create(&writer, NULL, write_record, &large) == 0);
    struct pollfd readable = { .fd = output[0], .events = POLLIN };
    assert(poll(&readable, 1, 1000) == 1);
    assert(eventfd_write(stop_fd, 1) == 0);
    assert(pthread_join(writer, NULL) == 0);
    assert(read(output[0], large.data, large.len) == capacity);
    assert(large.data[0] == 'S');
    emit('P', record, 9, NULL, 0);
    assert(read(output[0], record, sizeof record) < 0 && errno == EAGAIN);
    free(large.data);
    return 0;
}

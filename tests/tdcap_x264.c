#include <assert.h>

#define main tdcap_main
#include "../host/tdcap.c"
#undef main

enum { WIDTH = 128, HEIGHT = 96, STRIDE = WIDTH * 4 + 16, OFFSET = 32,
       FRAME_COUNT = 6, RESET_AT = 3 };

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

int main(int argc, char **argv)
{
    assert(argc == 2);
    opt.device = argv[1];
    opt.width = WIDTH;
    opt.height = HEIGHT;
    av_log_set_level(AV_LOG_WARNING);
    select_encoder();
    assert(software && !drm_dev && !drm_frames);

    AVCodecContext *dec = open_decoder();
    AVPacket *packet = av_packet_alloc();
    AVFrame *decoded = av_frame_alloc();
    assert(packet && decoded);

    uint8_t pixels[OFFSET + STRIDE * HEIGHT] = { 0 };
    struct spa_chunk chunk = { .offset = OFFSET, .size = STRIDE * HEIGHT,
                               .stride = STRIDE };
    struct spa_data data = { .type = SPA_DATA_MemFd, .data = pixels,
                             .maxsize = sizeof pixels, .chunk = &chunk };
    struct spa_buffer buffer = { .n_datas = 1, .datas = &data };
    assert(has_video(&buffer));
    chunk.size = WIDTH * 4;
    assert(!has_video(&buffer));
    chunk.size = STRIDE * HEIGHT;

    for (int i = 0; i < FRAME_COUNT; i++) {
        int shade = 32 + i * 32;
        for (int y = 0; y < HEIGHT; y++)
            memset(pixels + OFFSET + y * STRIDE, shade, WIDTH * 4);
        int64_t pts = (i + 1) * 16667;
        AVFrame *frame = convert(&buffer, pts);
        int key = i == 0 || i == RESET_AT;
        frame->pict_type = key ? AV_PICTURE_TYPE_I : AV_PICTURE_TYPE_NONE;
        assert(avcodec_send_frame(enc, frame) == 0);
        av_frame_free(&frame);
        assert(avcodec_receive_packet(enc, packet) == 0);
        assert(packet->pts == pts);
        assert(!!(packet->flags & AV_PKT_FLAG_KEY) == key);
        assert(packet->size > 4 && memcmp(packet->data, "\0\0\0\1", 4) == 0);

        /* A new client must be able to decode starting at a requested IDR. */
        if (i == RESET_AT) {
            avcodec_free_context(&dec);
            dec = open_decoder();
        }
        assert(avcodec_send_packet(dec, packet) == 0);
        av_packet_unref(packet);
        assert(avcodec_receive_packet(enc, packet) == AVERROR(EAGAIN));
        assert(avcodec_receive_frame(dec, decoded) == 0);
        assert(decoded->width == WIDTH && decoded->height == HEIGHT);
        int luma = 16 + shade * 219 / 255;
        assert(abs(decoded->data[0][(HEIGHT - 1) * decoded->linesize[0] +
                                   WIDTH - 1] - luma) <= 4);
        assert(avcodec_receive_frame(dec, decoded) == AVERROR(EAGAIN));
    }

    av_frame_free(&decoded);
    av_packet_free(&packet);
    avcodec_free_context(&dec);
    free_encoder();
    return 0;
}

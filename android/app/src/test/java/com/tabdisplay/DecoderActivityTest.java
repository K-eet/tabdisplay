package com.tabdisplay;

import static com.tabdisplay.DecoderSelection.Codec.H264;
import static com.tabdisplay.DecoderSelection.Codec.HEVC;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;
import static org.robolectric.util.ReflectionHelpers.ClassParameter.from;

import android.media.MediaCodec;
import android.media.MediaCodecInfo.CodecProfileLevel;
import android.media.MediaFormat;
import android.view.Display;
import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.util.List;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.robolectric.Robolectric;
import org.robolectric.RobolectricTestRunner;
import org.robolectric.annotation.Config;
import org.robolectric.shadows.MediaCodecInfoBuilder;
import org.robolectric.shadows.MediaCodecInfoBuilder.CodecCapabilitiesBuilder;
import org.robolectric.shadows.ShadowDisplay;
import org.robolectric.shadows.ShadowMediaCodecList;
import org.robolectric.util.ReflectionHelpers;

@RunWith(RobolectricTestRunner.class)
@Config(sdk = 34, qualifiers = "w1280dp-h800dp-land-mdpi")
public class DecoderActivityTest {
    public static class TabletActivity extends DisplayActivity {
        @Override
        public Display getDisplay() {
            return ShadowDisplay.getDefaultDisplay();
        }
    }

    private static final DecoderSelection.Candidate HARDWARE =
            new DecoderSelection.Candidate("hardware", true, false);
    private static final DecoderSelection.Attempt TUNED =
            new DecoderSelection.Attempt("hardware", true);
    private static final DecoderSelection.Attempt PLAIN =
            new DecoderSelection.Attempt("hardware", false);
    private static final DisplayActivity.StreamConfig HEVC_STREAM =
            new DisplayActivity.StreamConfig(HEVC, 1280, 800);

    private static void addDecoder(DecoderSelection.Codec codec, int width, int height) {
        CodecProfileLevel profile = new CodecProfileLevel();
        profile.profile = codec == HEVC ? CodecProfileLevel.HEVCProfileMain
                : CodecProfileLevel.AVCProfileHigh;
        profile.level = codec == HEVC ? CodecProfileLevel.HEVCMainTierLevel4
                : CodecProfileLevel.AVCLevel4;
        ShadowMediaCodecList.addCodec(MediaCodecInfoBuilder.newBuilder()
                .setName(codec.label)
                .setIsSoftwareOnly(true)
                .setCapabilities(CodecCapabilitiesBuilder.newBuilder()
                        .setMediaFormat(MediaFormat.createVideoFormat(codec.mime, width, height))
                        .setProfileLevels(new CodecProfileLevel[] {profile})
                        .setColorFormats(new int[0])
                        .build())
                .build());
    }

    private static int helloMask(DisplayActivity.Link link) throws IOException {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        link.sendHello(out, new VideoDecoders());
        Wire wire = new Wire(new ByteArrayInputStream(out.toByteArray()));
        assertTrue(wire.next());
        assertEquals('H', wire.type());
        ByteBuffer hello = wire.view();
        assertEquals(1280, hello.getInt(6));
        assertEquals(800, hello.getInt(10));
        return hello.getInt(18);
    }

    private static MediaCodec.CodecException codecError(boolean transientError) {
        int action = transientError ? ReflectionHelpers.getStaticField(
                MediaCodec.CodecException.class, "ACTION_TRANSIENT") : 0;
        return ReflectionHelpers.callConstructor(MediaCodec.CodecException.class,
                from(int.class, 1), from(int.class, action), from(String.class, "test error"));
    }

    @Test
    public void helloProbesTheAdvertisedPanelSizeBeforeFallingBackToMime() throws IOException {
        addDecoder(HEVC, 1280, 800);
        addDecoder(H264, 640, 480);
        try (var controller = Robolectric.buildActivity(TabletActivity.class).create()) {
            assertEquals(Wire.CODEC_HEVC, helloMask(controller.get().new Link(null)));
        }
    }

    @Test
    public void exhaustedHevcIsRemovedFromHelloUntilAHevcFrameRenders() throws IOException {
        addDecoder(HEVC, 1280, 800);
        addDecoder(H264, 1280, 800);
        try (var controller = Robolectric.buildActivity(TabletActivity.class).create()) {
            DisplayActivity.Link link = controller.get().new Link(null);
            var error = codecError(false);
            link.recordOutcome(HEVC_STREAM, TUNED, List.of(HARDWARE), false, error);
            assertEquals(List.of(PLAIN), link.remainingAttempts(HEVC_STREAM, List.of(HARDWARE)));
            assertEquals(Wire.CODEC_H264 | Wire.CODEC_HEVC, helloMask(link));
            link.recordOutcome(HEVC_STREAM, PLAIN, List.of(HARDWARE), false, error);
            assertEquals(Wire.CODEC_H264, helloMask(link));

            var smaller = new DisplayActivity.StreamConfig(HEVC, 640, 480);
            link.recordOutcome(smaller, PLAIN, List.of(HARDWARE), false, null);
            assertEquals(Wire.CODEC_H264, helloMask(link));
            link.recordOutcome(smaller, PLAIN, List.of(HARDWARE), true, null);
            assertEquals(Wire.CODEC_H264 | Wire.CODEC_HEVC, helloMask(link));
        }
    }

    @Test
    public void transientPreFrameErrorsDoNotRetireTheAttempt() {
        try (var controller = Robolectric.buildActivity(DisplayActivity.class).create()) {
            DisplayActivity.Link link = controller.get().new Link(null);
            link.recordOutcome(HEVC_STREAM, TUNED, List.of(HARDWARE), false, codecError(true));
            assertEquals(List.of(TUNED, PLAIN), link.remainingAttempts(HEVC_STREAM, List.of(HARDWARE)));
        }
    }

    @Test
    public void activationClosesTheSocketIfTheDecoderAlreadyErrored() throws IOException {
        try (var controller = Robolectric.buildActivity(DisplayActivity.class).create();
                Socket socket = new Socket()) {
            var decoder = controller.get().new Decoder(socket, null, Thread.currentThread());
            decoder.onError(null, codecError(false));
            assertFalse(socket.isClosed());
            decoder.activate();
            assertTrue(socket.isClosed());
        }
    }

    @Test
    public void activeDecoderErrorsCloseTheSocketToUnblockTheLink() throws IOException {
        try (var controller = Robolectric.buildActivity(DisplayActivity.class).create();
                Socket socket = new Socket()) {
            var decoder = controller.get().new Decoder(socket, null, Thread.currentThread());
            decoder.activate();
            decoder.onError(null, codecError(false));
            assertTrue(socket.isClosed());
        }
    }

    @Test
    public void vendorTuningKeysAreOnlyAppliedToQualcommDecoders() {
        String lowLatency = "vendor.qti-ext-dec-low-latency.enable";
        String pictureOrder = "vendor.qti-ext-dec-picture-order.enable";
        MediaFormat other = DisplayActivity.decoderFormat(H264.mime, 1280, 800);
        DisplayActivity.tuneDecoder(other, "c2.android.avc.decoder");
        assertFalse(other.containsKey(lowLatency));
        assertFalse(other.containsKey(pictureOrder));
        for (String name : List.of("c2.qti.avc.decoder", "OMX.qcom.video.decoder.avc")) {
            MediaFormat qualcomm = DisplayActivity.decoderFormat(H264.mime, 1280, 800);
            DisplayActivity.tuneDecoder(qualcomm, name);
            assertEquals(1, qualcomm.getInteger(lowLatency));
            assertEquals(1, qualcomm.getInteger(pictureOrder));
        }
    }
}

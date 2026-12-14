package com.tabdisplay;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotNull;
import static org.robolectric.Shadows.shadowOf;

import android.media.MediaFormat;
import android.os.Looper;
import android.view.InputDevice;
import android.view.MotionEvent;
import android.view.SurfaceView;
import android.view.View.MeasureSpec;
import android.view.ViewGroup;
import android.widget.FrameLayout;
import android.widget.ImageView;
import org.junit.After;
import org.junit.Before;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.robolectric.Robolectric;
import org.robolectric.RobolectricTestRunner;
import org.robolectric.android.controller.ActivityController;
import org.robolectric.annotation.Config;
import org.robolectric.util.ReflectionHelpers;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;

@RunWith(RobolectricTestRunner.class)
@Config(sdk = 34)
public class DisplayActivityTest {
    private ActivityController<DisplayActivity> controller;
    private DisplayActivity activity;
    private FrameLayout root;
    private SurfaceView video;
    private ImageView pointer;

    @Before
    public void createActivity() {
        controller = Robolectric.buildActivity(DisplayActivity.class).create();
        activity = controller.get();
        FrameLayout content = activity.findViewById(android.R.id.content);
        root = (FrameLayout) content.getChildAt(0);
        video = (SurfaceView) root.getChildAt(0);
        pointer = (ImageView) ((FrameLayout) root.getChildAt(1)).getChildAt(0);
    }

    @After
    public void destroyActivity() {
        controller.destroy();
    }

    private void showStationaryPointer() {
        root.layout(0, 0, 1920, 1000);
        activity.resizeVideoSurface(1280, 800);
        ByteBuffer sprite = ByteBuffer.allocate(16 + 12).order(ByteOrder.LITTLE_ENDIAN);
        sprite.putInt(1).putInt(3).putInt(1).putInt(2).rewind();
        activity.onSpriteMessage(sprite);
        ByteBuffer position = ByteBuffer.allocate(9).order(ByteOrder.LITTLE_ENDIAN);
        position.putInt(101).putInt(82).put((byte) 1).rewind();
        activity.onPointerMessage(position);
        shadowOf(Looper.getMainLooper()).idle();
    }

    private void assertTransform(float sx, float sy, float x, float y) {
        assertEquals(0f, pointer.getPivotX(), 0f);
        assertEquals(0f, pointer.getPivotY(), 0f);
        assertEquals(sx, pointer.getScaleX(), 0f);
        assertEquals(sy, pointer.getScaleY(), 0f);
        assertEquals(x, pointer.getTranslationX(), 0f);
        assertEquals(y, pointer.getTranslationY(), 0f);
    }

    @Test
    public void pointerFollowsTheViewportEvenWhenTheBufferDoesNotResize() {
        showStationaryPointer();
        assertTransform(1.25f, 1.25f, 285f, 100f);
        root.layout(0, 0, 1280, 1600);
        shadowOf(Looper.getMainLooper()).idle();
        assertTransform(1f, 1f, 100f, 480f);
    }

    @Test
    public void surfaceCallbackReappliesTheLastPointer() {
        showStationaryPointer();
        pointer.setTranslationX(0f);
        activity.surfaceChanged(video.getHolder(), 0, 1280, 800);
        shadowOf(Looper.getMainLooper()).idle();
        assertTransform(1.25f, 1.25f, 285f, 100f);
    }

    @Test
    public void streamResizeRefreshesThePointerWithoutAnInputMessage() {
        showStationaryPointer();
        activity.resizeVideoSurface(960, 1000);
        shadowOf(Looper.getMainLooper()).idle();
        assertTransform(1f, 1f, 580f, 80f);
    }

    @Test
    public void surfaceCallbackSetsVideoLayoutToTheAspectFitViewport() {
        root.layout(0, 0, 1001, 801);
        activity.resizeVideoSurface(800, 400);
        var params = video.getLayoutParams();
        params.width = ViewGroup.LayoutParams.MATCH_PARENT;
        params.height = ViewGroup.LayoutParams.MATCH_PARENT;
        video.setLayoutParams(params);
        int widthSpec = MeasureSpec.makeMeasureSpec(1001, MeasureSpec.EXACTLY);
        int heightSpec = MeasureSpec.makeMeasureSpec(801, MeasureSpec.EXACTLY);
        shadowOf(Looper.getMainLooper()).idle();
        root.measure(widthSpec, heightSpec);
        root.layout(0, 0, 1001, 801);
        assertEquals(801, video.getHeight());

        activity.surfaceChanged(video.getHolder(), 0, 800, 400);
        shadowOf(Looper.getMainLooper()).idle();
        root.measure(widthSpec, heightSpec);
        root.layout(0, 0, 1001, 801);

        assertEquals(1001, video.getWidth());
        assertEquals(501, video.getHeight());
    }

    private LinkedBlockingQueue<byte[]> captureInput() {
        root.layout(0, 0, 1001, 801);
        activity.resizeVideoSurface(800, 400);
        video.layout(0, 150, 1001, 651);
        var messages = new LinkedBlockingQueue<byte[]>();
        OutputStream out = new OutputStream() {
            @Override
            public void write(int value) {
                throw new UnsupportedOperationException();
            }

            @Override
            public void write(byte[] message) {
                messages.add(message);
            }
        };
        ReflectionHelpers.setField(activity, "sender",
                activity.new Decoder(null, out, Thread.currentThread()));
        return messages;
    }

    private void touch(int toolType, int action, float x, float y) {
        MotionEvent.PointerProperties properties = new MotionEvent.PointerProperties();
        properties.id = 0;
        properties.toolType = toolType;
        MotionEvent.PointerCoords coords = new MotionEvent.PointerCoords();
        coords.x = x;
        coords.y = y;
        coords.pressure = 1;
        int source = toolType == MotionEvent.TOOL_TYPE_STYLUS
                ? InputDevice.SOURCE_STYLUS : InputDevice.SOURCE_TOUCHSCREEN;
        MotionEvent event = MotionEvent.obtain(0, 1, action, 1,
                new MotionEvent.PointerProperties[] {properties},
                new MotionEvent.PointerCoords[] {coords},
                0, 0, 1, 1, 0, 0, source, 0);
        try {
            activity.dispatchTouchEvent(event);
        } finally {
            event.recycle();
        }
    }

    private void assertCoordinates(LinkedBlockingQueue<byte[]> messages, char kind,
                                   int offset, int x, int y)
            throws InterruptedException, IOException {
        byte[] message = messages.poll(2, TimeUnit.SECONDS);
        assertNotNull("no input message", message);
        Wire wire = new Wire(new ByteArrayInputStream(message));
        wire.next();
        assertEquals(kind, wire.type());
        assertEquals(x, Short.toUnsignedInt(wire.view().getShort(offset)));
        assertEquals(y, Short.toUnsignedInt(wire.view().getShort(offset + 2)));
    }

    @Test
    public void fingerUsesLetterboxEdgeAndCenterForWireCoordinates() throws Exception {
        var messages = captureInput();
        touch(MotionEvent.TOOL_TYPE_FINGER, MotionEvent.ACTION_DOWN, 0, 150);
        assertCoordinates(messages, 'F', 3, 0, 0);
        touch(MotionEvent.TOOL_TYPE_FINGER, MotionEvent.ACTION_MOVE, 500, 400);
        assertCoordinates(messages, 'F', 3, 32768, 32768);
    }

    @Test
    public void stylusUsesLetterboxEdgeAndCenterForWireCoordinates() throws Exception {
        var messages = captureInput();
        touch(MotionEvent.TOOL_TYPE_STYLUS, MotionEvent.ACTION_DOWN, 0, 150);
        assertCoordinates(messages, 'N', 1, 0, 0);
        touch(MotionEvent.TOOL_TYPE_STYLUS, MotionEvent.ACTION_MOVE, 500, 400);
        assertCoordinates(messages, 'N', 1, 32768, 32768);
    }

    @Test
    public void decoderFormatRequestsSpaceForTheLargestAccessUnit() {
        MediaFormat format = DisplayActivity.decoderFormat(MediaFormat.MIMETYPE_VIDEO_AVC,
                1280, 800);
        assertEquals((8 << 20) - 13, format.getInteger(MediaFormat.KEY_MAX_INPUT_SIZE));
    }
}

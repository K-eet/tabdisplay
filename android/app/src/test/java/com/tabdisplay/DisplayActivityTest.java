package com.tabdisplay;

import static org.junit.Assert.assertEquals;
import static org.robolectric.Shadows.shadowOf;

import android.media.MediaFormat;
import android.os.Looper;
import android.view.SurfaceView;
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

import java.nio.ByteBuffer;
import java.nio.ByteOrder;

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
    public void decoderFormatRequestsSpaceForTheLargestAccessUnit() {
        MediaFormat format = DisplayActivity.decoderFormat(MediaFormat.MIMETYPE_VIDEO_AVC,
                1280, 800);
        assertEquals((8 << 20) - 13, format.getInteger(MediaFormat.KEY_MAX_INPUT_SIZE));
    }
}

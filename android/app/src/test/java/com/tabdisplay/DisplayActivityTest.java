package com.tabdisplay;

import static org.junit.Assert.assertEquals;

import org.junit.Test;

public class DisplayActivityTest {
    @Test
    public void pointerUsesEachViewAxisEvenWhenTheBufferDoesNotResize() {
        int streamWidth = 1280;
        int streamHeight = 800;
        assertEquals(1.5f, DisplayActivity.pointerScale(1920, streamWidth), 0f);
        assertEquals(1.25f, DisplayActivity.pointerScale(1000, streamHeight), 0f);
        assertEquals(1f, DisplayActivity.pointerScale(800, streamHeight), 0f);
    }
}

package com.tabdisplay;

import static org.junit.Assert.assertEquals;

import org.junit.Test;

public class DisplayGeometryTest {
    @Test
    public void reportsEvenLandscapePixelsAndPhysicalDpi() {
        assertEquals(new DisplayGeometry.Panel(2560, 1600, 244),
                DisplayGeometry.panel(1601, 2561, 244.3f, 320));
        assertEquals(new DisplayGeometry.Panel(1280, 800, 213),
                DisplayGeometry.panel(1280, 800, Float.NaN, 213));
    }

    @Test
    public void ignoresPhysicalDpiOutsideHalfToTwiceTheLogicalDensity() {
        assertEquals(320, DisplayGeometry.panel(1600, 2560, 150, 320).dpi());
        assertEquals(320, DisplayGeometry.panel(1600, 2560, 650, 320).dpi());
        assertEquals(160, DisplayGeometry.panel(1600, 2560, 160, 320).dpi());
        assertEquals(640, DisplayGeometry.panel(1600, 2560, 640, 320).dpi());
    }

    @Test
    public void fitsAndCentersWideOrTallStreamsWithoutStretching() {
        assertEquals(new DisplayGeometry.Viewport(0, 40, 1282, 721),
                DisplayGeometry.fit(1282, 801, 960, 540));
        assertEquals(new DisplayGeometry.Viewport(410, 0, 800, 1000),
                DisplayGeometry.fit(1620, 1000, 800, 1000));
    }

    @Test
    public void inputUsesTheVideoEdgesAndClampsOutsideTheVideo() {
        var viewport = new DisplayGeometry.Viewport(10, 20, 101, 101);
        assertEquals(32768, viewport.inputX(60));
        assertEquals(32768, viewport.inputY(70));
        assertEquals(0, viewport.inputX(10));
        assertEquals(65535, viewport.inputX(110));
        assertEquals(0, viewport.inputY(10));
        assertEquals(65535, viewport.inputY(130));
    }
}

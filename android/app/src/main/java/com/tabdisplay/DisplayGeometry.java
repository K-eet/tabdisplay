package com.tabdisplay;

final class DisplayGeometry {
    record Panel(int width, int height, int dpi) { }

    static Panel panel(int width, int height, float physicalDpi, int densityDpi) {
        int dpi = physicalDpi >= densityDpi / 2f && physicalDpi <= densityDpi * 2f
                ? Math.round(physicalDpi) : densityDpi;
        return new Panel(Math.max(width, height) & ~1, Math.min(width, height) & ~1, dpi);
    }

    record Viewport(int left, int top, int width, int height) {
        int inputX(float x) {
            return Wire.unit((x - left) / (width - 1));
        }

        int inputY(float y) {
            return Wire.unit((y - top) / (height - 1));
        }
    }

    static Viewport fit(int viewWidth, int viewHeight, int streamWidth, int streamHeight) {
        if (viewWidth <= 0 || viewHeight <= 0 || streamWidth <= 0 || streamHeight <= 0) {
            return new Viewport(0, 0, viewWidth, viewHeight);
        }
        double scale = Math.min((double) viewWidth / streamWidth,
                (double) viewHeight / streamHeight);
        int width = Math.max(1, (int) Math.round(streamWidth * scale));
        int height = Math.max(1, (int) Math.round(streamHeight * scale));
        return new Viewport((viewWidth - width) / 2, (viewHeight - height) / 2, width, height);
    }
}

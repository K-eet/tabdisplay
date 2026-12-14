package com.tabdisplay;

import android.app.Activity;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.media.MediaCodec;
import android.media.MediaFormat;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.Looper;
import android.util.DisplayMetrics;
import android.util.Log;
import android.view.Display;
import android.view.Gravity;
import android.view.InputDevice;
import android.view.MotionEvent;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.view.Window;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.view.WindowManager;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.TextView;

import java.io.IOException;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;

/**
 * The tablet half of tabdisplay: behaves like a monitor.
 *
 * Connects to the host daemon through `adb reverse` (localhost:7070),
 * reports the panel size, then shows what it is sent. Video goes
 * MediaCodec -> SurfaceView with no pacing of our own: every decoded frame
 * is handed to the display at once and acknowledged to the host. The
 * pointer is not part of the video; it is a small view moved on top of it,
 * so pointer motion costs one tiny message instead of an encode + decode.
 *
 * Nothing but MediaCodec ever draws into the video Surface: on this device
 * a Surface that has been drawn to with Canvas rejects every later
 * MediaCodec.configure(). Status text and the pointer are separate views.
 */
public class DisplayActivity extends Activity implements SurfaceHolder.Callback {

    private static final String TAG = "tabdisplay";
    private static final String HOST = "localhost";
    private static final int PORT = 7070;
    private static final int RETRY_MS = 300;
    private static final int PEN_GONE_MS = 300;
    private static final String WAITING = "tabdisplay\nwaiting for the computer";
    private static final int FRAME_RATE = 60;
    // The decoder's clocks follow the rate it is told to expect, and left
    // alone it assumes 30 fps. Declaring more than the real rate buys
    // shorter per-frame decode time at some cost in power.
    private static final int OPERATING_RATE = 120;

    private final Handler ui = new Handler(Looper.getMainLooper());
    private FrameLayout root;
    private SurfaceView video;
    private ImageView pointer;
    private TextView status;

    private volatile boolean running;
    private volatile Thread linkThread;
    private volatile Socket socket;

    // Pointer state: written by the link thread, applied on the UI thread.
    private final Object pointerLock = new Object();
    private int ptrX, ptrY, hotX, hotY;
    private boolean ptrVisible;
    private Bitmap ptrSprite;
    private boolean ptrSpriteChanged;
    private boolean ptrUpdateQueued;
    private int streamWidth, streamHeight;   // UI thread
    private DisplayGeometry.Viewport viewport = DisplayGeometry.fit(0, 0, 0, 0);

    // Input forwarding (UI thread), and the link to send it on.
    // Socket writes are not allowed on the UI thread, where input arrives.
    private final ExecutorService inputTx = Executors.newSingleThreadExecutor();
    private volatile Decoder sender;
    private boolean penInRange, fingersDown;
    private final int[] fId = new int[10], fX = new int[10], fY = new int[10];
    private final boolean[] fDown = new boolean[10];

    /** Unplugging the cable is how a monitor is turned off. */
    private final BroadcastReceiver unplugged = new BroadcastReceiver() {
        @Override
        public void onReceive(Context c, Intent i) {
            Log.i(TAG, "power disconnected; closing");
            finishAndRemoveTask();
        }
    };

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        Window w = getWindow();
        w.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        w.getAttributes().layoutInDisplayCutoutMode =
                WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES;

        root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);
        root.addOnLayoutChangeListener((v, l, t, r, b, oldL, oldT, oldR, oldB) -> {
            if (r - l != oldR - oldL || b - t != oldB - oldT) updateVideoGeometry();
        });

        video = new SurfaceView(this);
        video.getHolder().addCallback(this);
        root.addView(video, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT, Gravity.CENTER));

        // The window declares the area under a SurfaceView transparent and
        // the system composer discards whatever the window draws there,
        // except inside the *layout* bounds of views that say they draw.
        // The pointer is moved by translation, which those bounds do not
        // follow, so it would only ever show in its home corner. A
        // full-screen parent that claims to draw keeps the whole window
        // composited over the video.
        FrameLayout overlay = new FrameLayout(this);
        overlay.setWillNotDraw(false);
        root.addView(overlay, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));

        pointer = new ImageView(this);
        pointer.setVisibility(View.GONE);
        overlay.addView(pointer, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.TOP | Gravity.LEFT));

        status = new TextView(this);
        status.setTextColor(0xFF808080);
        status.setTextSize(18);
        status.setGravity(Gravity.CENTER);
        status.setBackgroundColor(Color.BLACK);
        status.setText(WAITING);
        root.addView(status, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));

        setContentView(root);
        hideSystemBars();
        registerReceiver(unplugged, new IntentFilter(Intent.ACTION_POWER_DISCONNECTED));
    }

    @Override
    protected void onDestroy() {
        unregisterReceiver(unplugged);
        inputTx.shutdownNow();
        super.onDestroy();
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) hideSystemBars();
    }

    private void hideSystemBars() {
        Window w = getWindow();
        w.setDecorFitsSystemWindows(false);
        WindowInsetsController c = w.getInsetsController();
        if (c != null) {
            c.hide(WindowInsets.Type.systemBars());
            c.setSystemBarsBehavior(
                    WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
        }
    }

    private void showStatus(Thread owner, String message) {
        ui.post(() -> {
            if (linkThread != owner) return;
            status.setVisibility(message == null ? View.GONE : View.VISIBLE);
            if (message == null) {
                refreshPointer();
            } else {
                status.setText(message);
                pointer.setVisibility(View.GONE);
            }
        });
    }

    // ------------------------------------------------------------------
    // Surface lifecycle: the link (socket + decoder) lives exactly as long
    // as the Surface does.
    // ------------------------------------------------------------------

    @Override
    public void surfaceCreated(SurfaceHolder holder) {
        running = true;
        Thread t = new Thread(new Link(holder.getSurface()), "link");
        linkThread = t;
        t.start();
    }

    @Override
    public void surfaceChanged(SurfaceHolder holder, int format, int w, int h) {
        Log.i(TAG, "surface " + w + "x" + h);
        updateVideoGeometry();
    }

    @Override
    public void surfaceDestroyed(SurfaceHolder holder) {
        running = false;
        Thread t = linkThread;
        linkThread = null;
        closeQuietly(socket);       // the only thing that unblocks a read
        if (t == null) return;
        t.interrupt();
        try {
            t.join(1500);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
        if (t.isAlive()) Log.w(TAG, "link thread outlived its surface");
    }

    private static void closeQuietly(Socket s) {
        if (s == null) return;
        try { s.close(); } catch (IOException ignore) { }
    }

    private DisplayGeometry.Panel panel() {
        Display.Mode mode = getDisplay().getMode();
        DisplayMetrics metrics = getResources().getDisplayMetrics();
        return DisplayGeometry.panel(mode.getPhysicalWidth(), mode.getPhysicalHeight(),
                metrics.xdpi, metrics.densityDpi);
    }

    // ------------------------------------------------------------------
    // Touch and pen: reported to the host, which replays them as a real
    // touchscreen and pen tablet. Nothing is interpreted here.
    // ------------------------------------------------------------------

    private static boolean isStylus(int toolType) {
        return toolType == MotionEvent.TOOL_TYPE_STYLUS
                || toolType == MotionEvent.TOOL_TYPE_ERASER;
    }

    @Override
    public boolean dispatchTouchEvent(MotionEvent e) {
        forwardInput(e);
        return true;
    }

    @Override
    public boolean dispatchGenericMotionEvent(MotionEvent e) {
        if (e.isFromSource(InputDevice.SOURCE_CLASS_POINTER)) {
            forwardInput(e);        // stylus hovering
            return true;
        }
        return super.dispatchGenericMotionEvent(e);
    }

    private void forwardInput(MotionEvent e) {
        Decoder link = sender;
        if (link == null || viewport.width() <= 1 || viewport.height() <= 1) return;
        int action = e.getActionMasked();

        int stylus = -1;
        for (int i = 0; i < e.getPointerCount(); i++) {
            if (isStylus(e.getToolType(i))) stylus = i;
        }
        if (stylus >= 0) {
            // A hand resting on the glass while writing is not a touch.
            if (fingersDown) {
                fingersDown = false;
                post(link, Wire.fingers(0, null, null, null, null));
            }
            forwardPen(link, e, stylus, action);
            return;
        }
        if (penInRange) return;

        int n = Math.min(e.getPointerCount(), 10);
        boolean allUp = action == MotionEvent.ACTION_UP
                || action == MotionEvent.ACTION_CANCEL;
        int lifted = action == MotionEvent.ACTION_POINTER_UP ? e.getActionIndex() : -1;
        for (int i = 0; i < n; i++) {
            fId[i] = e.getPointerId(i);
            fDown[i] = !allUp && i != lifted;
            fX[i] = viewport.inputX(e.getX(i));
            fY[i] = viewport.inputY(e.getY(i));
        }
        fingersDown = !allUp;
        post(link, Wire.fingers(n, fId, fDown, fX, fY));
    }

    private final Runnable penGone = () -> {
        penInRange = false;
        Decoder link = sender;
        if (link != null) post(link, Wire.pen(0, 0, 0, 0, 0, 0));
    };

    private void post(final Decoder link, final byte[] message) {
        inputTx.execute(() -> link.send(message));
    }

    private void forwardPen(Decoder link, MotionEvent e, int i, int action) {
        boolean gone = action == MotionEvent.ACTION_HOVER_EXIT
                || action == MotionEvent.ACTION_CANCEL;
        boolean touching = action == MotionEvent.ACTION_DOWN
                || action == MotionEvent.ACTION_MOVE
                || action == MotionEvent.ACTION_POINTER_DOWN;
        int flags = gone ? 0 : Wire.PEN_IN_RANGE;
        if (touching) flags |= Wire.PEN_TOUCHING;
        if ((e.getButtonState() & MotionEvent.BUTTON_STYLUS_PRIMARY) != 0) {
            flags |= Wire.PEN_BUTTON;
        }
        if (e.getToolType(i) == MotionEvent.TOOL_TYPE_ERASER) flags |= Wire.PEN_ERASER;
        penInRange = !gone;
        // A lifted pen normally goes on to hover, and leaving is reported.
        // If neither follows the lift, treat the pen as gone, or fingers
        // would stay ignored.
        ui.removeCallbacks(penGone);
        if (action == MotionEvent.ACTION_UP) ui.postDelayed(penGone, PEN_GONE_MS);

        // Samples the system batched between frames, oldest first, then
        // the current one: strokes keep their shape at speed.
        int history = touching ? e.getHistorySize() : 0;
        for (int k = 0; k <= history; k++) {
            boolean last = k == history;
            float x = last ? e.getX(i) : e.getHistoricalX(i, k);
            float y = last ? e.getY(i) : e.getHistoricalY(i, k);
            float p = last ? e.getPressure(i) : e.getHistoricalPressure(i, k);
            float tilt = last ? e.getAxisValue(MotionEvent.AXIS_TILT, i)
                    : e.getHistoricalAxisValue(MotionEvent.AXIS_TILT, i, k);
            float dir = last ? e.getOrientation(i) : e.getHistoricalOrientation(i, k);
            // Android: tilt is the angle from upright, orientation the
            // direction the pen leans, 0 = towards the top of the screen.
            double deg = Math.toDegrees(tilt);
            post(link, Wire.pen(flags,
                    viewport.inputX(x), viewport.inputY(y),
                    touching ? Wire.unit(p) : 0,
                    (int) Math.round(Math.sin(dir) * deg),
                    (int) Math.round(-Math.cos(dir) * deg)));
        }
    }

    // ------------------------------------------------------------------
    // Pointer overlay
    // ------------------------------------------------------------------

    private void refreshPointer() {
        synchronized (pointerLock) {
            queuePointerUpdate();
        }
    }

    void resizeVideoSurface(int width, int height) {
        streamWidth = width;
        streamHeight = height;
        video.getHolder().setFixedSize(width, height);
        updateVideoGeometry();
    }

    private void updateVideoGeometry() {
        viewport = DisplayGeometry.fit(root.getWidth(), root.getHeight(),
                streamWidth, streamHeight);
        FrameLayout.LayoutParams params = (FrameLayout.LayoutParams) video.getLayoutParams();
        if (viewport.width() > 0 && viewport.height() > 0
                && (params.width != viewport.width() || params.height != viewport.height())) {
            params.width = viewport.width();
            params.height = viewport.height();
            video.setLayoutParams(params);
        }
        refreshPointer();
    }

    private static float pointerScale(int viewSize, int streamSize) {
        return viewSize > 0 && streamSize > 0 ? (float) viewSize / streamSize : 1f;
    }

    private void queuePointerUpdate() {
        // Caller holds pointerLock. One pending runnable is enough: it
        // applies whatever is newest when it runs.
        if (ptrUpdateQueued) return;
        ptrUpdateQueued = true;
        ui.postAtFrontOfQueue(this::applyPointer);
    }

    private void applyPointer() {
        int x, y;
        boolean visible;
        Bitmap sprite = null;
        synchronized (pointerLock) {
            ptrUpdateQueued = false;
            x = ptrX - hotX;
            y = ptrY - hotY;
            visible = ptrVisible && ptrSprite != null;
            if (ptrSpriteChanged) {
                sprite = ptrSprite;
                ptrSpriteChanged = false;
            }
        }
        float scaleX = pointerScale(viewport.width(), streamWidth);
        float scaleY = pointerScale(viewport.height(), streamHeight);
        if (sprite != null) {
            pointer.setImageBitmap(sprite);
            pointer.setPivotX(0);
            pointer.setPivotY(0);
        }
        pointer.setScaleX(scaleX);
        pointer.setScaleY(scaleY);
        pointer.setTranslationX(viewport.left() + x * scaleX);
        pointer.setTranslationY(viewport.top() + y * scaleY);
        int want = visible && status.getVisibility() != View.VISIBLE
                ? View.VISIBLE : View.GONE;
        if (pointer.getVisibility() != want) pointer.setVisibility(want);
    }

    void onPointerMessage(ByteBuffer b) {
        synchronized (pointerLock) {
            ptrX = b.getInt();
            ptrY = b.getInt();
            ptrVisible = b.get() != 0;
            queuePointerUpdate();
        }
    }

    void onSpriteMessage(ByteBuffer b) {
        int w = b.getInt(), h = b.getInt(), hx = b.getInt(), hy = b.getInt();
        Bitmap bmp = null;
        if (w > 0 && h > 0 && b.remaining() >= w * h * 4) {
            // The compositor's sprite is premultiplied RGBA, which is
            // exactly ARGB_8888's in-memory layout.
            bmp = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888);
            bmp.copyPixelsFromBuffer(b.slice());
        }
        synchronized (pointerLock) {
            ptrSprite = bmp;
            ptrSpriteChanged = true;
            hotX = hx;
            hotY = hy;
            queuePointerUpdate();
        }
    }

    static MediaFormat decoderFormat(String mime, int width, int height) {
        MediaFormat fmt = MediaFormat.createVideoFormat(mime, width, height);
        fmt.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, Wire.MAX_VIDEO_INPUT);
        return fmt;
    }

    static void tuneDecoder(MediaFormat fmt, String name) {
        fmt.setInteger(MediaFormat.KEY_LOW_LATENCY, 1);
        fmt.setInteger(MediaFormat.KEY_PRIORITY, 0);
        fmt.setInteger(MediaFormat.KEY_FRAME_RATE, FRAME_RATE);
        fmt.setInteger(MediaFormat.KEY_OPERATING_RATE, OPERATING_RATE);
        if (name.startsWith("c2.qti.") || name.startsWith("OMX.qcom.")) {
            fmt.setInteger("vendor.qti-ext-dec-low-latency.enable", 1);
            fmt.setInteger("vendor.qti-ext-dec-picture-order.enable", 1);
        }
    }

    // ------------------------------------------------------------------
    // Link: socket + decoder
    // ------------------------------------------------------------------

    final class Link implements Runnable {
        private final Surface surface;
        private final Map<StreamConfig, Set<DecoderSelection.Attempt>> failedAttempts = new HashMap<>();
        private boolean hevcFailed;
        private String decoderError;

        Link(Surface surface) {
            this.surface = surface;
        }

        @Override
        public void run() {
            while (running) {
                try {
                    session();
                } catch (Exception e) {
                    if (!running) return;
                    Log.w(TAG, "link: " + e.getClass().getSimpleName() + ": "
                            + e.getMessage());
                }
                if (!running) return;
                showStatus(Thread.currentThread(), decoderError == null ? WAITING : decoderError);
                try {
                    Thread.sleep(RETRY_MS);
                } catch (InterruptedException e) {
                    return;
                }
            }
        }

        private void session() throws IOException {
            Socket s = new Socket();
            socket = s;
            HandlerThread codecThread = null;
            MediaCodec decoder = null;
            try {
                if (!running) return;
                s.setTcpNoDelay(true);
                s.connect(new InetSocketAddress(HOST, PORT), 2000);
                OutputStream out = s.getOutputStream();
                VideoDecoders decoders = new VideoDecoders();
                sendHello(out, decoders);

                Wire wire = new Wire(s.getInputStream());
                if (!wire.next() || wire.type() != 'C') {
                    throw new IOException("no configuration from host");
                }
                ByteBuffer c = wire.view();
                int version = c.getShort();
                final int width = c.getInt(), height = c.getInt();
                if (version != Wire.VERSION) {
                    throw new IOException("host speaks v" + version);
                }
                DecoderSelection.Codec codec = DecoderSelection.Codec.fromWire(c.get());
                StreamConfig stream = new StreamConfig(codec, width, height);
                Log.i(TAG, "connected: " + width + "x" + height + " " + codec.label);
                Thread owner = Thread.currentThread();
                List<DecoderSelection.Candidate> candidates = decoders.candidates(codec, width, height);

                codecThread = new HandlerThread("codec");
                codecThread.start();
                Handler handler = new Handler(codecThread.getLooper());
                StartedDecoder started;
                try {
                    started = DecoderSelection.start(remainingAttempts(stream, candidates),
                            attempt -> startDecoder(attempt,
                                    decoderFormat(codec.mime, width, height), s, out, handler, owner));
                } catch (IOException e) {
                    reportDecoderFailure(stream, e);
                    return;
                }
                decoder = started.codec();
                Decoder cb = started.callback();
                ui.post(() -> {
                    if (linkThread == owner) resizeVideoSurface(width, height);
                });
                sender = cb;

                cb.activate();
                try {
                    receiveVideo(wire, decoder, cb);
                } finally {
                    recordOutcome(stream, started.attempt(), candidates, cb.rendered, cb.error);
                }
            } finally {
                sender = null;
                if (decoder != null) {
                    try { decoder.stop(); } catch (Exception ignore) { }
                    try { decoder.release(); } catch (Exception ignore) { }
                }
                if (codecThread != null) codecThread.quitSafely();
                socket = null;
                closeQuietly(s);
            }
        }

        List<DecoderSelection.Attempt> remainingAttempts(StreamConfig stream,
                List<DecoderSelection.Candidate> candidates) {
            return DecoderSelection.remaining(candidates, failedAttempts.getOrDefault(stream, Set.of()));
        }

        void sendHello(OutputStream out, VideoDecoders decoders) throws IOException {
            DisplayGeometry.Panel panel = panel();
            int mask = DecoderSelection.advertisedMask(hevcFailed,
                    codec -> !decoders.candidates(codec, panel.width(), panel.height()).isEmpty(),
                    decoders::supportsMime);
            out.write(Wire.hello(panel.width(), panel.height(), panel.dpi(), mask));
            out.flush();
        }

        void recordOutcome(StreamConfig stream, DecoderSelection.Attempt attempt,
                           List<DecoderSelection.Candidate> candidates, boolean rendered,
                           MediaCodec.CodecException error) {
            if (rendered) {
                if (stream.codec() == DecoderSelection.Codec.HEVC) hevcFailed = false;
                decoderError = null;
            } else if (error != null && !error.isTransient()) {
                failedAttempts.computeIfAbsent(stream, key -> new HashSet<>()).add(attempt);
                if (remainingAttempts(stream, candidates).isEmpty()) {
                    reportDecoderFailure(stream, error);
                }
            }
        }

        private void receiveVideo(Wire wire, MediaCodec decoder, Decoder cb) throws IOException {
            while (running && wire.next()) {
                switch (wire.type()) {
                    case 'V':
                        cb.feed(decoder, wire);
                        break;
                    case 'P':
                        onPointerMessage(wire.view());
                        break;
                    case 'S':
                        onSpriteMessage(wire.view());
                        break;
                    case 'T':
                        cb.send(Wire.echo(wire));
                        break;
                    default:
                        break;      // newer host: ignore what we don't know
                }
            }
            Log.i(TAG, "host closed the stream");
        }

        private void reportDecoderFailure(StreamConfig stream, Exception cause) {
            boolean hevc = stream.codec() == DecoderSelection.Codec.HEVC;
            if (hevc) hevcFailed = true;
            String error = "Cannot decode " + stream.codec().label + " at "
                    + stream.width() + " × " + stream.height()
                    + (hevc ? "\nRestart the host with --codec h264."
                            : "\nRestart the host with --codec h264 and a smaller --size.");
            if (!error.equals(decoderError)) Log.w(TAG, error, cause);
            decoderError = error;
        }

        private StartedDecoder startDecoder(DecoderSelection.Attempt attempt,
                                            MediaFormat fmt, Socket s, OutputStream out,
                                            Handler handler, Thread owner) throws IOException {
            if (attempt.tuned()) tuneDecoder(fmt, attempt.name());
            MediaCodec decoder = MediaCodec.createByCodecName(attempt.name());
            Decoder cb = new Decoder(s, out, owner);
            try {
                decoder.setCallback(cb, handler);   // selects async mode
                decoder.configure(fmt, surface, null, 0);
                decoder.start();
            } catch (RuntimeException e) {
                try {
                    decoder.release();
                } catch (RuntimeException releaseError) {
                    e.addSuppressed(releaseError);
                }
                throw e;
            }
            Log.i(TAG, "decoder " + attempt.name() + (attempt.tuned() ? " (tuned)" : ""));
            return new StartedDecoder(attempt, decoder, cb);
        }
    }

    record StreamConfig(DecoderSelection.Codec codec, int width, int height) { }

    private record StartedDecoder(DecoderSelection.Attempt attempt, MediaCodec codec,
                                  Decoder callback) { }

    /**
     * One decoder's callbacks (codec thread) plus the feeding side (link
     * thread). Free input buffers travel between the two through a queue.
     */
    final class Decoder extends MediaCodec.Callback {
        private final Socket socket;
        private final OutputStream out;
        private final Thread owner;
        private final LinkedBlockingQueue<Integer> freeInputs = new LinkedBlockingQueue<>();
        private final ConcurrentHashMap<Long, Long> arrivedNs = new ConcurrentHashMap<>();
        private volatile MediaCodec.CodecException error;
        private volatile boolean active;
        private volatile boolean rendered;

        Decoder(Socket socket, OutputStream out, Thread owner) {
            this.socket = socket;
            this.out = out;
            this.owner = owner;
        }

        void activate() {
            active = true;
            if (error != null) closeQuietly(socket);
        }

        /** Queue the access unit in {@code wire}; waits for an input buffer. */
        void feed(MediaCodec decoder, Wire wire) throws IOException {
            Integer idx = null;
            while (idx == null) {
                if (!running) return;
                if (error != null) throw new IOException("decoder error", error);
                try {
                    idx = freeInputs.poll(100, TimeUnit.MILLISECONDS);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    throw new IOException("interrupted");
                }
            }
            ByteBuffer v = wire.view();
            long ts = v.getLong();
            int len = wire.length() - Wire.VIDEO_HEADER;
            ByteBuffer in = decoder.getInputBuffer(idx);
            if (in == null || len > in.capacity()) {
                throw new IOException("access unit of " + len + " B does not fit");
            }
            in.clear();
            in.put(wire.payload(), Wire.VIDEO_HEADER, len);
            arrivedNs.put(ts, System.nanoTime());
            decoder.queueInputBuffer(idx, 0, len, ts, 0);
        }

        /** Callable from either thread. */
        void send(byte[] message) {
            try {
                synchronized (out) {
                    out.write(message);
                }
            } catch (IOException ignore) {
                // the link thread will notice the dead socket
            }
        }

        @Override
        public void onInputBufferAvailable(MediaCodec codec, int index) {
            freeInputs.offer(index);
        }

        @Override
        public void onOutputBufferAvailable(MediaCodec codec, int index,
                                            MediaCodec.BufferInfo info) {
            long now = System.nanoTime();
            try {
                // An explicit "now" timestamp: show at the next vsync, and
                // if two frames are due at the same vsync the display
                // keeps the newer one instead of queueing both.
                codec.releaseOutputBuffer(index, now);
            } catch (IllegalStateException e) {
                return;             // codec is being stopped
            }
            if (!rendered) {
                rendered = true;
                showStatus(owner, null);
            }
            Long arrived = arrivedNs.remove(info.presentationTimeUs);
            int held = arrived == null ? 0 : (int) ((now - arrived) / 1000);
            send(Wire.ack(info.presentationTimeUs, held));
            if (arrivedNs.size() > 64) arrivedNs.clear();   // frames the codec dropped
        }

        @Override
        public void onError(MediaCodec codec, MediaCodec.CodecException e) {
            Log.w(TAG, "decoder error: " + e.getDiagnosticInfo());
            error = e;
            // Wake the link if it is blocked waiting for its next packet.
            if (active) closeQuietly(socket);
        }

        @Override
        public void onOutputFormatChanged(MediaCodec codec, MediaFormat format) {
            Log.i(TAG, "output format: " + format);
        }
    }
}

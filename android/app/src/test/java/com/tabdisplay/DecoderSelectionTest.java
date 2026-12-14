package com.tabdisplay;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertThrows;

import java.io.IOException;
import java.util.ArrayList;
import java.util.List;
import java.util.Set;
import org.junit.Test;

public class DecoderSelectionTest {
    @Test
    public void failedHevcIsNotOfferedOnTheNextHello() {
        List<DecoderSelection.Codec> queried = new ArrayList<>();
        assertEquals(Wire.CODEC_HEVC | Wire.CODEC_H264,
                DecoderSelection.advertisedMask(false, codec -> true, codec -> false));
        assertEquals(Wire.CODEC_H264, DecoderSelection.advertisedMask(true, codec -> {
            queried.add(codec);
            return true;
        }, codec -> false));
        assertEquals(List.of(DecoderSelection.Codec.H264), queried);
    }

    @Test
    public void emptyPanelProbeFallsBackToDecodersByMimeWithoutReadvertisingFailedHevc() {
        assertEquals(Wire.CODEC_HEVC,
                DecoderSelection.advertisedMask(false, codec -> false,
                        codec -> codec == DecoderSelection.Codec.HEVC));
        assertEquals(Wire.CODEC_H264,
                DecoderSelection.advertisedMask(true, codec -> false, codec -> true));
    }

    @Test
    public void noKnownDecoderStillAllowsAnH264ConfigurationFromTheHost() {
        assertEquals(Wire.CODEC_H264,
                DecoderSelection.advertisedMask(false, codec -> false, codec -> false));
    }

    @Test
    public void retriesWithoutHintsThenFallsBackToSoftware() throws IOException {
        var software = new DecoderSelection.Candidate("software", false, false);
        var hardware = new DecoderSelection.Candidate("hardware", true, false);
        var lowLatency = new DecoderSelection.Candidate("low-latency", true, true);
        List<String> attempts = new ArrayList<>();

        String selected = DecoderSelection.start(
                DecoderSelection.remaining(List.of(software, hardware, lowLatency), Set.of()),
                attempt -> {
                    attempts.add(attempt.name() + ":" + attempt.tuned());
                    if (!attempt.name().equals(software.name())) {
                        throw new IllegalArgumentException("configure");
                    }
                    assertFalse(attempt.tuned());
                    return attempt.name();
                });

        assertEquals("software", selected);
        assertEquals(List.of("low-latency:true", "low-latency:false", "hardware:true",
                "hardware:false", "software:false"), attempts);
    }

    @Test
    public void successfulPlainConfigurationKeepsTheHardwareDecoder() throws IOException {
        var software = new DecoderSelection.Candidate("software", false, false);
        var hardware = new DecoderSelection.Candidate("hardware", true, true);
        assertEquals("hardware", DecoderSelection.start(
                DecoderSelection.remaining(List.of(software, hardware), Set.of()),
                attempt -> {
                    if (attempt.tuned()) throw new IOException("tuned configuration rejected");
                    return attempt.name();
                }));
    }

    @Test
    public void reconnectSkipsOnlyTheAttemptThatFailedBeforeItsFirstFrame() throws IOException {
        var hardware = new DecoderSelection.Candidate("hardware", true, true);
        var software = new DecoderSelection.Candidate("software", false, false);
        var candidates = List.of(hardware, software);
        var tuned = new DecoderSelection.Attempt("hardware", true);
        var plain = new DecoderSelection.Attempt("hardware", false);
        var fallback = new DecoderSelection.Attempt("software", false);
        assertEquals(plain, DecoderSelection.start(
                DecoderSelection.remaining(candidates, Set.of(tuned)), attempt -> attempt));
        assertEquals(fallback, DecoderSelection.start(
                DecoderSelection.remaining(candidates, Set.of(tuned, plain)), attempt -> attempt));
        var remaining = DecoderSelection.remaining(candidates, Set.of(tuned, plain, fallback));
        assertThrows(IOException.class, () -> DecoderSelection.start(remaining, attempt -> attempt));
    }

    @Test
    public void reportsAllStartupFailuresAndRejectsUnknownWireCodec() {
        var software = new DecoderSelection.Attempt("software", false);
        IOException failure = assertThrows(IOException.class,
                () -> DecoderSelection.start(List.of(software), attempt -> {
                    throw new IOException("unavailable");
                }));
        assertEquals("unavailable", failure.getSuppressed()[0].getMessage());
        assertThrows(IOException.class, () -> DecoderSelection.Codec.fromWire(2));
    }
}

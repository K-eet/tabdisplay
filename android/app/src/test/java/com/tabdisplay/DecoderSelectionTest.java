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
                DecoderSelection.advertisedMask(false, codec -> true));
        assertEquals(Wire.CODEC_H264, DecoderSelection.advertisedMask(true, codec -> {
            queried.add(codec);
            return true;
        }));
        assertEquals(List.of(DecoderSelection.Codec.H264), queried);
        assertEquals(0, DecoderSelection.advertisedMask(true, codec -> false));
    }

    @Test
    public void retriesWithoutHintsThenFallsBackToSoftware() throws IOException {
        var software = new DecoderSelection.Candidate("software", false, false);
        var hardware = new DecoderSelection.Candidate("hardware", true, false);
        var lowLatency = new DecoderSelection.Candidate("low-latency", true, true);
        List<String> attempts = new ArrayList<>();

        String selected = DecoderSelection.start(List.of(software, hardware, lowLatency),
                (candidate, tuned) -> {
                    attempts.add(candidate.name() + ":" + tuned);
                    if (candidate.hardware()) throw new IllegalArgumentException("configure");
                    assertFalse(tuned);
                    return candidate.name();
                });

        assertEquals("software", selected);
        assertEquals(List.of("low-latency:true", "low-latency:false", "hardware:true",
                "hardware:false", "software:false"), attempts);
    }

    @Test
    public void successfulPlainConfigurationKeepsTheHardwareDecoder() throws IOException {
        var software = new DecoderSelection.Candidate("software", false, false);
        var hardware = new DecoderSelection.Candidate("hardware", true, true);
        assertEquals("hardware", DecoderSelection.start(List.of(software, hardware),
                (candidate, tuned) -> {
                    if (tuned) throw new IOException("tuned configuration rejected");
                    return candidate.name();
                }));
    }

    @Test
    public void reconnectSkipsDecodersThatFailedBeforeTheirFirstFrame() throws IOException {
        var hardware = new DecoderSelection.Candidate("hardware", true, true);
        var software = new DecoderSelection.Candidate("software", false, false);
        var candidates = List.of(hardware, software);
        assertEquals("software", DecoderSelection.start(
                DecoderSelection.remaining(candidates, Set.of("hardware")),
                (candidate, tuned) -> candidate.name()));
        var remaining = DecoderSelection.remaining(candidates, Set.of("hardware", "software"));
        assertThrows(IOException.class, () -> DecoderSelection.start(remaining,
                (candidate, tuned) -> candidate.name()));
    }

    @Test
    public void reportsAllStartupFailuresAndRejectsUnknownWireCodec() {
        var software = new DecoderSelection.Candidate("software", false, false);
        IOException failure = assertThrows(IOException.class,
                () -> DecoderSelection.start(List.of(software), (candidate, tuned) -> {
                    throw new IOException("unavailable");
                }));
        assertEquals("unavailable", failure.getSuppressed()[0].getMessage());
        assertThrows(IOException.class, () -> DecoderSelection.Codec.fromWire(2));
    }
}

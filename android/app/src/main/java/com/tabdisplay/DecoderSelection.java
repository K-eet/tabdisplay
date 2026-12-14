package com.tabdisplay;

import java.io.IOException;
import java.util.Comparator;
import java.util.List;
import java.util.Set;
import java.util.function.Predicate;
import java.util.stream.Collectors;
import java.util.stream.Stream;

final class DecoderSelection {
    enum Codec {
        HEVC(1, Wire.CODEC_HEVC, "video/hevc", "HEVC"),
        H264(0, Wire.CODEC_H264, "video/avc", "H.264");

        final int id;
        final int mask;
        final String mime;
        final String label;

        Codec(int id, int mask, String mime, String label) {
            this.id = id;
            this.mask = mask;
            this.mime = mime;
            this.label = label;
        }

        static Codec fromWire(int id) throws IOException {
            for (Codec codec : values()) {
                if (codec.id == id) return codec;
            }
            throw new IOException("unknown stream codec " + id);
        }
    }

    record Candidate(String name, boolean hardware, boolean lowLatency) { }

    record Attempt(String name, boolean tuned) { }

    interface Starter<T> {
        T start(Attempt attempt) throws IOException;
    }

    static int advertisedMask(boolean hevcFailed, Predicate<Codec> supportsPanel,
                              Predicate<Codec> supportsMime) {
        int mask = supportedMask(hevcFailed, supportsPanel);
        if (mask == 0) mask = supportedMask(hevcFailed, supportsMime);
        // Keep the handshake alive so the host can offer a smaller H.264 stream.
        return mask != 0 ? mask : Wire.CODEC_H264;
    }

    private static int supportedMask(boolean hevcFailed, Predicate<Codec> supported) {
        int mask = 0;
        for (Codec codec : Codec.values()) {
            if ((!hevcFailed || codec != Codec.HEVC) && supported.test(codec)) {
                mask |= codec.mask;
            }
        }
        return mask;
    }

    static List<Attempt> remaining(List<Candidate> candidates, Set<Attempt> failed) {
        return candidates.stream()
                .sorted(Comparator.comparing(Candidate::hardware).reversed()
                        .thenComparing(Comparator.comparing(Candidate::lowLatency).reversed()))
                .flatMap(candidate -> {
                    Attempt plain = new Attempt(candidate.name(), false);
                    return candidate.hardware() || candidate.lowLatency()
                            ? Stream.of(new Attempt(candidate.name(), true), plain)
                            : Stream.of(plain);
                })
                .filter(attempt -> !failed.contains(attempt))
                .collect(Collectors.toList());
    }

    static <T> T start(List<Attempt> attempts, Starter<T> starter)
            throws IOException {
        IOException failure = new IOException("no decoder could start");
        for (Attempt attempt : attempts) {
            try {
                return starter.start(attempt);
            } catch (IOException | RuntimeException e) {
                failure.addSuppressed(e);
            }
        }
        throw failure;
    }
}

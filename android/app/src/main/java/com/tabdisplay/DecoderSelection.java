package com.tabdisplay;

import java.io.IOException;
import java.util.Comparator;
import java.util.List;
import java.util.Set;
import java.util.function.Predicate;
import java.util.stream.Collectors;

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

    interface Starter<T> {
        T start(Candidate candidate, boolean tuned) throws IOException;
    }

    static int advertisedMask(boolean hevcFailed, Predicate<Codec> supported) {
        int mask = 0;
        for (Codec codec : Codec.values()) {
            if ((!hevcFailed || codec != Codec.HEVC) && supported.test(codec)) {
                mask |= codec.mask;
            }
        }
        return mask;
    }

    static List<Candidate> remaining(List<Candidate> candidates, Set<String> failed) {
        return candidates.stream()
                .filter(candidate -> !failed.contains(candidate.name()))
                .collect(Collectors.toList());
    }

    static <T> T start(List<Candidate> candidates, Starter<T> starter)
            throws IOException {
        IOException failure = new IOException("no decoder could start");
        List<Candidate> ordered = candidates.stream()
                .sorted(Comparator.comparing(Candidate::hardware).reversed()
                        .thenComparing(Comparator.comparing(Candidate::lowLatency).reversed()))
                .collect(Collectors.toList());
        for (Candidate candidate : ordered) {
            if (candidate.hardware() || candidate.lowLatency()) {
                try {
                    return starter.start(candidate, true);
                } catch (IOException | RuntimeException e) {
                    failure.addSuppressed(e);
                }
            }
            try {
                return starter.start(candidate, false);
            } catch (IOException | RuntimeException e) {
                failure.addSuppressed(e);
            }
        }
        throw failure;
    }
}

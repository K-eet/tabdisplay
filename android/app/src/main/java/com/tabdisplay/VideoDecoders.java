package com.tabdisplay;

import android.media.MediaCodecInfo;
import android.media.MediaCodecList;
import android.media.MediaFormat;
import android.util.Log;

import java.util.ArrayList;
import java.util.List;

final class VideoDecoders {
    private final MediaCodecInfo[] codecs =
            new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos();

    boolean supportsMime(DecoderSelection.Codec codec) {
        for (MediaCodecInfo info : codecs) {
            if (decoderType(info, codec) != null) return true;
        }
        return false;
    }

    List<DecoderSelection.Candidate> candidates(DecoderSelection.Codec codec,
                                                int width, int height) {
        List<DecoderSelection.Candidate> candidates = new ArrayList<>();
        MediaFormat probe = MediaFormat.createVideoFormat(codec.mime, width, height);
        for (MediaCodecInfo info : codecs) {
            String type = decoderType(info, codec);
            if (type == null) continue;
            try {
                MediaCodecInfo.CodecCapabilities capabilities = info.getCapabilitiesForType(type);
                if (capabilities.isFormatSupported(probe)) {
                    candidates.add(new DecoderSelection.Candidate(info.getName(),
                            info.isHardwareAccelerated(), capabilities.isFeatureSupported(
                                    MediaCodecInfo.CodecCapabilities.FEATURE_LowLatency)));
                }
            } catch (RuntimeException e) {
                Log.w("tabdisplay", "cannot query " + info.getName(), e);
            }
        }
        return candidates;
    }

    private static String decoderType(MediaCodecInfo info, DecoderSelection.Codec codec) {
        if (info.isEncoder() || info.isAlias()) return null;
        for (String type : info.getSupportedTypes()) {
            if (codec.mime.equalsIgnoreCase(type)) return type;
        }
        return null;
    }
}

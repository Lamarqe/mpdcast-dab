/* Copyright (C) 2024 Lamarqe
 *
 * This program is free software: you can redistribute it and/or modify it
 * under the terms of the GNU General Public License
 * as published by the Free Software Foundation, version 3.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty
 * of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
 * See the GNU General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with this program. If not, see <https://www.gnu.org/licenses/>.
 */

#ifndef TS_ENCODER_H_
#define TS_ENCODER_H_

#include <cstdint>
#include <string>

extern "C" {
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libswscale/swscale.h>
}
#if LIBAVFORMAT_VERSION_MAJOR < 60
#error "FFmpeg 6 (libavformat 60) or newer is required for the MPEG-TS encoder!"
#endif

// --- TsEncoder -----------------------------------------------------------------
// Multiplexes the original DAB+ audio (HE-AAC in LOAS/LATM, as provided by the untouched stream)
// and the slideshow pictures (encoded as MPEG-2 video) into an MPEG transport stream.
class TsEncoder {
private:
	AVFormatContext *fmt;
	AVIOContext *avio;
	AVCodecContext *video_ctx;
	AVStream *audio_stream;
	AVStream *video_stream;
	AVFrame *picture;
	AVPacket *packet;

	int64_t audio_ms;
	int64_t video_frames;
	std::string output;

	void Cleanup();
	void AddAudio();
	void OpenVideo();
	void EncodeFrame(AVCodecContext *ctx, AVStream *stream, AVFrame *frame);
	AVFrame* DecodeImage(const std::string& data, AVCodecID codec_id);
	static AVFrame* AllocPicture();
#if LIBAVFORMAT_VERSION_MAJOR >= 61
	static int WritePacket(void *opaque, const uint8_t *buf, int buf_size);
#else
	static int WritePacket(void *opaque, uint8_t *buf, int buf_size);
#endif
public:
	explicit TsEncoder(const std::string& service_name);
	~TsEncoder();
	TsEncoder(const TsEncoder&) = delete;
	TsEncoder& operator=(const TsEncoder&) = delete;

	// Multiplexes one LOAS/LATM audio frame of the given duration.
	// Returns the generated transport stream data (complete TS packets only).
	std::string MuxAudio(const std::string& latm, int duration_ms);
	// Replaces the displayed picture (JPEG, PNG, GIF or BMP). Returns false if it can not be decoded.
	bool SetPicture(const std::string& data, const std::string& mime_type);
};

#endif /* TS_ENCODER_H_ */

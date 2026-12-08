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

#include "ts_encoder.h"

#include <cstring>
#include <stdexcept>

extern "C" {
#include <libavutil/channel_layout.h>
}

static constexpr int VIDEO_WIDTH    = 320;  // DAB slideshow standard resolution
static constexpr int VIDEO_HEIGHT   = 240;
static constexpr int VIDEO_FPS      = 25;   // MPEG-2 only supports standard frame rates
static constexpr int VIDEO_GOP      = 2 * VIDEO_FPS;  // key frame every two seconds, so players can join fast
static constexpr int VIDEO_BITRATE  = 400000;
static constexpr AVRational MS_TIME_BASE = {1, 1000};
static constexpr int IO_BUFFER_SIZE = 32768;
static constexpr size_t TS_PACKET_SIZE = 188;

static std::string ErrorString(int error) {
	char err[AV_ERROR_MAX_STRING_SIZE];
	av_strerror(error, err, sizeof(err));
	return std::string(err);
}

static void Check(int result, const char *what) {
	if(result < 0)
		throw std::runtime_error(std::string("TsEncoder: error while ") + what + ": " + ErrorString(result));
}


TsEncoder::TsEncoder(const std::string& service_name) {
	fmt = nullptr;
	avio = nullptr;
	video_ctx = nullptr;
	audio_stream = nullptr;
	video_stream = nullptr;
	picture = nullptr;
	packet = nullptr;
	audio_ms = 0;
	video_frames = 0;

	// errors are reported via exceptions or return values; avoid flooding stderr
	av_log_set_level(AV_LOG_FATAL);

	try {
		Check(avformat_alloc_output_context2(&fmt, nullptr, "mpegts", nullptr), "avformat_alloc_output_context2");
		av_dict_set(&fmt->metadata, "service_name", service_name.c_str(), 0);
		av_dict_set(&fmt->metadata, "service_provider", "MpdCast DAB", 0);
		// hand out every packet right away, the stream is live
		fmt->flags |= AVFMT_FLAG_FLUSH_PACKETS | AVFMT_FLAG_CUSTOM_IO;

		uint8_t *io_buffer = (uint8_t*) av_malloc(IO_BUFFER_SIZE);
		if(io_buffer)
			avio = avio_alloc_context(io_buffer, IO_BUFFER_SIZE, 1, this, nullptr, WritePacket, nullptr);
		if(!avio) {
			av_free(io_buffer);
			throw std::runtime_error("TsEncoder: error while allocating IO context");
		}
		fmt->pb = avio;

		packet = av_packet_alloc();
		if(!packet)
			throw std::runtime_error("TsEncoder: error while allocating packet");

		AddAudio();
		OpenVideo();

		Check(avformat_write_header(fmt, nullptr), "avformat_write_header");
	} catch(...) {
		Cleanup();
		throw;
	}
}

TsEncoder::~TsEncoder() {
	Cleanup();
}

void TsEncoder::Cleanup() {
	avcodec_free_context(&video_ctx);
	av_frame_free(&picture);
	av_packet_free(&packet);
	if(avio) {
		// the IO buffer may have been reallocated by FFmpeg
		av_freep(&avio->buffer);
		avio_context_free(&avio);
	}
	if(fmt) {
		fmt->pb = nullptr;
		avformat_free_context(fmt);
		fmt = nullptr;
	}
}

void TsEncoder::AddAudio() {
	// The audio is passed through unchanged: LOAS/LATM is carried as stream type 0x11.
	// It signals the AudioSpecificConfig (HE-AAC, 960 transform) inband.
	audio_stream = avformat_new_stream(fmt, nullptr);
	if(!audio_stream)
		throw std::runtime_error("TsEncoder: error while creating audio stream");
	audio_stream->codecpar->codec_type = AVMEDIA_TYPE_AUDIO;
	audio_stream->codecpar->codec_id = AV_CODEC_ID_AAC_LATM;
	// libavformat requires these parameters for audio streams. They are not written to the
	// transport stream, the decoder takes the actual values from the inband AudioSpecificConfig.
	audio_stream->codecpar->sample_rate = 48000;
	av_channel_layout_default(&audio_stream->codecpar->ch_layout, 2);
	audio_stream->time_base = MS_TIME_BASE;
}

void TsEncoder::OpenVideo() {
	const AVCodec *codec = avcodec_find_encoder(AV_CODEC_ID_MPEG2VIDEO);
	if(!codec)
		throw std::runtime_error("TsEncoder: no MPEG-2 video encoder available");

	video_ctx = avcodec_alloc_context3(codec);
	if(!video_ctx)
		throw std::runtime_error("TsEncoder: error while allocating video encoder");
	video_ctx->width = VIDEO_WIDTH;
	video_ctx->height = VIDEO_HEIGHT;
	video_ctx->pix_fmt = AV_PIX_FMT_YUV420P;
	video_ctx->time_base = AVRational{1, VIDEO_FPS};
	video_ctx->framerate = AVRational{VIDEO_FPS, 1};
	video_ctx->gop_size = VIDEO_GOP;
	video_ctx->max_b_frames = 0;
	video_ctx->bit_rate = VIDEO_BITRATE;
	Check(avcodec_open2(video_ctx, codec, nullptr), "opening the MPEG-2 video encoder");

	video_stream = avformat_new_stream(fmt, nullptr);
	if(!video_stream)
		throw std::runtime_error("TsEncoder: error while creating video stream");
	Check(avcodec_parameters_from_context(video_stream->codecpar, video_ctx), "avcodec_parameters_from_context");
	video_stream->time_base = video_ctx->time_base;

	// black picture until the first slide arrives
	picture = AllocPicture();
	for(int plane = 0; plane < 3; plane++) {
		int height = plane == 0 ? VIDEO_HEIGHT : VIDEO_HEIGHT / 2;
		memset(picture->data[plane], plane == 0 ? 16 : 128, (size_t) picture->linesize[plane] * height);
	}
}

AVFrame* TsEncoder::AllocPicture() {
	AVFrame *frame = av_frame_alloc();
	if(!frame)
		throw std::runtime_error("TsEncoder: error while allocating picture");
	frame->format = AV_PIX_FMT_YUV420P;
	frame->width = VIDEO_WIDTH;
	frame->height = VIDEO_HEIGHT;
	int result = av_frame_get_buffer(frame, 0);
	if(result < 0) {
		av_frame_free(&frame);
		Check(result, "allocating the picture");
	}
	return frame;
}

#if LIBAVFORMAT_VERSION_MAJOR >= 61
int TsEncoder::WritePacket(void *opaque, const uint8_t *buf, int buf_size) {
#else
int TsEncoder::WritePacket(void *opaque, uint8_t *buf, int buf_size) {
#endif
	TsEncoder *encoder = (TsEncoder*) opaque;
	encoder->output.append((const char*) buf, buf_size);
	return buf_size;
}

void TsEncoder::EncodeFrame(AVCodecContext *ctx, AVStream *stream, AVFrame *frame) {
	Check(avcodec_send_frame(ctx, frame), "avcodec_send_frame");
	while(true) {
		int result = avcodec_receive_packet(ctx, packet);
		if(result == AVERROR(EAGAIN) || result == AVERROR_EOF)
			break;
		Check(result, "avcodec_receive_packet");
		av_packet_rescale_ts(packet, ctx->time_base, stream->time_base);
		packet->stream_index = stream->index;
		// takes ownership of the packet data
		Check(av_interleaved_write_frame(fmt, packet), "av_interleaved_write_frame");
	}
}

std::string TsEncoder::MuxAudio(const std::string& latm, int duration_ms) {
	if(!latm.empty()) {
		Check(av_new_packet(packet, latm.size()), "av_new_packet");
		memcpy(packet->data, latm.data(), latm.size());
		packet->pts = audio_ms;
		packet->dts = audio_ms;
		packet->duration = duration_ms;
		packet->flags |= AV_PKT_FLAG_KEY;
		packet->stream_index = audio_stream->index;
		av_packet_rescale_ts(packet, MS_TIME_BASE, audio_stream->time_base);
		// takes ownership of the packet data
		Check(av_interleaved_write_frame(fmt, packet), "av_interleaved_write_frame");
	}
	audio_ms += duration_ms;

	// keep the video track in sync with the audio clock
	int64_t target_frames = audio_ms * VIDEO_FPS / 1000;
	while(video_frames < target_frames) {
		// the picture is never modified once created, so the encoder may keep references to it
		picture->pts = video_frames++;
		EncodeFrame(video_ctx, video_stream, picture);
	}

	// Only hand out complete TS packets. So the output can be shared by multiple clients,
	// each one joining at a chunk boundary
	avio_flush(avio);
	size_t complete = output.size() - output.size() % TS_PACKET_SIZE;
	std::string result = output.substr(0, complete);
	output.erase(0, complete);
	return result;
}

AVFrame* TsEncoder::DecodeImage(const std::string& data, AVCodecID codec_id) {
	const AVCodec *codec = avcodec_find_decoder(codec_id);
	if(!codec)
		return nullptr;

	AVCodecContext *ctx = avcodec_alloc_context3(codec);
	AVPacket *image_packet = av_packet_alloc();
	AVFrame *frame = av_frame_alloc();
	bool ok = ctx && image_packet && frame
	       && avcodec_open2(ctx, codec, nullptr) >= 0
	       && av_new_packet(image_packet, data.size()) >= 0;
	if(ok) {
		memcpy(image_packet->data, data.data(), data.size());
		ok = avcodec_send_packet(ctx, image_packet) >= 0;
		// signal end of stream, so the decoder outputs the picture right away
		avcodec_send_packet(ctx, nullptr);
		ok = ok && avcodec_receive_frame(ctx, frame) >= 0;
	}
	avcodec_free_context(&ctx);
	av_packet_free(&image_packet);
	if(!ok)
		av_frame_free(&frame);
	return frame;
}

bool TsEncoder::SetPicture(const std::string& data, const std::string& mime_type) {
	AVCodecID codec_id;
	if(mime_type == "image/jpeg")
		codec_id = AV_CODEC_ID_MJPEG;
	else if(mime_type == "image/png")
		codec_id = AV_CODEC_ID_PNG;
	else if(mime_type == "image/gif")
		codec_id = AV_CODEC_ID_GIF;
	else if(mime_type == "image/bmp")
		codec_id = AV_CODEC_ID_BMP;
	else
		return false;

	AVFrame *image = DecodeImage(data, codec_id);
	if(!image)
		return false;

	// scale to the video size. The new frame is not flagged as key frame,
	// so the encoder can continue its GOP structure
	AVFrame *scaled = av_frame_alloc();
	SwsContext *sws = sws_getContext(image->width, image->height, (AVPixelFormat) image->format,
	                                 VIDEO_WIDTH, VIDEO_HEIGHT, AV_PIX_FMT_YUV420P,
	                                 SWS_BICUBIC, nullptr, nullptr, nullptr);
	bool ok = scaled && sws;
	if(ok) {
		scaled->format = AV_PIX_FMT_YUV420P;
		scaled->width = VIDEO_WIDTH;
		scaled->height = VIDEO_HEIGHT;
		ok = av_frame_get_buffer(scaled, 0) >= 0
		  && sws_scale(sws, image->data, image->linesize, 0, image->height,
		               scaled->data, scaled->linesize) > 0;
	}
	sws_freeContext(sws);
	av_frame_free(&image);
	if(!ok) {
		av_frame_free(&scaled);
		return false;
	}

	// the encoder holds its own references to the previous picture, if still needed
	av_frame_free(&picture);
	picture = scaled;
	return true;
}

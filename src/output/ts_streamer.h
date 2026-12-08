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

#ifndef TS_STREAMER_H_
#define TS_STREAMER_H_

#include <cstddef>
#include <cstdint>
#include <functional>
#include <memory>
#include <mutex>
#include <string>

#include "ts_encoder.h"

// --- TsStreamer -----------------------------------------------------------------
// MPEG-TS stream of one DAB+ service: multiplexes its untouched audio stream and its slideshow.
// Audio and pictures are passed in from the decoder thread, Start/Stop may be called from any thread.
// The callbacks are called from the decoder thread, without any internal lock held.
// Each started stream has a new generation, which is passed with its data. So the receiver can
// drop data of a stopped stream, which arrives late.
class TsStreamer {
public:
	using DataCallback  = std::function<void(const std::string& data, int generation)>;
	using ErrorCallback = std::function<void(const std::string& error, int generation)>;

	TsStreamer(DataCallback on_data, ErrorCallback on_error);
	TsStreamer(const TsStreamer&) = delete;
	TsStreamer& operator=(const TsStreamer&) = delete;

	// Starts the stream, if not running yet. Returns its generation.
	int Start(const std::string& service_name);
	void Stop();

	// One LOAS/LATM audio frame of the untouched stream. Ignored while the stream is stopped.
	void ProcessAudio(const uint8_t *data, size_t len, size_t duration_ms);
	// New slideshow picture. It is kept for streams started later on.
	// Returns false if the running stream can not decode it.
	bool SetPicture(const std::string& data, const std::string& mime_type);

private:
	DataCallback on_data;
	ErrorCallback on_error;

	std::mutex mutex;
	std::unique_ptr<TsEncoder> encoder;
	int generation;
	std::string last_picture;
	std::string last_picture_mime_type;
};

#endif /* TS_STREAMER_H_ */

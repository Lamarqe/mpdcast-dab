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

#include "ts_streamer.h"

#include <stdexcept>
#include <utility>


TsStreamer::TsStreamer(DataCallback on_data, ErrorCallback on_error) :
	on_data(std::move(on_data)),
	on_error(std::move(on_error)),
	generation(0) {
}

int TsStreamer::Start(const std::string& service_name) {
	std::lock_guard<std::mutex> lock(mutex);
	if(!encoder) {
		encoder = std::make_unique<TsEncoder>(service_name);
		generation++;
		if(!last_picture.empty())
			encoder->SetPicture(last_picture, last_picture_mime_type);
	}
	return generation;
}

void TsStreamer::Stop() {
	std::lock_guard<std::mutex> lock(mutex);
	encoder.reset();
}

void TsStreamer::ProcessAudio(const uint8_t *data, size_t len, size_t duration_ms) {
	std::string ts;
	std::string error;
	int ts_generation;
	{
		std::lock_guard<std::mutex> lock(mutex);
		if(!encoder)
			return;
		ts_generation = generation;
		try {
			ts = encoder->MuxAudio(std::string((const char*) data, len), duration_ms);
		} catch(const std::exception& ex) {
			error = ex.what();
			encoder.reset();
		}
	}

	// call back without holding the lock, so the receiver may call Start/Stop
	if(!error.empty())
		on_error(error, ts_generation);
	else if(!ts.empty())
		on_data(ts, ts_generation);
}

bool TsStreamer::SetPicture(const std::string& data, const std::string& mime_type) {
	std::lock_guard<std::mutex> lock(mutex);
	last_picture = data;
	last_picture_mime_type = mime_type;
	return !encoder || encoder->SetPicture(last_picture, last_picture_mime_type);
}

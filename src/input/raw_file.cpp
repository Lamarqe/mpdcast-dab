/* Copyright (C) 2026 Lamarqe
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

#include "raw_file.h"

#include <chrono>
#include <iostream>
#include <stdexcept>
#include <vector>

const std::string CRawFile::PREFIX_REALTIME = "rawfile:";
const std::string CRawFile::PREFIX_FAST     = "rawfile-fast:";

// sample rate of DAB mode I, as recorded by rtl_sdr: 2 bytes (I and Q) per sample
static const int SAMPLE_RATE = 2048000;
// read 8 ms per chunk
static const size_t CHUNK_BYTES = 2 * 16384;
// about 1 second of samples (size must be a power of 2)
static const int32_t BUFFER_BYTES = 4 * 1024 * 1024;
// upper bound of the samples the OFDM processor requests at once (null symbol: 2656)
static const int32_t MAX_REQUEST_SAMPLES = 4096;

CRawFile::CRawFile(const std::string& fileName, bool realTime) :
    fileName(fileName),
    realTime(realTime),
    sampleBuffer(BUFFER_BYTES)
{
    file = fopen(fileName.c_str(), "rb");
    if (!file) {
        throw std::runtime_error("RAW_FILE: can not open " + fileName);
    }
    std::clog << "RAW_FILE: opened " << fileName << (realTime ? " (real time)" : " (fast)") << std::endl;
}

CRawFile::~CRawFile(void)
{
    stopReader();
    fclose(file);
}

void CRawFile::setFrequency(int frequency)
{
    // the recording has a fixed frequency. Keep the value, so the channel can be queried
    this->frequency = frequency;
}

int CRawFile::getFrequency(void) const
{
    return frequency;
}

bool CRawFile::restart(void)
{
    stopReader();
    rewind();
    running = true;
    reader = std::thread(&CRawFile::readerThread, this);
    return true;
}

bool CRawFile::is_ok(void)
{
    // The decoder stops when the recording is processed. It waits for complete requests,
    // so a remainder smaller than its largest request (at most 2 ms) is dropped
    return not (endOfFile and sampleBuffer.GetRingBufferReadAvailable() < 2 * MAX_REQUEST_SAMPLES);
}

void CRawFile::stop(void)
{
    stopReader();
}

void CRawFile::reset(void)
{
    // flushing the buffer is only safe without a reader. The next restart() continues from the beginning
    stopReader();
    rewind();
}

void CRawFile::stopReader(void)
{
    running = false;
    if (reader.joinable()) {
        reader.join();
    }
}

void CRawFile::rewind(void)
{
    fseek(file, 0, SEEK_SET);
    sampleBuffer.FlushRingBuffer();
    endOfFile = false;
}

void CRawFile::readerThread(void)
{
    std::vector<uint8_t> chunk(CHUNK_BYTES);
    const auto start = std::chrono::steady_clock::now();
    uint64_t bytesDelivered = 0;

    while (running) {
        // whole samples only (I and Q)
        const size_t len = fread(chunk.data(), 1, chunk.size(), file) & ~size_t(1);
        if (len == 0) {
            std::clog << "RAW_FILE: end of " << fileName << std::endl;
            endOfFile = true;
            return;
        }

        // the decoder never loses samples of the recording: wait until the buffer has space
        size_t written = 0;
        while (written < len && running) {
            written += sampleBuffer.putDataIntoBuffer(chunk.data() + written, len - written);
            if (written < len) {
                std::this_thread::sleep_for(std::chrono::milliseconds(1));
            }
        }
        bytesDelivered += written;

        if (realTime && running) {
            const auto due = start + std::chrono::microseconds(bytesDelivered * 1000000 / (2 * SAMPLE_RATE));
            std::this_thread::sleep_until(due);
        }
    }
}

int32_t CRawFile::getSamples(DSPCOMPLEX* buffer, int32_t size)
{
    std::vector<uint8_t> tempBuffer(2 * size);
    const int32_t amount = sampleBuffer.getDataFromBuffer(tempBuffer.data(), 2 * size);

    // same normalisation as for the RTL-SDR stick
    for (int i = 0; i < amount / 2; i++) {
        buffer[i] = DSPCOMPLEX(
                (float(tempBuffer[2 * i] - 128)) / 128.0,
                (float(tempBuffer[2 * i + 1] - 128)) / 128.0);
    }
    return amount / 2;
}

std::vector<DSPCOMPLEX> CRawFile::getSpectrumSamples(int size)
{
    (void)size;
    return {};
}

int32_t CRawFile::getSamplesToRead(void)
{
    return sampleBuffer.GetRingBufferReadAvailable() / 2;
}

float CRawFile::getGain(void) const
{
    return 0;
}

float CRawFile::setGain(int gain)
{
    (void)gain;
    return 0;
}

int CRawFile::getGainCount(void)
{
    return 0;
}

void CRawFile::setAgc(bool agc)
{
    (void)agc;
}

std::string CRawFile::getDescription(void)
{
    return "Raw file " + fileName;
}

CDeviceID CRawFile::getID(void)
{
    return CDeviceID::RAWFILE;
}

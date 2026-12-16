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

#ifndef RAW_FILE_H_
#define RAW_FILE_H_

#include <atomic>
#include <cstdio>
#include <string>
#include <thread>

#include "virtual_input.h"
#include "ringbuffer.h"

// Input from an IQ recording in the format of rtl_sdr (unsigned 8 bit, I and Q interleaved, 2.048 MS/s),
// for tests and development without receiver hardware.
// Device names: "rawfile:<path>" delivers the samples in real time,
// "rawfile-fast:<path>" as fast as the decoder processes them.
// Every (re)start of a channel plays the recording from its beginning, independent of the channel.
// At the end of the file, is_ok() becomes false once all samples were read: the decoder stops.
class CRawFile : public CVirtualInput {
public:
    static const std::string PREFIX_REALTIME;
    static const std::string PREFIX_FAST;

    // throws std::runtime_error if the file can not be opened
    CRawFile(const std::string& fileName, bool realTime);
    ~CRawFile(void);
    CRawFile(const CRawFile&) = delete;
    void operator=(const CRawFile&) = delete;

    void setFrequency(int frequency);
    int getFrequency(void) const;
    bool restart(void);
    bool is_ok(void);
    void stop(void);
    void reset(void);
    int32_t getSamples(DSPCOMPLEX* buffer, int32_t size);
    std::vector<DSPCOMPLEX> getSpectrumSamples(int size);
    int32_t getSamplesToRead(void);
    float getGain(void) const;
    float setGain(int gain);
    int getGainCount(void);
    void setAgc(bool agc);
    std::string getDescription(void);
    CDeviceID getID(void);

private:
    void readerThread(void);
    void stopReader(void);
    void rewind(void);

    const std::string fileName;
    const bool realTime;
    FILE* file = nullptr;
    int frequency = 0;

    RingBuffer<uint8_t> sampleBuffer;
    std::thread reader;
    std::atomic<bool> running = ATOMIC_VAR_INIT(false);
    std::atomic<bool> endOfFile = ATOMIC_VAR_INIT(false);
};

#endif // RAW_FILE_H_

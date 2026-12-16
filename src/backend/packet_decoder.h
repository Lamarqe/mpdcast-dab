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

#ifndef PACKET_DECODER_H_
#define PACKET_DECODER_H_

#include <array>
#include <cstdint>
#include <deque>
#include <memory>
#include <vector>

#include "dab-processor.h"
#include "mot_directory.h"
#include "radio-controller.h"

// Decoder for packet mode sub-channels (ETSI EN 300 401, clauses 5.3.2 to 5.3.4):
// splits the logical frames into packets, selects the packets of one service component (packet address)
// and reassembles its MSC data groups.
// FEC (clause 5.3.5): the Reed-Solomon data of the FEC packets corrects the preceding packets.
// Packets without FEC (or with undetected FEC packets) are used as received.
// MOT data (DSCTy 60) is passed on as objects of the MOT data carousel (MOT directory mode).
class PacketDecoder : public DabProcessor {
public:
    PacketDecoder(ProgrammeHandlerInterface& handler, int16_t bitRate, uint16_t packetAddress, int16_t dscty);
    ~PacketDecoder();
    PacketDecoder(const PacketDecoder&) = delete;
    PacketDecoder& operator=(const PacketDecoder&) = delete;

    // one logical frame (24 ms) of the sub-channel, one bit per byte
    void addtoFrame(uint8_t* bits) override;

private:
    // all packet lengths are multiples of 24 bytes: the sub-channel data is buffered in slots of 24 bytes
    using Slot = std::array<uint8_t, 24>;

    void checkFecSet();
    void correctWithFec(size_t dataStart, size_t fecStart);
    // splits the first slots of the buffer into packets and processes them
    void processSlots(size_t count);
    void processPacket(const uint8_t* packet, size_t length);
    void processDataGroup();
    void dropDataGroup();

    ProgrammeHandlerInterface& handler;
    const uint16_t packetAddress;
    std::vector<uint8_t> frame;
    std::deque<Slot> slots;
    void* rsHandle = nullptr;

    std::vector<uint8_t> dataGroup;
    bool assembling = false;
    int expectedContinuity = -1;

    packet_stats_t stats;
    std::unique_ptr<MOTDirectoryDecoder> motDecoder;
};

#endif // PACKET_DECODER_H_

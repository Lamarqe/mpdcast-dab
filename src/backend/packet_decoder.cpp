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

#include "packet_decoder.h"

#include <stdexcept>

extern "C" {
#include <fec.h>
}

#include "tools.h"

// packet address of the padding packets (clause 5.3.2.1)
static const uint16_t PADDING_ADDRESS = 0;
// packet address of the FEC packets (clause 5.3.5.2)
static const uint16_t FEC_ADDRESS = 1022;
// smallest packet: 24 bytes. The packet length field selects 24, 48, 72 or 96 bytes (table 6)
static const size_t MIN_PACKET_LENGTH = 24;
// FEC frame (clause 5.3.5.1): Application Data Table of 12 rows x 188 columns (94 slots),
// RS Data Table of 12 rows x 16 columns, transported in 9 FEC packets of 24 bytes
static const size_t FEC_ROWS = 12;
static const size_t FEC_DATA_COLUMNS = 188;
static const size_t FEC_RS_COLUMNS = 16;
static const size_t FEC_DATA_SLOTS = FEC_ROWS * FEC_DATA_COLUMNS / MIN_PACKET_LENGTH;
static const size_t FEC_PACKETS = 9;
// FEC packet: header of 2 bytes, then 22 bytes of RS data
static const size_t FEC_HEADER_LENGTH = 2;
// FEC packets with an intact header needed to accept a set of FEC packets
static const int FEC_MIN_HEADERS = 4;
// packet header (3 bytes) and packet CRC (2 bytes)
static const size_t PACKET_OVERHEAD = 5;
// data service component type MOT (TS 101 756, table 2)
static const int16_t DSCTY_MOT = 60;
// data group data field: at most 8 191 bytes (clause 5.3.3.3), plus headers and CRC
static const size_t MAX_DATA_GROUP_SIZE = 8191 + 2 + 2 + 2 + 2 + 15 + 2;

PacketDecoder::PacketDecoder(ProgrammeHandlerInterface& handler, int16_t bitRate, uint16_t packetAddress, int16_t dscty) :
    handler(handler),
    packetAddress(packetAddress),
    frame(24 * bitRate / 8)
{
    // RS(204, 188) shortened from RS(255, 239), field generator polynomial x^8 + x^4 + x^3 + x^2 + 1
    rsHandle = init_rs_char(8, 0x11D, 0, 1, FEC_RS_COLUMNS, 255 - FEC_DATA_COLUMNS - FEC_RS_COLUMNS);
    if (!rsHandle) {
        throw std::runtime_error("PacketDecoder: error while init_rs_char");
    }
    if (dscty == DSCTY_MOT) {
        motDecoder = std::make_unique<MOTDirectoryDecoder>(
                [&handler](const mot_object_t& object) { handler.onMOTObject(object); },
                [&handler](const mot_carousel_state_t& state) { handler.onMOTCarouselState(state); });
    }
}

void PacketDecoder::addtoFrame(uint8_t* bits)
{
    // one bit per byte -> bytes
    for (size_t i = 0; i < frame.size(); i++) {
        uint8_t byte = 0;
        for (int j = 0; j < 8; j++) {
            byte = (byte << 1) | (bits[8 * i + j] & 1);
        }
        frame[i] = byte;
    }

    // A logical frame contains an integral number of packets (clause 5.3.2.0), each a multiple of 24 bytes
    for (size_t offset = 0; offset + MIN_PACKET_LENGTH <= frame.size(); offset += MIN_PACKET_LENGTH) {
        Slot slot;
        std::copy(&frame[offset], &frame[offset] + MIN_PACKET_LENGTH, slot.begin());
        slots.push_back(slot);
        checkFecSet();
    }

    // Without FEC packets, the packets are processed as received: keep only the slots a FEC set may need
    if (slots.size() > FEC_DATA_SLOTS + FEC_PACKETS) {
        processSlots(slots.size() - (FEC_DATA_SLOTS + FEC_PACKETS));
    }

    handler.onPacketStats(stats);
    stats = packet_stats_t();
}

PacketDecoder::~PacketDecoder()
{
    free_rs_char(rsHandle);
}

// header of the FEC packet with the given counter: packet length 0, counter, address 1022 (clause 5.3.5.2)
static bool isFecHeader(const uint8_t* slot, size_t counter)
{
    return slot[0] == ((counter << 2) | (FEC_ADDRESS >> 8)) && slot[1] == (FEC_ADDRESS & 0xFF);
}

void PacketDecoder::checkFecSet()
{
    // The 9 FEC packets follow their Application Data Packet Set. Check if the last 9 slots are a FEC set.
    // Some headers may be corrupted: the set is accepted with a minimum number of intact headers
    if (slots.size() < FEC_PACKETS) {
        return;
    }
    const size_t fecStart = slots.size() - FEC_PACKETS;
    int headers = 0;
    for (size_t counter = 0; counter < FEC_PACKETS; counter++) {
        if (isFecHeader(slots[fecStart + counter].data(), counter)) {
            headers++;
        }
    }
    if (headers < FEC_MIN_HEADERS) {
        return;
    }

    stats.fecPackets += FEC_PACKETS;
    if (fecStart >= FEC_DATA_SLOTS) {
        correctWithFec(fecStart - FEC_DATA_SLOTS, fecStart);
    }
    // older slots (before the Application Data Packet Set) can not be corrected
    processSlots(fecStart);
    slots.clear();
}

void PacketDecoder::correctWithFec(size_t dataStart, size_t fecStart)
{
    // RS data of the FEC packets, column by column of the RS Data Table
    std::vector<uint8_t> rsData;
    for (size_t i = 0; i < FEC_PACKETS; i++) {
        const Slot& slot = slots[fecStart + i];
        rsData.insert(rsData.end(), slot.begin() + FEC_HEADER_LENGTH, slot.end());
    }

    // The packets fill the Application Data Table column by column: byte i is in row i % 12, column i / 12
    auto dataByte = [&](size_t index) -> uint8_t& {
        return slots[dataStart + index / MIN_PACKET_LENGTH][index % MIN_PACKET_LENGTH];
    };
    for (size_t row = 0; row < FEC_ROWS; row++) {
        uint8_t codeword[FEC_DATA_COLUMNS + FEC_RS_COLUMNS];
        for (size_t column = 0; column < FEC_DATA_COLUMNS; column++) {
            codeword[column] = dataByte(column * FEC_ROWS + row);
        }
        for (size_t column = 0; column < FEC_RS_COLUMNS; column++) {
            codeword[FEC_DATA_COLUMNS + column] = rsData[column * FEC_ROWS + row];
        }
        int errorPositions[FEC_RS_COLUMNS];
        const int corrected = decode_rs_char(rsHandle, codeword, errorPositions, 0);
        if (corrected < 0) {
            stats.rsUncorrectable++;
            continue;
        }
        stats.rsCorrectedBytes += corrected;
        for (size_t column = 0; column < FEC_DATA_COLUMNS; column++) {
            dataByte(column * FEC_ROWS + row) = codeword[column];
        }
    }
    stats.fecSets++;
}

void PacketDecoder::processSlots(size_t count)
{
    std::vector<uint8_t> packet;
    size_t index = 0;
    while (index < count) {
        const uint8_t* header = slots[index].data();
        // stray FEC packet (its set was not detected)
        if (((header[0] & 0x03) << 8 | header[1]) == FEC_ADDRESS && (header[0] >> 6) == 0) {
            stats.fecPackets++;
            index++;
            continue;
        }
        const size_t length = 1 + (header[0] >> 6);
        if (index + length > count) {
            // corrupted packet length or a packet whose end is not received yet: drop the slot
            stats.packets++;
            stats.crcErrors++;
            index++;
            continue;
        }
        packet.clear();
        for (size_t i = 0; i < length; i++) {
            packet.insert(packet.end(), slots[index + i].begin(), slots[index + i].end());
        }
        processPacket(packet.data(), packet.size());
        index += length;
    }
    slots.erase(slots.begin(), slots.begin() + count);
}

void PacketDecoder::processPacket(const uint8_t* packet, size_t length)
{
    const uint16_t address = ((packet[0] & 0x03) << 8) | packet[1];

    stats.packets++;
    const uint16_t crc = (packet[length - 2] << 8) | packet[length - 1];
    if (crc != CalcCRC::CalcCRC_CRC16_CCITT.Calc(packet, length - 2)) {
        // the address is not reliable: a lost packet of the own address is noticed by the continuity index
        stats.crcErrors++;
        return;
    }

    if (address == PADDING_ADDRESS || address != packetAddress) {
        return;
    }
    stats.ownPackets++;

    const int continuity = (packet[0] >> 4) & 0x03;
    const bool first = packet[0] & 0x08;
    const bool last = packet[0] & 0x04;
    const bool command = packet[2] & 0x80;
    const size_t usefulLength = packet[2] & 0x7F;

    // packets of the address got lost: the data group in progress is incomplete
    if (expectedContinuity >= 0 && continuity != expectedContinuity) {
        dropDataGroup();
    }
    expectedContinuity = (continuity + 1) & 0x03;

    if (usefulLength > length - PACKET_OVERHEAD) {
        dropDataGroup();
        return;
    }
    // command packets (conditional access) are not supported
    if (command) {
        return;
    }

    const uint8_t* data = packet + 3;
    if (first) {
        // a new data group starts while the previous one did not end
        dropDataGroup();
        dataGroup.assign(data, data + usefulLength);
        assembling = true;
    }
    else if (assembling) {
        dataGroup.insert(dataGroup.end(), data, data + usefulLength);
    }
    else {
        // continuation of a data group whose start was not received
        return;
    }

    if (dataGroup.size() > MAX_DATA_GROUP_SIZE) {
        dropDataGroup();
    }
    else if (last) {
        processDataGroup();
    }
}

void PacketDecoder::dropDataGroup()
{
    if (assembling) {
        stats.dataGroupsLost++;
    }
    assembling = false;
    dataGroup.clear();
}

void PacketDecoder::processDataGroup()
{
    assembling = false;

    // CRC flag (clause 5.3.3.1). Data groups without CRC are legacy, but still permitted
    const bool hasCrc = !dataGroup.empty() && (dataGroup[0] & 0x40);
    if (dataGroup.size() < 2 + (hasCrc ? CalcCRC::CRCLen : 0)) {
        stats.dataGroupCrcErrors++;
        return;
    }
    if (hasCrc) {
        const size_t len = dataGroup.size() - CalcCRC::CRCLen;
        const uint16_t crc = (dataGroup[len] << 8) | dataGroup[len + 1];
        if (crc != CalcCRC::CalcCRC_CRC16_CCITT.Calc(dataGroup.data(), len)) {
            stats.dataGroupCrcErrors++;
            return;
        }
    }

    stats.dataGroups++;
    if (motDecoder) {
        motDecoder->handleDataGroup(dataGroup);
    }
}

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

#include "mot_directory.h"

#include <iostream>

#include "charsets.h"
#include "tools.h"

// MSC data group types (EN 301 234, clause 5.1)
static const int DG_TYPE_BODY = 4;
static const int DG_TYPE_DIRECTORY = 6;
// header extension parameter ContentName (clause 6.2.2.1.1)
static const int PARAM_CONTENT_NAME = 0x0C;
// character set ISO Latin-1 (TS 101 756, table 19), the preferred one for ContentNames
static const uint8_t CHARSET_LATIN1 = 0x04;
// MOT directory fields before the directory extension (clause 7.2.3)
static const size_t DIRECTORY_CORE_SIZE = 13;
// header core (clause 6.1)
static const size_t HEADER_CORE_SIZE = 7;
// limit for the bodies buffered before the (first) MOT directory is received
static const size_t MAX_BUFFERED_BYTES = 8 * 1024 * 1024;
// directory versions received in parallel
static const size_t MAX_NEW_DIRECTORIES = 4;

static std::string contentNameToUtf8(const uint8_t* data, size_t length)
{
    const uint8_t charset = data[0] >> 4;
    if (charset == CHARSET_LATIN1) {
        std::string result;
        for (size_t i = 1; i < length; i++) {
            const uint8_t c = data[i];
            if (c < 0x80) {
                result += (char)c;
            }
            else {
                result += (char)(0xC0 | (c >> 6));
                result += (char)(0x80 | (c & 0x3F));
            }
        }
        return result;
    }
    return toUtf8StringUsingCharset(data + 1, (CharacterSet)charset, length - 1);
}

MOTDirectoryDecoder::MOTDirectoryDecoder(ObjectCallback callback, CarouselCallback carouselCallback) :
    callback(std::move(callback)),
    carouselCallback(std::move(carouselCallback))
{
}

void MOTDirectoryDecoder::reportCarouselState()
{
    mot_carousel_state_t state;
    state.directoryTransportId = directoryTransportId;
    state.objects = headers.size();
    state.received = delivered.size();
    state.failed = failed.size();
    if (headers.size() - delivered.size() <= mot_carousel_state_t::MAX_MISSING_NAMES) {
        for (const auto& entry : headers) {
            if (!delivered.count(entry.first)) {
                state.missing.push_back(entry.second.contentName);
            }
        }
    }
    state.carouselPeriod = carouselPeriod;
    carouselCallback(state);
}

void MOTDirectoryDecoder::handleDataGroup(const std::vector<uint8_t>& dg)
{
    // MSC data group header (EN 300 401, clause 5.3.3.1)
    if (dg.size() < 2) {
        return;
    }
    const bool extensionFlag = dg[0] & 0x80;
    const bool crcFlag = dg[0] & 0x40;
    const bool segmentFlag = dg[0] & 0x20;
    const bool userAccessFlag = dg[0] & 0x10;
    const int dgType = dg[0] & 0x0F;
    size_t offset = 2 + (extensionFlag ? 2 : 0);
    const size_t end = dg.size() - (crcFlag ? CalcCRC::CRCLen : 0);

    if (dgType != DG_TYPE_BODY && dgType != DG_TYPE_DIRECTORY) {
        return;
    }
    // MOT requires the segment field and the TransportId (EN 301 234, clause 5.1)
    if (!segmentFlag || !userAccessFlag || offset + 3 > end) {
        return;
    }

    // session header (EN 300 401, clause 5.3.3.2)
    const bool lastSegment = dg[offset] & 0x80;
    const int segmentNumber = ((dg[offset] & 0x7F) << 8) | dg[offset + 1];
    const bool transportIdFlag = dg[offset + 2] & 0x10;
    const size_t lengthIndicator = dg[offset + 2] & 0x0F;
    offset += 3;
    if (!transportIdFlag || lengthIndicator < 2 || offset + lengthIndicator > end) {
        return;
    }
    const uint16_t transportId = (dg[offset] << 8) | dg[offset + 1];
    offset += lengthIndicator;

    // segmentation header (EN 301 234, clause 5.1.1)
    if (offset + 2 > end) {
        return;
    }
    const size_t segmentSize = ((dg[offset] & 0x1F) << 8) | dg[offset + 1];
    offset += 2;
    if (offset + segmentSize != end) {
        return;
    }
    const uint8_t* segment = dg.data() + offset;

    if (dgType == DG_TYPE_DIRECTORY) {
        if (directoryValid && transportId == directoryTransportId) {
            return;
        }
        // A new MOT directory replaces the former one (clause 7.2.7.3). The segments of several directories
        // are collected separately: their transmissions may alternate
        if (!newDirectories.count(transportId) && newDirectories.size() >= MAX_NEW_DIRECTORIES) {
            newDirectories.clear();
        }
        MOTEntity& entity = newDirectories[transportId];
        entity.AddSeg(segmentNumber, lastSegment, segment, segmentSize);
        if (entity.IsFinished()) {
            const std::vector<uint8_t> directory = entity.GetData();
            newDirectories.erase(transportId);
            if (parseDirectory(transportId, directory)) {
                reportCarouselState();
                for (const auto& entry : headers) {
                    deliverIfComplete(entry.first);
                }
            }
        }
        return;
    }

    // body segment
    if (directoryValid && headers.find(transportId) == headers.end()) {
        // not part of the current data carousel
        return;
    }
    if (delivered.count(transportId)) {
        return;
    }
    if (!directoryValid && bufferedBytes + segmentSize > MAX_BUFFERED_BYTES) {
        return;
    }
    MOTEntity& body = bodies[transportId];
    const size_t sizeBefore = body.GetSize();
    body.AddSeg(segmentNumber, lastSegment, segment, segmentSize);
    bufferedBytes += body.GetSize() - sizeBefore;

    if (directoryValid) {
        deliverIfComplete(transportId);
    }
}

bool MOTDirectoryDecoder::parseDirectory(uint16_t transportId, const std::vector<uint8_t>& d)
{
    if (d.size() < DIRECTORY_CORE_SIZE) {
        return false;
    }
    // CompressionFlag and Rfu must be 0
    if (d[0] & 0xC0) {
        return false;
    }
    const size_t directorySize = ((d[0] & 0x3F) << 24) | (d[1] << 16) | (d[2] << 8) | d[3];
    const size_t numberOfObjects = (d[4] << 8) | d[5];
    const size_t extensionLength = (d[11] << 8) | d[12];
    if (directorySize != d.size() || DIRECTORY_CORE_SIZE + extensionLength > d.size()) {
        std::clog << "MOT directory: invalid size" << std::endl;
        return false;
    }

    std::map<uint16_t, ObjectHeader> newHeaders;
    size_t offset = DIRECTORY_CORE_SIZE + extensionLength;
    for (size_t i = 0; i < numberOfObjects; i++) {
        if (offset + 2 + HEADER_CORE_SIZE > d.size()) {
            std::clog << "MOT directory: truncated entry" << std::endl;
            return false;
        }
        const uint16_t objectTransportId = (d[offset] << 8) | d[offset + 1];
        offset += 2;
        const uint8_t* core = &d[offset];
        const size_t headerSize = ((core[3] & 0x0F) << 9) | (core[4] << 1) | (core[5] >> 7);
        if (headerSize < HEADER_CORE_SIZE || offset + headerSize > d.size()) {
            std::clog << "MOT directory: invalid header size" << std::endl;
            return false;
        }
        ObjectHeader header;
        if (!parseHeaderInformation(core, headerSize, header)) {
            std::clog << "MOT directory: invalid header information" << std::endl;
            return false;
        }
        newHeaders[objectTransportId] = std::move(header);
        offset += headerSize;
    }

    // An object is the same only if its TransportId and its header information are the same: some carousels
    // use the TransportIds of the former directory for other objects (against clause 7.2.7.4).
    // Objects of the former directory which are still in the carousel need not be passed on again.
    auto unchanged = [&](uint16_t objectTransportId) {
        const auto oldHeader = headers.find(objectTransportId);
        const auto newHeader = newHeaders.find(objectTransportId);
        return directoryValid && oldHeader != headers.end() && newHeader != newHeaders.end() &&
               oldHeader->second == newHeader->second;
    };
    std::set<uint16_t> stillDelivered;
    for (uint16_t objectTransportId : delivered) {
        if (unchanged(objectTransportId)) {
            stillDelivered.insert(objectTransportId);
        }
    }
    // bodies collected for another object with the same TransportId are dropped
    // (bodies collected before the first directory are kept)
    for (auto it = bodies.begin(); it != bodies.end();) {
        const bool keep = newHeaders.count(it->first) && (!directoryValid || unchanged(it->first));
        if (keep) {
            ++it;
        }
        else {
            bufferedBytes -= it->second.GetSize();
            it = bodies.erase(it);
        }
    }
    delivered = std::move(stillDelivered);
    failed.clear();
    headers = std::move(newHeaders);
    directoryTransportId = transportId;
    directoryValid = true;

    // in tenths of a second, 0: undefined (clause 7.2.3)
    carouselPeriod = ((d[6] << 16) | (d[7] << 8) | d[8]) / 10;
    std::clog << "MOT directory " << directoryTransportId << ": " << headers.size() << " objects, carousel period "
              << (carouselPeriod ? std::to_string(carouselPeriod) + " s" : std::string("undefined")) << std::endl;
    return true;
}

bool MOTDirectoryDecoder::parseHeaderInformation(const uint8_t* data, size_t length, ObjectHeader& header)
{
    // header core (clause 6.1)
    header.bodySize = (data[0] << 20) | (data[1] << 12) | (data[2] << 4) | (data[3] >> 4);
    header.contentType = (data[5] & 0x7F) >> 1;
    header.contentSubType = ((data[5] & 0x01) << 8) | data[6];

    // header extension (clause 6.2)
    size_t offset = HEADER_CORE_SIZE;
    while (offset < length) {
        const int pli = data[offset] >> 6;
        const int paramId = data[offset] & 0x3F;
        offset++;

        size_t dataLength = 0;
        switch (pli) {
            case 0: dataLength = 0; break;
            case 1: dataLength = 1; break;
            case 2: dataLength = 4; break;
            case 3:
                if (offset >= length) {
                    return false;
                }
                dataLength = data[offset] & 0x7F;
                if (data[offset] & 0x80) {
                    if (offset + 1 >= length) {
                        return false;
                    }
                    dataLength = (dataLength << 8) | data[offset + 1];
                    offset++;
                }
                offset++;
                break;
        }
        if (offset + dataLength > length) {
            return false;
        }

        if (paramId == PARAM_CONTENT_NAME && dataLength > 0) {
            header.contentName = contentNameToUtf8(data + offset, dataLength);
        }
        header.parameters.emplace_back(paramId, std::vector<uint8_t>(data + offset, data + offset + dataLength));
        offset += dataLength;
    }
    return true;
}

void MOTDirectoryDecoder::deliverIfComplete(uint16_t transportId)
{
    auto body = bodies.find(transportId);
    if (body == bodies.end() || !body->second.IsFinished()) {
        return;
    }
    const ObjectHeader& header = headers.at(transportId);

    // a body that does not match the signalled size is discarded (clause 6.1)
    if (body->second.GetSize() == header.bodySize) {
        mot_object_t object;
        object.data = body->second.GetData();
        object.transportId = transportId;
        object.contentType = header.contentType;
        object.contentSubType = header.contentSubType;
        object.contentName = header.contentName;
        object.parameters = header.parameters;
        delivered.insert(transportId);
        failed.erase(transportId);
        callback(object);
        reportCarouselState();
    }
    else {
        // The body is received again with the next carousel cycle. But a carousel may keep sending such objects
        // (eg a directory which does not match the bodies): they count as failed for the carousel state
        std::clog << "MOT directory: body size mismatch of " << header.contentName << " (TransportId " << transportId
                  << "): " << body->second.GetSize() << " bytes received, " << header.bodySize << " in the directory" << std::endl;
        if (failed.insert(transportId).second) {
            reportCarouselState();
        }
    }
    bufferedBytes -= body->second.GetSize();
    bodies.erase(body);
}


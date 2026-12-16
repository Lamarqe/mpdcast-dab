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

#include "spi_decoder.h"

#include <algorithm>

// element tags (TS 102 371, annex D)
namespace Element {
    static const uint8_t EPG = 0x02;
    static const uint8_t SERVICE_INFORMATION = 0x03;
    static const uint8_t TOKEN_TABLE = 0x04;
    static const uint8_t SHORT_NAME = 0x10;
    static const uint8_t MEDIUM_NAME = 0x11;
    static const uint8_t LONG_NAME = 0x12;
    static const uint8_t MEDIA_DESCRIPTION = 0x13;
    static const uint8_t GENRE = 0x14;
    static const uint8_t LOCATION = 0x19;
    static const uint8_t SHORT_DESCRIPTION = 0x1A;
    static const uint8_t LONG_DESCRIPTION = 0x1B;
    static const uint8_t PROGRAMME = 0x1C;
    static const uint8_t SCHEDULE = 0x21;
    static const uint8_t SCOPE = 0x24;
    static const uint8_t SERVICE_SCOPE = 0x25;
    static const uint8_t ENSEMBLE = 0x26;
    static const uint8_t SERVICE = 0x28;
    static const uint8_t SERVICE_BEARER = 0x29;
    static const uint8_t MULTIMEDIA = 0x2B;
    static const uint8_t TIME = 0x2C;
}

// CDATA and text content of elements (clause 5.3.1)
static const uint8_t CDATA_TAG = 0x01;
// attribute tags start at 0x80 (annex E)
static const uint8_t FIRST_ATTRIBUTE_TAG = 0x80;

// MJD of 1970-01-01
static const int64_t MJD_UNIX_EPOCH = 40587;

static uint32_t bigEndian(const uint8_t* data, size_t length)
{
    uint32_t value = 0;
    for (size_t i = 0; i < length; i++) {
        value = (value << 8) | data[i];
    }
    return value;
}

bool SpiDecoder::parseTlvs(const uint8_t* data, size_t length, std::vector<Tlv>& tlvs)
{
    size_t pos = 0;
    while (pos < length) {
        if (pos + 2 > length) {
            return false;
        }
        const uint8_t tag = data[pos];
        size_t valueLength = data[pos + 1];
        pos += 2;
        // extended length (clauses 5.2.3 and 5.2.4)
        if (valueLength == 0xFE || valueLength == 0xFF) {
            const size_t bytes = valueLength == 0xFE ? 2 : 3;
            if (pos + bytes > length) {
                return false;
            }
            valueLength = bigEndian(data + pos, bytes);
            pos += bytes;
        }
        if (pos + valueLength > length) {
            return false;
        }
        tlvs.push_back({tag, data + pos, valueLength});
        pos += valueLength;
    }
    return true;
}

bool SpiDecoder::decodeBearer(const uint8_t* data, size_t length, spi_bearer_t& bearer)
{
    // Rfa (1 bit), Ens flag (1), X-PAD flag (1), SId flag (1), SCIdS (4), ECC (8), EId (16), SId (16 or 32)
    if (length < 6) {
        return false;
    }
    const bool longSid = data[0] & 0x10;
    if (length < (longSid ? 8u : 6u)) {
        return false;
    }
    bearer.scids = data[0] & 0x0F;
    bearer.ecc = data[1];
    bearer.eid = bigEndian(data + 2, 2);
    bearer.sid = bigEndian(data + 4, longSid ? 4 : 2);
    bearer.valid = true;
    return true;
}

bool SpiDecoder::decodeTime(const uint8_t* data, size_t length, int64_t& utc, int& localTimeOffset)
{
    // Rfa (1 bit), MJD (17), Rfa (1), LTO flag (1), UTC flag (1), UTC (11 or 27), [LTO (8)]
    if (length < 4) {
        return false;
    }
    const uint32_t first = bigEndian(data, 4);
    const int64_t mjd = (first >> 14) & 0x1FFFF;
    const bool ltoFlag = first & 0x1000;
    const bool longForm = first & 0x0800;
    const int hours = (first >> 6) & 0x1F;
    const int minutes = first & 0x3F;
    int seconds = 0;
    size_t pos = 4;
    if (longForm) {
        if (length < 6) {
            return false;
        }
        seconds = data[4] >> 2;
        pos = 6;
    }
    localTimeOffset = 0;
    if (ltoFlag) {
        if (length < pos + 1) {
            return false;
        }
        const int halfHours = data[pos] & 0x1F;
        localTimeOffset = (data[pos] & 0x20 ? -1 : 1) * halfHours * 1800;
    }
    utc = (mjd - MJD_UNIX_EPOCH) * 86400 + hours * 3600 + minutes * 60 + seconds;
    return true;
}

std::string SpiDecoder::decodeString(const Tlv& tlv) const
{
    // replace the tokens of the string token table (clause 5.5)
    std::string result;
    for (size_t i = 0; i < tlv.length; i++) {
        const auto token = tokens.find(tlv.data[i]);
        if (token != tokens.end()) {
            result += token->second;
        }
        else {
            result += (char)tlv.data[i];
        }
    }
    return result;
}

std::string SpiDecoder::cdata(const Tlv& element) const
{
    std::vector<Tlv> children;
    if (!parseTlvs(element.data, element.length, children)) {
        return {};
    }
    for (const Tlv& child : children) {
        if (child.tag == CDATA_TAG) {
            return decodeString(child);
        }
    }
    return {};
}

bool SpiDecoder::decodeTexts(const Tlv& element, spi_texts_t& texts) const
{
    std::string* target = nullptr;
    switch (element.tag) {
        case Element::SHORT_NAME: target = &texts.shortName; break;
        case Element::MEDIUM_NAME: target = &texts.mediumName; break;
        case Element::LONG_NAME: target = &texts.longName; break;
        case Element::SHORT_DESCRIPTION: target = &texts.shortDescription; break;
        case Element::LONG_DESCRIPTION: target = &texts.longDescription; break;
        default: return false;
    }
    // keep the first one (several are possible, in different languages)
    if (target->empty()) {
        *target = cdata(element);
    }
    return true;
}

void SpiDecoder::decodeMediaDescription(const Tlv& element, spi_texts_t& texts,
                                        std::vector<spi_multimedia_t>& multimedia) const
{
    std::vector<Tlv> children;
    if (!parseTlvs(element.data, element.length, children)) {
        return;
    }
    for (const Tlv& child : children) {
        if (child.tag == Element::SHORT_DESCRIPTION || child.tag == Element::LONG_DESCRIPTION) {
            decodeTexts(child, texts);
        }
        else if (child.tag == Element::MULTIMEDIA) {
            std::vector<Tlv> attributes;
            if (!parseTlvs(child.data, child.length, attributes)) {
                continue;
            }
            spi_multimedia_t media;
            for (const Tlv& attribute : attributes) {
                switch (attribute.tag) {
                    case 0x80: media.mimeValue = decodeString(attribute); break;
                    case 0x82: media.url = decodeString(attribute); break;
                    case 0x83:
                        if (attribute.length >= 1) {
                            // annex F
                            switch (attribute.data[0]) {
                                case 0x04: media.type = "logo_colour_square"; break;
                                case 0x06: media.type = "logo_colour_rectangle"; break;
                                default: media.type = "logo_unrestricted"; break;
                            }
                        }
                        break;
                    case 0x84: media.width = bigEndian(attribute.data, std::min<size_t>(attribute.length, 2)); break;
                    case 0x85: media.height = bigEndian(attribute.data, std::min<size_t>(attribute.length, 2)); break;
                }
            }
            if (!media.url.empty()) {
                multimedia.push_back(media);
            }
        }
    }
}

bool SpiDecoder::decodeGenre(const Tlv& element, spi_genre_t& genre)
{
    // classification schemes of the CS field (clause 5.4.5.4)
    static const char* schemes[] = {nullptr, "IntentionCS", "FormatCS", "ContentCS", "IntendedAudienceCS",
                                    "OriginationCS", "ContentAlertCS", "MediaTypeCS", "AtmosphereCS"};
    std::vector<Tlv> attributes;
    if (!parseTlvs(element.data, element.length, attributes)) {
        return false;
    }
    bool valid = false;
    for (const Tlv& attribute : attributes) {
        if (attribute.tag == 0x80 && attribute.length >= 1) {
            const int cs = attribute.data[0] >> 4;
            if (cs < 1 || cs > 8) {
                return false;
            }
            genre.href = std::string("urn:tva:metadata:cs:") + schemes[cs] + ":2002:" + std::to_string(cs);
            for (size_t level = 1; level < attribute.length && level <= 3; level++) {
                genre.href += "." + std::to_string(attribute.data[level]);
            }
            valid = true;
        }
        else if (attribute.tag == 0x81 && attribute.length >= 1) {
            genre.type = attribute.data[0] == 0x02 ? "secondary" : attribute.data[0] == 0x03 ? "other" : "main";
        }
    }
    return valid;
}

bool SpiDecoder::decodeTopLevel(const std::vector<uint8_t>& data, uint8_t expectedTag, std::vector<Tlv>& children)
{
    tokens.clear();
    std::vector<Tlv> topLevel;
    if (!parseTlvs(data.data(), data.size(), topLevel) || topLevel.empty() || topLevel[0].tag != expectedTag) {
        return false;
    }
    if (!parseTlvs(topLevel[0].data, topLevel[0].length, children)) {
        return false;
    }
    // string token table (clause 5.5): token tag (1 byte), length (1 byte), string
    for (const Tlv& child : children) {
        if (child.tag == Element::TOKEN_TABLE) {
            size_t pos = 0;
            while (pos + 2 <= child.length) {
                const uint8_t tag = child.data[pos];
                const size_t length = child.data[pos + 1];
                if (pos + 2 + length > child.length) {
                    return false;
                }
                tokens[tag] = std::string((const char*)child.data + pos + 2, length);
                pos += 2 + length;
            }
        }
    }
    return true;
}

bool SpiDecoder::decodeService(const Tlv& element, spi_service_t& service) const
{
    std::vector<Tlv> children;
    if (!parseTlvs(element.data, element.length, children)) {
        return false;
    }
    for (const Tlv& child : children) {
        if (decodeTexts(child, service.texts)) {
            continue;
        }
        switch (child.tag) {
            case Element::MEDIA_DESCRIPTION:
                decodeMediaDescription(child, service.texts, service.multimedia);
                break;
            case Element::GENRE: {
                spi_genre_t genre;
                if (decodeGenre(child, genre)) {
                    service.genres.push_back(genre);
                }
                break;
            }
            case Element::SERVICE_BEARER: {
                std::vector<Tlv> attributes;
                if (parseTlvs(child.data, child.length, attributes)) {
                    for (const Tlv& attribute : attributes) {
                        spi_bearer_t bearer;
                        if (attribute.tag == 0x80 && decodeBearer(attribute.data, attribute.length, bearer)) {
                            service.bearers.push_back(bearer);
                        }
                    }
                }
                break;
            }
        }
    }
    return true;
}

bool SpiDecoder::decodeServiceInformation(const std::vector<uint8_t>& data, spi_service_information_t& result)
{
    std::vector<Tlv> children;
    if (!decodeTopLevel(data, Element::SERVICE_INFORMATION, children)) {
        return false;
    }
    result = spi_service_information_t();
    for (const Tlv& child : children) {
        if (child.tag == 0x80) {
            result.version = bigEndian(child.data, std::min<size_t>(child.length, 2));
        }
        if (child.tag != Element::ENSEMBLE) {
            continue;
        }
        // for DAB, the services are children of the ensemble element (clause 5.3.2.2)
        std::vector<Tlv> ensembleChildren;
        if (!parseTlvs(child.data, child.length, ensembleChildren)) {
            return false;
        }
        for (const Tlv& ensembleChild : ensembleChildren) {
            if (ensembleChild.tag == 0x80 && ensembleChild.length >= 3) {
                // id attribute: ECC and EId (clause 5.3.2.3)
                result.ensemble.ecc = ensembleChild.data[0];
                result.ensemble.eid = bigEndian(ensembleChild.data + 1, 2);
                result.ensemble.valid = true;
            }
            else if (ensembleChild.tag == Element::SERVICE) {
                spi_service_t service;
                if (decodeService(ensembleChild, service)) {
                    result.services.push_back(service);
                }
            }
            else {
                decodeTexts(ensembleChild, result.ensembleTexts);
            }
        }
    }
    return true;
}

bool SpiDecoder::decodeProgramme(const Tlv& element, spi_programme_t& programme) const
{
    std::vector<Tlv> children;
    if (!parseTlvs(element.data, element.length, children)) {
        return false;
    }
    bool hasTime = false;
    for (const Tlv& child : children) {
        if (decodeTexts(child, programme.texts)) {
            continue;
        }
        switch (child.tag) {
            case 0x80: programme.id = decodeString(child); break;
            case 0x81: programme.shortId = bigEndian(child.data, std::min<size_t>(child.length, 3)); break;
            case 0x83: programme.recommended = child.length >= 1 && child.data[0] == 0x02; break;
            case 0x84: programme.onAir = !(child.length >= 1 && child.data[0] == 0x02); break;
            case Element::MEDIA_DESCRIPTION:
                decodeMediaDescription(child, programme.texts, programme.multimedia);
                break;
            case Element::GENRE: {
                spi_genre_t genre;
                if (decodeGenre(child, genre)) {
                    programme.genres.push_back(genre);
                }
                break;
            }
            case Element::LOCATION: {
                // the (first) time of the programme
                std::vector<Tlv> locationChildren;
                if (hasTime || !parseTlvs(child.data, child.length, locationChildren)) {
                    break;
                }
                for (const Tlv& location : locationChildren) {
                    std::vector<Tlv> attributes;
                    if (location.tag != Element::TIME || !parseTlvs(location.data, location.length, attributes)) {
                        continue;
                    }
                    for (const Tlv& attribute : attributes) {
                        if (attribute.tag == 0x80) {
                            hasTime = decodeTime(attribute.data, attribute.length,
                                                 programme.startTime, programme.localTimeOffset);
                        }
                        else if (attribute.tag == 0x81) {
                            programme.duration = bigEndian(attribute.data, std::min<size_t>(attribute.length, 2));
                        }
                    }
                    if (hasTime) {
                        break;
                    }
                }
                break;
            }
        }
    }
    // a programme without time can not be placed in the schedule
    return hasTime;
}

bool SpiDecoder::decodeSchedule(const std::vector<uint8_t>& data, spi_schedule_t& result)
{
    std::vector<Tlv> children;
    if (!decodeTopLevel(data, Element::EPG, children)) {
        return false;
    }
    result = spi_schedule_t();
    bool hasSchedule = false;
    for (const Tlv& child : children) {
        if (child.tag != Element::SCHEDULE) {
            continue;
        }
        hasSchedule = true;
        std::vector<Tlv> scheduleChildren;
        if (!parseTlvs(child.data, child.length, scheduleChildren)) {
            return false;
        }
        for (const Tlv& scheduleChild : scheduleChildren) {
            if (scheduleChild.tag == 0x80) {
                result.version = bigEndian(scheduleChild.data, std::min<size_t>(scheduleChild.length, 2));
            }
            else if (scheduleChild.tag == Element::SCOPE) {
                std::vector<Tlv> scope;
                if (!parseTlvs(scheduleChild.data, scheduleChild.length, scope)) {
                    continue;
                }
                for (const Tlv& item : scope) {
                    int lto;
                    if (item.tag == 0x80) {
                        decodeTime(item.data, item.length, result.scopeStart, lto);
                    }
                    else if (item.tag == 0x81) {
                        decodeTime(item.data, item.length, result.scopeEnd, lto);
                    }
                    else if (item.tag == Element::SERVICE_SCOPE) {
                        std::vector<Tlv> attributes;
                        if (parseTlvs(item.data, item.length, attributes)) {
                            for (const Tlv& attribute : attributes) {
                                if (attribute.tag == 0x80) {
                                    decodeBearer(attribute.data, attribute.length, result.service);
                                }
                            }
                        }
                    }
                }
            }
            else if (scheduleChild.tag == Element::PROGRAMME) {
                spi_programme_t programme;
                if (decodeProgramme(scheduleChild, programme)) {
                    result.programmes.push_back(programme);
                }
            }
        }
    }
    return hasSchedule;
}

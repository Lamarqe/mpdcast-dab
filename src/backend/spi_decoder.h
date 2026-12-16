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

#ifndef SPI_DECODER_H_
#define SPI_DECODER_H_

#include <cstdint>
#include <map>
#include <string>
#include <vector>

// Decoder for the binary encoded objects of the Service and Programme Information (SPI, ETSI TS 102 371),
// the broadcast EPG. Decoded are the elements of the "basic" profile (annex A.1): service information (SI)
// and programme information (PI). Unknown elements and attributes are skipped.

// MOT ContentType/ContentSubType of SPI objects (TS 102 371, table 11)
static const int SPI_CONTENT_TYPE = 7;
static const int SPI_SUB_TYPE_SI = 0;
static const int SPI_SUB_TYPE_PI = 1;
// MOT parameters of SPI objects (TS 102 371, table 10)
static const int SPI_PARAM_PROFILE_SUBSET = 0x21;
static const int SPI_PARAM_SCOPE_ID = 0x27;

// DAB bearer (TS 102 371, clause 5.4.5.1.2): dab:<gcc>.<eid>.<sid>.<scids>
struct spi_bearer_t {
    bool valid = false;
    uint8_t ecc = 0;
    uint16_t eid = 0;
    uint32_t sid = 0;
    uint8_t scids = 0;
};

// names and descriptions (the first one, if given in several languages)
struct spi_texts_t {
    std::string shortName;
    std::string mediumName;
    std::string longName;
    std::string shortDescription;
    std::string longDescription;
};

// multimedia element, eg a logo. url is the ContentName of the MOT object in the same carousel
struct spi_multimedia_t {
    std::string url;
    std::string mimeValue;
    std::string type = "logo_unrestricted";
    int width = 0;
    int height = 0;
};

// genre (TS 102 371, clause 5.4.5.4), href as in the XML: urn:tva:metadata:cs:<scheme>:<year>:<cs>.<level1>...
struct spi_genre_t {
    std::string href;
    std::string type = "main";
};

struct spi_service_t {
    std::vector<spi_bearer_t> bearers;
    spi_texts_t texts;
    std::vector<spi_multimedia_t> multimedia;
    std::vector<spi_genre_t> genres;
};

struct spi_service_information_t {
    int version = 0;
    spi_bearer_t ensemble;       // ECC and EId only
    spi_texts_t ensembleTexts;
    std::vector<spi_service_t> services;
};

struct spi_programme_t {
    uint32_t shortId = 0;
    std::string id;
    spi_texts_t texts;
    int64_t startTime = 0;       // UTC, seconds since 1970
    int localTimeOffset = 0;     // seconds
    uint32_t duration = 0;       // seconds
    bool onAir = true;
    bool recommended = false;
    std::vector<spi_multimedia_t> multimedia;
    std::vector<spi_genre_t> genres;
};

struct spi_schedule_t {
    int version = 0;
    int64_t scopeStart = 0;      // UTC, seconds since 1970 (0: not given)
    int64_t scopeEnd = 0;
    spi_bearer_t service;        // service of the schedule (serviceScope or MOT parameter ScopeID)
    std::vector<spi_programme_t> programmes;
};

class SpiDecoder {
public:
    // Return false if the object is not a valid binary encoded object of the expected kind
    bool decodeServiceInformation(const std::vector<uint8_t>& data, spi_service_information_t& result);
    bool decodeSchedule(const std::vector<uint8_t>& data, spi_schedule_t& result);

    // bearerURI in the dab: domain (also the MOT parameter ScopeID of PI objects)
    static bool decodeBearer(const uint8_t* data, size_t length, spi_bearer_t& bearer);
    // timePoint (clause 5.4.5.2). Returns false if invalid
    static bool decodeTime(const uint8_t* data, size_t length, int64_t& utc, int& localTimeOffset);

private:
    struct Tlv {
        uint8_t tag;
        const uint8_t* data;
        size_t length;
    };
    // the data objects (elements or attributes) in data[0..length)
    static bool parseTlvs(const uint8_t* data, size_t length, std::vector<Tlv>& tlvs);

    bool decodeTopLevel(const std::vector<uint8_t>& data, uint8_t expectedTag, std::vector<Tlv>& children);
    std::string decodeString(const Tlv& tlv) const;
    std::string cdata(const Tlv& element) const;
    bool decodeTexts(const Tlv& element, spi_texts_t& texts) const;
    void decodeMediaDescription(const Tlv& element, spi_texts_t& texts,
                                std::vector<spi_multimedia_t>& multimedia) const;
    static bool decodeGenre(const Tlv& element, spi_genre_t& genre);
    bool decodeService(const Tlv& element, spi_service_t& service) const;
    bool decodeProgramme(const Tlv& element, spi_programme_t& programme) const;

    // string token table of the current object (clause 5.5)
    std::map<uint8_t, std::string> tokens;
};

#endif // SPI_DECODER_H_

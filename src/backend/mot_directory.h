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

#ifndef MOT_DIRECTORY_H_
#define MOT_DIRECTORY_H_

#include <cstdint>
#include <functional>
#include <map>
#include <set>
#include <vector>

#include "mot_manager.h"
#include "radio-controller.h"

// MOT decoder for the MOT directory mode (ETSI EN 301 234, clause 7.2): a data carousel of objects,
// described by one MOT directory. Each completely received object is passed on once per TransportId
// (a new version of an object gets a new TransportId).
// Not supported: compressed MOT directory (data group type 7), scrambled bodies (type 5).
class MOTDirectoryDecoder {
public:
    using ObjectCallback = std::function<void(const mot_object_t&)>;

    explicit MOTDirectoryDecoder(ObjectCallback callback);

    // an MSC data group with valid CRC
    void handleDataGroup(const std::vector<uint8_t>& dataGroup);

private:
    struct ObjectHeader {
        size_t bodySize = 0;
        int contentType = 0;
        int contentSubType = 0;
        std::string contentName;
        std::vector<std::pair<int, std::vector<uint8_t>>> parameters;
    };

    bool parseDirectory(const std::vector<uint8_t>& directory);
    static bool parseHeaderInformation(const uint8_t* data, size_t length, ObjectHeader& header);
    void deliverIfComplete(uint16_t transportId);
    void dropBodiesNotInDirectory();

    ObjectCallback callback;

    int directoryTransportId = -1;
    MOTEntity directoryEntity;
    bool directoryValid = false;
    std::map<uint16_t, ObjectHeader> headers;

    std::map<uint16_t, MOTEntity> bodies;
    size_t bufferedBytes = 0;
    // objects of the current directory, which were already passed on
    std::set<uint16_t> delivered;
};

#endif // MOT_DIRECTORY_H_

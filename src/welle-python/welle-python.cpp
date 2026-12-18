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

#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <iomanip>
#include <mutex>
#include <sstream>

#include "backend/radio-receiver.h"
#include "backend/spi_decoder.h"
#include "backend/mot_directory.h"
#include "input/input_factory.h"
#include "various/channels.h"
#ifdef HAVE_TS_ENCODER
#include "output/ts_streamer.h"
#endif

namespace py = pybind11;

#define RUN_IN_ASYNC(cname, name, ...)                                                        \
  py::gil_scoped_acquire gil;                                                                 \
  py::function method = py::get_override(static_cast<const cname *>(this), name);             \
  py::module_::import("asyncio").attr("run_coroutine_threadsafe")(method(__VA_ARGS__), loop);

// Reception statistics are aggregated in C++ and logged periodically.
// Forwarding every FIB or frame event to python would be too costly
// on low end devices.
static constexpr auto STATS_LOG_INTERVAL = std::chrono::seconds(5);

static py::object getStatsLogger()
{
  return py::module_::import("logging").attr("getLogger")("DabStats");
}

static void logStats(const py::object& logger, const std::string& text)
{
  py::gil_scoped_acquire gil;
  logger.attr("info")(text);
}

// --- SPI (EPG) data as python dicts. Times are UTC seconds since 1970 ---
// user application type of the SPI (TS 101 756, table 16)
static const uint16_t UA_TYPE_SPI = 0x7;

static py::object spiBearerToPy(const spi_bearer_t& bearer)
{
  if (!bearer.valid)
    return py::none();
  py::dict d;
  d["ecc"] = bearer.ecc;
  d["eid"] = bearer.eid;
  d["sid"] = bearer.sid;
  d["scids"] = bearer.scids;
  return d;
}

static void spiTextsToPy(const spi_texts_t& texts, py::dict& d)
{
  d["short_name"] = texts.shortName;
  d["medium_name"] = texts.mediumName;
  d["long_name"] = texts.longName;
  d["short_description"] = texts.shortDescription;
  d["long_description"] = texts.longDescription;
}

static py::list spiMultimediaToPy(const std::vector<spi_multimedia_t>& multimedia)
{
  py::list list;
  for (const auto& media : multimedia) {
    py::dict d;
    d["url"] = media.url;
    d["mime_value"] = media.mimeValue;
    d["type"] = media.type;
    d["width"] = media.width;
    d["height"] = media.height;
    list.append(d);
  }
  return list;
}

static py::list spiGenresToPy(const std::vector<spi_genre_t>& genres)
{
  py::list list;
  for (const auto& genre : genres) {
    py::dict d;
    d["href"] = genre.href;
    d["type"] = genre.type;
    list.append(d);
  }
  return list;
}

static py::dict spiServiceInformationToPy(const spi_service_information_t& info)
{
  py::dict result;
  result["version"] = info.version;
  result["ensemble"] = spiBearerToPy(info.ensemble);
  py::dict ensembleTexts;
  spiTextsToPy(info.ensembleTexts, ensembleTexts);
  result["ensemble_names"] = ensembleTexts;
  py::list services;
  for (const auto& service : info.services) {
    py::dict d;
    py::list bearers;
    for (const auto& bearer : service.bearers)
      bearers.append(spiBearerToPy(bearer));
    d["bearers"] = bearers;
    spiTextsToPy(service.texts, d);
    d["multimedia"] = spiMultimediaToPy(service.multimedia);
    d["genres"] = spiGenresToPy(service.genres);
    services.append(d);
  }
  result["services"] = services;
  return result;
}

static py::dict spiScheduleToPy(const spi_schedule_t& schedule)
{
  py::dict result;
  result["version"] = schedule.version;
  result["scope_start"] = schedule.scopeStart;
  result["scope_end"] = schedule.scopeEnd;
  result["service"] = spiBearerToPy(schedule.service);
  py::list programmes;
  for (const auto& programme : schedule.programmes) {
    py::dict d;
    d["short_id"] = programme.shortId;
    d["id"] = programme.id;
    spiTextsToPy(programme.texts, d);
    d["start"] = programme.startTime;
    d["local_time_offset"] = programme.localTimeOffset;
    d["duration"] = programme.duration;
    d["on_air"] = programme.onAir;
    d["recommended"] = programme.recommended;
    d["multimedia"] = spiMultimediaToPy(programme.multimedia);
    d["genres"] = spiGenresToPy(programme.genres);
    programmes.append(d);
  }
  result["programmes"] = programmes;
  return result;
}

// Decodes a SPI object (MOT ContentType 7). Returns None for other or invalid objects and for "advanced" profile objects.
// scopeId: MOT parameter ScopeID (bearer of the service for PI objects), may be empty
static py::object decodeSpi(const std::vector<uint8_t>& data, int contentSubType, const std::vector<uint8_t>& scopeId)
{
  SpiDecoder decoder;
  if (contentSubType == SPI_SUB_TYPE_SI) {
    spi_service_information_t info;
    if (decoder.decodeServiceInformation(data, info))
      return spiServiceInformationToPy(info);
  }
  else if (contentSubType == SPI_SUB_TYPE_PI) {
    spi_schedule_t schedule;
    if (decoder.decodeSchedule(data, schedule)) {
      if (!schedule.service.valid && !scopeId.empty())
        SpiDecoder::decodeBearer(scopeId.data(), scopeId.size(), schedule.service);
      return spiScheduleToPy(schedule);
    }
  }
  return py::none();
}

class ServiceEventHandler : public ProgrammeHandlerInterface {
protected:
  py::object statsLogger;
  std::mutex statsMutex;
  std::string serviceInfo = "Service";
  std::chrono::steady_clock::time_point statsStart = std::chrono::steady_clock::now();
  int logicalFrames = 0;
  int auErrors = 0;
  int rsChecks = 0;
  int rsUncorrectable = 0;
  int rsCorrectedBytes = 0;
  int aacFrames = 0;
  int aacErrors = 0;
  // packet mode data
  bool packetData = false;
public:
  // the service is a SPI (EPG) data carousel: its SPI objects are decoded
  std::atomic<bool> spiService{false};
protected:
  packet_stats_t packetStats;

  // must be called with statsMutex held. Returns an empty string if not due yet.
  std::string takeStatsIfDue()
  {
    const auto now = std::chrono::steady_clock::now();
    if (now - statsStart < STATS_LOG_INTERVAL)
      return {};

    std::ostringstream text;
    text << serviceInfo << ": logical frames " << logicalFrames;
    if (packetData)
      text << ", packets " << packetStats.packets << " (CRC errors " << packetStats.crcErrors
           << ", FEC packets " << packetStats.fecPackets << ", own " << packetStats.ownPackets
           << "), FEC sets " << packetStats.fecSets << " (corrected bytes " << packetStats.rsCorrectedBytes
           << ", uncorrectable rows " << packetStats.rsUncorrectable
           << "), data groups " << packetStats.dataGroups << " (CRC errors " << packetStats.dataGroupCrcErrors
           << ", incomplete " << packetStats.dataGroupsLost << ")";
    else
      text << ", AU CRC errors " << auErrors;
    // For DAB+, there is one RS check per superframe once in sync,
    // but one per logical frame while searching for the superframe sync
    if (rsChecks)
      text << ", RS checks " << rsChecks
           << " (uncorrectable " << rsUncorrectable
           << ", corrected bytes " << rsCorrectedBytes << ")";
    if (aacFrames)
      text << ", AAC decode errors " << aacErrors << "/" << aacFrames;

    statsStart = now;
    logicalFrames = auErrors = 0;
    rsChecks = rsUncorrectable = rsCorrectedBytes = 0;
    aacFrames = aacErrors = 0;
    packetStats = packet_stats_t();
    return text.str();
  }

protected:
  // forwarding of the untouched (LATM) audio stream to python. Only needed if the audio is not decoded
  std::atomic<bool> untouchedStreamEnabled{false};

public:
  ServiceEventHandler(): statsLogger(getStatsLogger()) {}

  void enableUntouchedStream(bool enable)
  {
    untouchedStreamEnabled = enable;
  }

  void setServiceInfo(const std::string& info)
  {
    {
      std::lock_guard<std::mutex> lock(statsMutex);
      serviceInfo = info;
    }
    logStats(statsLogger, "Subscribed: " + info);
  }

  // called once per logical frame (24 ms) with the number of AU CRC errors
  virtual void onFrameErrors(int frameErrors) override
  {
    std::string text;
    {
      std::lock_guard<std::mutex> lock(statsMutex);
      logicalFrames++;
      auErrors += frameErrors;
      text = takeStatsIfDue();
    }
    if (!text.empty())
      logStats(statsLogger, text);
  }

  virtual void onNewAudio(std::vector<int16_t>&& audioData, int sampleRate, const std::string& mode) override {}

  // packet mode data: called once per logical frame (24 ms)
  virtual void onPacketStats(const packet_stats_t& stats) override
  {
    std::string text;
    {
      std::lock_guard<std::mutex> lock(statsMutex);
      packetData = true;
      logicalFrames++;
      packetStats.packets += stats.packets;
      packetStats.crcErrors += stats.crcErrors;
      packetStats.fecPackets += stats.fecPackets;
      packetStats.fecSets += stats.fecSets;
      packetStats.rsCorrectedBytes += stats.rsCorrectedBytes;
      packetStats.rsUncorrectable += stats.rsUncorrectable;
      packetStats.ownPackets += stats.ownPackets;
      packetStats.dataGroups += stats.dataGroups;
      packetStats.dataGroupCrcErrors += stats.dataGroupCrcErrors;
      packetStats.dataGroupsLost += stats.dataGroupsLost;
      text = takeStatsIfDue();
    }
    if (!text.empty())
      logStats(statsLogger, text);
  }

  virtual void onRsErrors(bool uncorrectedErrors, int numCorrectedErrors) override
  {
    std::lock_guard<std::mutex> lock(statsMutex);
    rsChecks++;
    if (uncorrectedErrors)
      rsUncorrectable++;
    rsCorrectedBytes += numCorrectedErrors;
  }

  virtual void onAacErrors(int aacErrors) override
  {
    std::lock_guard<std::mutex> lock(statsMutex);
    aacFrames++;
    if (aacErrors)
      this->aacErrors++;
  }
  virtual void onNewDynamicLabel(const std::string& label) override {}
  virtual void onMOT(const mot_file_t& mot_file) override {}
  virtual void onPADLengthError(size_t announced_xpad_len, size_t xpad_len) override {}
  virtual void ProcessUntouchedStream(const uint8_t* /*data*/, size_t /*len*/, size_t /*duration_ms*/) override {}
};

class PyServiceEventHandler: public ServiceEventHandler {
protected:
  py::object loop;

#ifdef HAVE_TS_ENCODER
  // MPEG-TS stream (original audio and slideshow), multiplexed in the decoder thread.
  // Only the finished TS data is forwarded to python.
  TsStreamer tsStreamer{
    [this](const std::string& ts, int generation) {
      py::gil_scoped_acquire acquire;
      py::bytes data(ts);
      RUN_IN_ASYNC(ServiceEventHandler, "on_new_ts", data, generation);
    },
    [this](const std::string& error, int generation) {
      RUN_IN_ASYNC(ServiceEventHandler, "on_ts_error", error, generation);
    }};

public:
  // Starts the MPEG-TS stream (if not running yet). Returns its generation, which is passed with its data.
  int startTsStream(const std::string& serviceName)
  {
    return tsStreamer.Start(serviceName);
  }

  void stopTsStream()
  {
    tsStreamer.Stop();
  }
#endif

public:
  PyServiceEventHandler(): loop(py::module_::import("asyncio").attr("get_event_loop")())  {}

  virtual void ProcessUntouchedStream(const uint8_t* audioData, size_t len, size_t duration_ms) override 
  {
#ifdef HAVE_TS_ENCODER
    tsStreamer.ProcessAudio(audioData, len, duration_ms);
#endif
    // the untouched stream itself is only needed in python if the audio is not decoded
    if (!untouchedStreamEnabled)
      return;
    py::gil_scoped_acquire acquire;
    py::bytes data((const char*)audioData, len);
    RUN_IN_ASYNC(ServiceEventHandler, "on_new_audio", data, 0, "aac");
  }

  virtual void onNewAudio(std::vector<int16_t>&& audioData, int sampleRate, const std::string& mode) override
  {
    py::gil_scoped_acquire acquire;
    py::bytes data((const char*)audioData.data(), 2*audioData.size());
    RUN_IN_ASYNC(ServiceEventHandler, "on_new_audio", data, sampleRate, mode);
  }

  virtual void onNewDynamicLabel(const std::string& label) override
  {
    RUN_IN_ASYNC(ServiceEventHandler, "on_new_dynamic_label", label);
  }

  virtual void onMOT(const mot_file_t& mot_file) override
  {
    std::string mime_type;
    switch (mot_file.content_sub_type)
    {
      case 0x00: mime_type = "image/gif";  break;
      case 0x01: mime_type = "image/jpeg"; break;
      case 0x02: mime_type = "image/bmp";  break;
      case 0x03: mime_type = "image/png";  break;
      default:   mime_type = "unknown";
    }
#ifdef HAVE_TS_ENCODER
    if (!tsStreamer.SetPicture(std::string((const char*)mot_file.data.data(), mot_file.data.size()), mime_type))
      logStats(statsLogger, serviceInfo + ": failed to decode slideshow picture of type " + mime_type);
#endif
    py::gil_scoped_acquire acquire;
    py::bytes data((const char*)mot_file.data.data(), mot_file.data.size());
    RUN_IN_ASYNC(ServiceEventHandler, "on_mot", data, mime_type, mot_file.content_name);
  }

  virtual void onMOTCarouselState(const mot_carousel_state_t& state) override
  {
    py::gil_scoped_acquire acquire;
    py::list missing;
    for (const auto& name : state.missing)
      missing.append(name);
    RUN_IN_ASYNC(ServiceEventHandler, "on_epg_reception", state.directoryTransportId, state.objects, state.received,
                 state.failed, missing, state.carouselPeriod);
  }

  virtual void onMOTObject(const mot_object_t& object) override
  {
    py::gil_scoped_acquire acquire;
    if (spiService && object.contentType == SPI_CONTENT_TYPE) {
      std::vector<uint8_t> scopeId;
      for (const auto& parameter : object.parameters) {
        // "advanced" profile objects are not decoded (TS 102 371, clause 6.4.3)
        if (parameter.first == SPI_PARAM_PROFILE_SUBSET)
          return;
        if (parameter.first == SPI_PARAM_SCOPE_ID)
          scopeId = parameter.second;
      }
      py::object decoded = decodeSpi(object.data, object.contentSubType, scopeId);
      if (decoded.is_none()) {
        logStats(statsLogger, serviceInfo + ": invalid SPI object " + object.contentName);
        return;
      }
      if (object.contentSubType == SPI_SUB_TYPE_SI) {
        RUN_IN_ASYNC(ServiceEventHandler, "on_spi_service_information", decoded);
      }
      else {
        RUN_IN_ASYNC(ServiceEventHandler, "on_spi_schedule", decoded);
      }
      return;
    }
    py::bytes data((const char*)object.data.data(), object.data.size());
    // header extension parameters: ParamId -> DataField (for repeated parameters the last one)
    py::dict parameters;
    for (const auto& parameter : object.parameters)
      parameters[py::int_(parameter.first)] = py::bytes((const char*)parameter.second.data(), parameter.second.size());
    RUN_IN_ASYNC(ServiceEventHandler, "on_mot_object", data, object.contentType, object.contentSubType,
                 object.contentName, object.transportId, parameters);
  }
};

class NullRadioController : public RadioControllerInterface {
public:
  virtual void onSNR(float snr) override {}
  virtual void onFrequencyCorrectorChange(int fine, int coarse) override  {}
  virtual void onSyncChange(char isSync) override  {}
  virtual void onSignalPresence(bool isSignal) override {}
  virtual void onServiceDetected(uint32_t sId) override {}
  virtual void onNewEnsemble(uint16_t eId) override {}
  virtual void onSetEnsembleLabel(DabLabel& label) override {}
  virtual void onDateTimeUpdate(const dab_date_time_t& dateTime) override {}
  virtual void onFIBDecodeSuccess(bool crcCheckOk, const uint8_t* fib) override  {}
  virtual void onNewImpulseResponse(std::vector<float>&& data) override {}
  virtual void onNewNullSymbol(std::vector<DSPCOMPLEX>&& data) override {}
  virtual void onConstellationPoints(std::vector<DSPCOMPLEX>&& data) override {}
  virtual void onMessage(message_level_t level, const std::string& text, const std::string& text2 = std::string()) override {}
  virtual void onTIIMeasurement(tii_measurement_t&& m) override {}
};

class DeviceMessageHandler : public NullRadioController {
protected:
  py::object logger;
public:
  DeviceMessageHandler(): logger(py::module_::import("logging").attr("getLogger")("DabDevice")) {}

  virtual void onMessage(message_level_t level, const std::string& text, const std::string& text2 = std::string()) override
  {
    std::string log_call(level == message_level_t::Error ? "error" : "info");
    if (!text.empty())
      logger.attr(log_call.c_str())(text);
    if (!text2.empty())
      logger.attr(log_call.c_str())(text2);
  }
};

class ChannelEventHandler : public NullRadioController {
protected:
  py::object statsLogger;
  std::mutex statsMutex;
  InputInterface* input = nullptr;
  std::string channelName;
  bool agc = false;
  std::chrono::steady_clock::time_point statsStart = std::chrono::steady_clock::now();
  bool synced = false;
  int syncedFrames = 0;
  int syncLosses = 0;
  int fibOk = 0;
  int fibTotal = 0;
  int snrCount = 0;
  float snrSum = 0;
  float snrMin = 0;
  bool gainValid = false;
  float gainMin = 0;
  float gainMax = 0;
  int fineCorrector = 0;
  int coarseCorrector = 0;

  // must be called with statsMutex held. Returns an empty string if not due yet.
  std::string takeStatsIfDue()
  {
    const auto now = std::chrono::steady_clock::now();
    if (now - statsStart < STATS_LOG_INTERVAL)
      return {};

    std::ostringstream text;
    text << std::fixed << std::setprecision(1);
    text << "Channel " << channelName << ": frames " << syncedFrames
         << ", sync losses " << syncLosses;
    if (snrCount)
      text << ", SNR avg " << snrSum / snrCount << " dB (min " << snrMin << ")";
    text << ", FIB CRC ok " << fibOk << "/" << fibTotal;
    if (fibTotal)
      text << " (" << 100.0f * fibOk / fibTotal << "%)";
    text << ", freq correction fine " << fineCorrector << " Hz coarse " << coarseCorrector << " Hz";
    if (gainValid)
      text << ", gain " << gainMin << ".." << gainMax << " dB" << (agc ? " (AGC)" : "");

    statsStart = now;
    syncedFrames = syncLosses = 0;
    fibOk = fibTotal = 0;
    snrCount = 0;
    snrSum = 0;
    gainValid = false;
    return text.str();
  }

public:
  ChannelEventHandler(): statsLogger(getStatsLogger()) {}

  void setStatsSource(InputInterface* inputDevice, const std::string& channel, bool isAgc)
  {
    std::lock_guard<std::mutex> lock(statsMutex);
    input = inputDevice;
    channelName = channel;
    agc = isAgc;
    statsStart = std::chrono::steady_clock::now();
  }

  virtual void onSNR(float snr) override
  {
    std::lock_guard<std::mutex> lock(statsMutex);
    snrMin = snrCount ? std::min(snrMin, snr) : snr;
    snrSum += snr;
    snrCount++;
  }

  // called about 5 times per second, independent of the sync state
  virtual void onFrequencyCorrectorChange(int fine, int coarse) override
  {
    std::string text;
    {
      std::lock_guard<std::mutex> lock(statsMutex);
      fineCorrector = fine;
      coarseCorrector = coarse;
      if (input) {
        const float gain = input->getGain();
        gainMin = gainValid ? std::min(gainMin, gain) : gain;
        gainMax = gainValid ? std::max(gainMax, gain) : gain;
        gainValid = true;
      }
      text = takeStatsIfDue();
    }
    if (!text.empty())
      logStats(statsLogger, text);
  }

  // called with true for every synchronized frame, with false when searching for sync
  virtual void onSyncChange(char isSync) override
  {
    std::lock_guard<std::mutex> lock(statsMutex);
    if (isSync) {
      syncedFrames++;
    }
    else if (synced) {
      syncLosses++;
    }
    synced = isSync;
  }

  virtual void onFIBDecodeSuccess(bool crcCheckOk, const uint8_t* fib) override
  {
    std::lock_guard<std::mutex> lock(statsMutex);
    fibTotal++;
    if (crcCheckOk)
      fibOk++;
  }
};
class PyChannelEventHandler : public ChannelEventHandler {
protected:
  py::object loop;

public:
  PyChannelEventHandler(): loop(py::module_::import("asyncio").attr("get_event_loop")())  {}

  virtual void onSyncChange(char isSync) override 
  { 
    ChannelEventHandler::onSyncChange(isSync);
    bool syncBool = (bool) isSync;
    RUN_IN_ASYNC(ChannelEventHandler, "on_sync_change", syncBool);
  }
  virtual void onSignalPresence(bool isSignal) override
  { 
    RUN_IN_ASYNC(ChannelEventHandler, "on_signal_presence", isSignal);
  }

  virtual void onServiceDetected(uint32_t sId) override
  {
    RUN_IN_ASYNC(ChannelEventHandler, "on_service_detected", sId);
  }

  virtual void onNewEnsemble(uint16_t eId) override
  {
    RUN_IN_ASYNC(ChannelEventHandler, "on_new_ensemble", eId);
  }

  virtual void onSetEnsembleLabel(DabLabel& label) override
  {
    RUN_IN_ASYNC(ChannelEventHandler, "on_set_ensemble_label", label.utf8_label());
  }

  virtual void onMessage(message_level_t level, const std::string& text, const std::string& text2 = std::string()) override
  {
    RUN_IN_ASYNC(ChannelEventHandler, "on_message", text, text2, level == message_level_t::Error);
  }
};


class DabDevice {
  protected:
    RadioReceiver* rx = nullptr;
  public:
    std::string deviceName;
    int gain;
    bool decodeAudio;
    DeviceMessageHandler msgHandler;
    CVirtualInput* device = nullptr;
    py::object lock;
    DabDevice(std::string deviceNameParam = "auto", int gainParam = -1, bool decodeAudioParam = true):
        deviceName(deviceNameParam),
        gain(gainParam),
        decodeAudio(decodeAudioParam),
        msgHandler(DeviceMessageHandler()),
        lock(py::module_::import("threading").attr("Lock")()) {}

    virtual bool initialize()
    {
      device = CInputFactory::GetDevice(msgHandler, deviceName);
      if (device == nullptr)
        return false;

      if (device->getID() == CDeviceID::NULLDEVICE) 
      {
        // We are not interested in a non-functional fallback device.
        py::gil_scoped_release release;
        delete device;
        device = nullptr;
        return false;
      }

      if (gain == -1)
        device->setAgc(true);
      else
        device->setGain(gain);
      return true;
    }

    virtual ~DabDevice() 
    {
    }
    
    virtual void close_device() 
    {
      if (device)
      {
        py::gil_scoped_release release;
        delete device;
        device = nullptr;
      }
    }

    virtual void reset_channel()
    {
      if (rx)
      {
        py::gil_scoped_release release;
        device->stop();
        delete rx;
        rx = nullptr;
      }
    }

    virtual bool set_channel(std::string channel, ChannelEventHandler& handler, bool isScan = false)
    {
      if (rx)
        return false;

      py::gil_scoped_release release;
      Channels channels;
      auto freq = channels.getFrequency(channel);
      device->setFrequency(freq);
      device->reset();

      handler.setStatsSource(device, channel, gain == -1);

      RadioReceiverOptions rro;
      rx = new RadioReceiver(handler, *device, rro, 1, decodeAudio);

      rx->restart(isScan);
      return true;
    }
    
    virtual std::optional<std::string> get_channel()
    {
      if (!rx)
        return std::nullopt;

      int frequency = device->getFrequency();
      try
      {
        Channels channels;
        return channels.getChannelForFrequency(frequency);
      }
      catch (std::out_of_range& e)
      {
        return std::nullopt;
      }
    }

    virtual bool subscribe_service(ServiceEventHandler& handler, uint32_t sId)
    {
      if (!rx)
        return false;

      py::gil_scoped_release release;
      const Service& sadd = rx->getService(sId);

      std::ostringstream info;
      info << "Service '" << sadd.serviceLabel.utf8_label() << "' (SId 0x"
           << std::hex << sId << std::dec << ")";
      for (const ServiceComponent& sc : rx->getComponents(sadd)) {
        if (sc.transportMode() == TransportMode::Audio) {
          const Subchannel sub = rx->getSubchannel(sc);
          info << " subchannel " << sub.subChId << ", " << sub.bitrate() << " kbit/s, "
               << sub.protection() << ", "
               << (sc.audioType() == AudioServiceComponentType::DABPlus ? "DAB+" : "DAB");
          break;
        }
        if (RadioReceiver::isDecodablePacketData(sc)) {
          const Subchannel sub = rx->getSubchannel(sc);
          info << " subchannel " << sub.subChId << ", " << sub.bitrate() << " kbit/s, "
               << sub.protection() << ", packet data, address " << sc.packetAddress
               << ", DSCTy " << sc.DSCTy << ", FEC " << (sub.fecScheme == 1 ? "signalled" : "not signalled");
          break;
        }
      }
      const auto userApplications = rx->getUserApplications(sId, 0);
      handler.spiService = std::find(userApplications.begin(), userApplications.end(), UA_TYPE_SPI) != userApplications.end();
      if (handler.spiService)
        info << ", SPI";
      handler.setServiceInfo(info.str());
      handler.enableUntouchedStream(!decodeAudio);

      return rx->addServiceToDecode(handler, "", sadd);
    }

    virtual bool unsubscribe_service(uint32_t sId)
    {
      if (!rx)
        return false;

      py::gil_scoped_release release;
      const Service& sremove = rx->getService(sId);
      rx->removeServiceToDecode(sremove);
      return true;
    }

    virtual std::optional<std::string> get_service_name(uint32_t sId)
    {
      if (!rx)
        return std::nullopt;

      py::gil_scoped_release release;
      const Service& srv = rx->getService(sId);

      if (srv.serviceId != 0) 
        return srv.serviceLabel.utf8_label();
      else
        return std::nullopt;
    }

    // user application types (FIG 0/13) of the primary component of a service, eg 0x7 for SPI (EPG)
    virtual std::vector<uint16_t> get_user_applications(uint32_t sId)
    {
      if (!rx)
        return {};
      py::gil_scoped_release release;
      return rx->getUserApplications(sId, 0);
    }

    virtual bool is_audio_service(uint32_t sId)
    {
      py::gil_scoped_release release;
      const Service& srv = rx->getService(sId);
      if (srv.serviceId != 0) 
      {
        for (const ServiceComponent& sc : rx->getComponents(srv))
        {
          if (sc.transportMode() == TransportMode::Audio &&
              sc.audioType() == AudioServiceComponentType::DABPlus)
          return true;
        }
      }
      // service unknown
      return false;
    }

    const py::object getLock()
    {
      return lock;
    }
};

std::list<std::string> all_channel_names ()
{
  Channels chans;
  std::list<std::string> result;
  result.emplace_back(chans.getCurrentChannel());
  for (int i = 1; i < NUMBEROFCHANNELS; ++i)
  {
    result.emplace_back(chans.getNextChannel());
  }    
  return result; 
}


PYBIND11_MODULE(welle_io, m) 
{
  auto serviceEventHandler = py::class_<ServiceEventHandler, PyServiceEventHandler>(m, "ServiceEventHandler")
     .def(py::init<>());
#ifdef HAVE_TS_ENCODER
  // Instances created from python (subclasses) are always PyServiceEventHandler instances
  serviceEventHandler
     .def("start_ts_stream", [](ServiceEventHandler& self, const std::string& serviceName) {
         return dynamic_cast<PyServiceEventHandler&>(self).startTsStream(serviceName);
       }, py::arg("service_name"), py::call_guard<py::gil_scoped_release>())
     .def("stop_ts_stream", [](ServiceEventHandler& self) {
         dynamic_cast<PyServiceEventHandler&>(self).stopTsStream();
       }, py::call_guard<py::gil_scoped_release>());
#endif
#ifdef WELLE_TEST_HOOKS
  // Only for tests without DAB hardware: inject audio units and slideshow pictures like the decoder does
  serviceEventHandler
     .def("_test_untouched_stream", [](ServiceEventHandler& self, const py::bytes& data, size_t duration_ms) {
         std::string audio = data;
         py::gil_scoped_release release;
         self.ProcessUntouchedStream((const uint8_t*) audio.data(), audio.size(), duration_ms);
       })
     .def("_test_mot", [](ServiceEventHandler& self, const py::bytes& data, int content_sub_type) {
         std::string picture = data;
         mot_file_t mot_file;
         mot_file.data.assign(picture.begin(), picture.end());
         mot_file.content_sub_type = content_sub_type;
         mot_file.content_name = "test";
         py::gil_scoped_release release;
         self.onMOT(mot_file);
       });
#endif

  py::class_<ChannelEventHandler, PyChannelEventHandler>(m, "ChannelEventHandler")
     .def(py::init<>());

  py::class_<DabDevice>(m, "DabDevice")
     .def(py::init<const std::string&, int, bool>(), py::arg("device_name") = "auto", py::arg("gain") = -1, py::kw_only(), py::arg("decode_audio") = true)
     .def("initialize", &DabDevice::initialize)
     .def("close_device", &DabDevice::close_device)
     .def("set_channel", &DabDevice::set_channel, py::arg("channel"), py::arg("handler"), py::arg("isScan") = false)
     .def("get_channel", &DabDevice::get_channel)
     .def("reset_channel", &DabDevice::reset_channel)
     .def("subscribe_service", &DabDevice::subscribe_service)
     .def("unsubscribe_service", &DabDevice::unsubscribe_service)
     .def("get_service_name", &DabDevice::get_service_name)
     .def("is_audio_service", &DabDevice::is_audio_service)
     .def("get_user_applications", &DabDevice::get_user_applications)
     .def_readonly("device_name", &DabDevice::deviceName)
     .def_readonly("gain", &DabDevice::gain)
     .def_property_readonly("lock", &DabDevice::getLock);

  m.def("all_channel_names", &all_channel_names);
  // feeds MSC data groups into an MOT directory decoder. Returns its events:
  // ("object", TransportId, ContentName, data) and ("state", objects, received, failed). For tests
  m.def("_test_mot_carousel", [](const std::vector<py::bytes>& dataGroups) {
          py::list events;
          MOTDirectoryDecoder decoder(
            [&events](const mot_object_t& object) {
              events.append(py::make_tuple("object", object.transportId, object.contentName,
                                           py::bytes((const char*)object.data.data(), object.data.size())));
            },
            [&events](const mot_carousel_state_t& state) {
              events.append(py::make_tuple("state", state.objects, state.received, state.failed));
            });
          for (const auto& dataGroup : dataGroups) {
            const std::string d(dataGroup);
            decoder.handleDataGroup(std::vector<uint8_t>(d.begin(), d.end()));
          }
          return events;
        });
  // decodes a SPI object (MOT ContentSubType 0: service information, 1: programme information). For tests
  m.def("decode_spi", [](const py::bytes& data, int contentSubType, const py::bytes& scopeId) {
          const std::string d(data), s(scopeId);
          return decodeSpi(std::vector<uint8_t>(d.begin(), d.end()), contentSubType,
                           std::vector<uint8_t>(s.begin(), s.end()));
        }, py::arg("data"), py::arg("content_sub_type"), py::arg("scope_id") = py::bytes());

}

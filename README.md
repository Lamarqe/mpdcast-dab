# MpdCast DAB
=====================

MpdCast DAB combines two major functionalitities: 
* DAB+ streaming server with support for radio text and live pictures
* MPD to Google cast streaming application, including song / program details (text and pictures) for
    * MPD local database
    * TvHeadend
    * The included DAB+ streaming server itself
    * Cast control using your favorite MPD client
    * Remote control of MPD from the cast device or the google home app 

MpdCast DAB is based on the DAB+ implementation of welle.io (https://github.com/AlbrechtL/welle.io), with a significantly improved reception algorithm for weak channels.

Table of contents
====

  * [Usage](#usage)
    * [MPD Cast](#mpd-cast)
    * [DAB+ Server](#dab-server)
  * [Installation](#installation)
  * [Configuration](#configuration)
  * [Command-line parameters](#command-line-parameters)
  * [Supported Hardware](#supported-hardware)
  * [Building](#building)

Usage
=====
### MPD Cast
When MPD starts playback, MpdCast DAB casts the MPD stream to the cast device configured in mpd.conf (see [Configuration](#configuration)).

The cast device shows:
* local songs with title, artist and cover
* TvHeadend channels with the current program and its progress
* DAB+ stations with station logo, dynamic label and slideshow
* the MPD queue; on devices with a touch display, an entry can be selected to play it

Control of the cast device playback is done by default from your favorite MPD client application (e.g. M.A.L.P, but also iOS or Windows applications). 
In reverse direction, MPD can be controlled from the cast device and from the cast controls of the phone: play / pause / stop, next / previous, shuffle, repeat and seeking within songs.

The volume of MPD and the volume of the cast device are kept in sync while casting. At the start of casting, MPD takes over the volume of the cast device.

https://github.com/user-attachments/assets/aa51e883-9562-4fe4-a707-abf69f602a4f

Cast controls in the Google Home app on Android:

<img src="https://github.com/Lamarqe/mpdcast-dab/raw/main/docs/cast_android.png" alt="Cast controls in the Google Home app" width="300">

### DAB+ Server
#### Web UI
The web UI is available on the configured port (eg `http://192.168.2.48:8864`).

![Screenshot](https://github.com/Lamarqe/mpdcast-dab/raw/main/docs/dab_webui.png)

* **Start scan** searches all DAB channels for radio services. The stations are listed during the scan, grouped by ensemble and sorted alphabetically.
* **Save stations** stores the scan result. It is loaded on the next start, without a new scan.
* Selecting a station plays it in the browser, together with its dynamic label and slideshow.

#### Playlists
The button **Playlist** in the top right of the web UI downloads the stations of the scan as .m3u8 playlist (`DAB.m3u8`), for audio players like VLC or MPD:

```
#EXTINF:-1,gong fm
http://192.168.2.48:8864/stream/6C/gong%20fm
#EXTINF:-1,GONG NUERNBERG
http://192.168.2.48:8864/stream/10C/GONG%20NUERNBERG
#EXTINF:-1,HIT RADIO N1
http://192.168.2.48:8864/stream/10C/HIT%20RADIO%20N1
#EXTINF:-1,KLASSIK RADIO
http://192.168.2.48:8864/stream/5C/KLASSIK%20RADIO
#EXTINF:-1,LIEBLINGSRADIO
http://192.168.2.48:8864/stream/10C/LIEBLINGSRADIO
#EXTINF:-1,max neo
http://192.168.2.48:8864/stream/10C/max%20neo
```

Each entry streams a radio service via HTTP: `http://<host>:<port>/stream/<channel>/<station>`.
Multiple services of the received channel can be streamed simultaneously, each to any number of clients.

The button **Playlist (MPEG-TS)** downloads the playlist with MPEG-TS streams (`DAB.m3u8?format=ts`). It additionally provides the slideshow and the dynamic label in external video players like VLC.

#### MPEG-TS streams with embedded label and pictures
Appending `.ts` to a stream URL (eg `http://192.168.2.48:8864/stream/10C/GONG%20NUERNBERG.ts`) delivers the service as MPEG transport stream:
  * the original DAB+ audio (HE-AAC, passed through without re-encoding)
  * the slideshow pictures as video track
  * the dynamic label as ICY stream title

The streams can be played with VLC (title and picture) and MPD (title).

![MPEG-TS stream in VLC](https://github.com/Lamarqe/mpdcast-dab/raw/main/docs/dab_ts_vlc.png)

Installation
========
### Pre-built packages
For Debian 12 / 13, Raspberry Pi OS 12 / 13 (64-bit) and Ubuntu 24.04 / 26.04, from my [apt repository](https://github.com/Lamarqe/apt):

```
. /etc/os-release
sudo curl -fo /etc/apt/sources.list.d/lamarqe.sources https://lamarqe.github.io/apt/$VERSION_CODENAME.sources
sudo apt update
sudo apt install mpdcast-dab
```

On Debian 12 and Raspberry Pi OS 12, MPEG-TS streams with embedded label and pictures are not available, because their FFmpeg version is too old.

Configuration
=====
MpdCast DAB reads mpd.conf and requires / reads the following properties in it:
  * `audio_output` of type `"httpd"` must be enabled
  * the `name` property must be set to your chromecast device name, eg: `"Nest Hub"`
  * optional: `mixer_type "null"` enables the volume control in MPD clients, which is forwarded to the cast device. MPD itself does not change the audio data.

example config:

```
audio_output {
        type            "httpd"
        name            "Nest Hub"
        mixer_type      "null"          # enable audio control, but outside of MPD
        encoder         "lame"          # optional, vorbis or lame
        port            "8000"
        bind_to_address "0.0.0.0"       # optional, IPv4 or IPv6
        quality         "7.0"           # do not define if bitrate is defined
        bitrate         "192"           # do not define if quality is defined
        format          "48000:16:2"
        max_clients     "0"             # optional 0=no limit
}
```

Command-line parameters
=====

Parameter | Description | Default Value
------ | ---------- | ---------- 
-p PORT, --port PORT | Communication port to use | 8864
-c CONF, --conf CONF | MPD config file to use | /etc/mpd.conf
--mpd-host MPD_HOST | Host / IP of the MPD server (its config file must be available locally via --conf) | localhost
--disable-dabserver | Disable DAB server functionality | False
--disable-mpdcast | Disable MPD Cast functionality | False
--epg-time EPG_TIME | Daily time of the DAB EPG reception (HH:MM, local time) | 03:00
--disable-epg | Disable the reception of the DAB EPG | False
--verbose | Enable verbose output | False

Supported Hardware
====================
MpdCast DAB is intended to be used with an RTL-SDR device (https://www.rtl-sdr.com/)

Building
====================

General Information
---
The following libraries and their development files are needed:
* Python >= 3.11 
* FFTW3f
* FFmpeg >= 9 (libavcodec, libavutil) or libfaad (used if FFmpeg is older than 9)
* optional: FFmpeg >= 6 (libavformat, libswscale) for MPEG-TS streams with embedded label and pictures
* librtlsdr
* pybind11

Debian / Ubuntu Linux
---
This section shows how to compile MpdCast DAB on Debian or Ubuntu (tested with Ubuntu 24.04).

1. Install the base requirements

```
sudo apt install git build-essential cmake
```

2. Install the following packages

```
sudo apt install python3-dev libfftw3-dev libavcodec-dev libavutil-dev libavformat-dev libswscale-dev libfaad-dev librtlsdr-dev pybind11-dev
```

3. Clone MpdCast DAB

```
git clone https://github.com/Lamarqe/mpdcast-dab.git
```

4. Build MpdCast DAB (using cmake)

```
cd mpdcast-dab
cmake -B build
make -C build -j3
```

5. Run MpdCast DAB and enjoy it

```
python3 -m mpdcast_dab
```

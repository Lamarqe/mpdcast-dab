/**
Cast receiver app intended for playing local media.
*/


/*
 * Convenience variables to access the CastReceiverContext and PlayerManager.
 */
const context = cast.framework.CastReceiverContext.getInstance();
const playerManager = context.getPlayerManager();

/**
 * Debug Logger
 */
const castDebugLogger = cast.debug.CastDebugLogger.getInstance();
const LOG_RECEIVER_TAG = 'Receiver';

/*
 * Uncomment below line to enable debug logger, show a 'DEBUG MODE' tag at
 * top left corner and show debug overlay.
 */
//  context.addEventListener(cast.framework.system.EventType.READY, () => {
//   if (!castDebugLogger.debugOverlayElement_) {
//     /**
//      *  Enable debug logger
//      */
//       castDebugLogger.setEnabled(true);

//     /**
//      * Show debug overlay.
//      */
//       castDebugLogger.showDebugLogs(true);
//   }
// });

/*
 * Set verbosity level for Core events.
 */
castDebugLogger.loggerLevelByEvents = {
  'cast.framework.events.category.CORE':          cast.framework.LoggerLevel.DEBUG,
  'cast.framework.events.EventType.MEDIA_STATUS': cast.framework.LoggerLevel.DEBUG
};

/*
 * Set verbosity level for custom tag.
 * Enables log messages for error, warn, info and debug.
 */
castDebugLogger.loggerLevelByTags = {
  LOG_RECEIVER_TAG: cast.framework.LoggerLevel.DEBUG
};

/*
 * Log errors on playerManager.
 */
playerManager.addEventListener(
  cast.framework.events.EventType.ERROR, (event) => {
    if (event) {
      reportError('Error occured. Detailed Error Code: ' + event.detailedErrorCode);
    }
});

/*
 * Progress bar.
 * The sender adds the position of songs (and TvHeadend shows with EPG data) to the metadata update:
 *   customData: {progress: {elapsed: <seconds>, duration: <seconds>, seekable: bool}}
 * The progress is set as section of the stream in the metadata (needed by the touch UI).
 * Radio stations are loaded as LIVE stream: shown without progress, TvHeadend shows with section.
 * Songs are loaded as BUFFERED stream (touch displays do not offer seeking within live streams).
 * The position of the song / show within the endless stream is kept in currentSection.
 * The media status reports the position within the song / show (see sectionRelativeStatus),
 * as used by all UIs (touch UI and senders). Seeking (only songs) is forwarded to the sender (MPD seekcur),
 * which then reloads the stream.
 */
// the current song / show: start in media time, duration and whether it is seekable (MPD songs), or null
let currentSection = null;

// whether the current section is a seekable song
function isSeekableSong() {
  return Boolean(currentSection && currentSection.seekable);
}

// Applies the progress of a metadata update to the given media information (and sets currentSection).
// It is applied to the queue item (QUEUE_UPDATE interceptor) as well as to the media information
// of the player (REQUEST_QUEUE_UPDATE listener): CAF applies the media of the item, including its duration,
// but the listener is called before the interceptor. So both need it, independent of their order.
function applyProgress(media, customData) {
  const progress = customData && customData.progress;
  const valid = progress && typeof progress.elapsed === 'number' && progress.duration > 0;
  const start = valid ? playerManager.getCurrentTimeSec() - progress.elapsed : 0;
  currentSection = valid ? {start: start, duration: progress.duration, seekable: Boolean(progress.seekable)}
                         : null;
  if (isSeekableSong()) {
    // The endless stream has an infinite duration, for which the touch UI does not offer seeking.
    media.duration = currentSection.start + currentSection.duration;
  }
  if (media.metadata) {
    if (valid) {
      media.metadata.sectionStartTimeInMedia = start;
      media.metadata.sectionDuration         = progress.duration;
    } else {
      delete media.metadata.sectionStartTimeInMedia;
      delete media.metadata.sectionDuration;
    }
  }
}

/*
 * Apply metadata changes on the current queue item directly to the player
 */
playerManager.addEventListener(
  cast.framework.events.EventType.REQUEST_QUEUE_UPDATE, (event) => {
    // eg next / previous requests (jump) do not contain items
    if (!event.requestData || !event.requestData.items) {
      return;
    }
    let currentId = playerManager.getQueueManager().getCurrentItem().itemId;
    event.requestData.items.forEach((item) => {
      if (item.itemId == currentId)  {
        let mediaInformation = playerManager.getMediaInformation();
        mediaInformation.metadata = item.media.metadata;
        try {
          applyProgress(mediaInformation, item.customData);
        } catch (error) {
          reportError(`Failed to apply progress: ${error}`);
        }
        playerManager.setMediaInformation(mediaInformation);
        updateSupportedCommands();
      }
    });
});


/*
 * MPD remote control.
 * The cast receiver only plays the MPD http stream, the actual playback is controlled by MPD.
 * Requests of the cast senders (eg Google Home app, Android media notification, touch display
 * or voice commands) are therefore forwarded to the mpdcast sender via a custom namespace:
 *   receiver -> sender: {type: 'COMMAND', command: 'next' | 'previous' | 'play' | 'pause' | 'stop'
 *                                                  | 'shuffle' | 'repeat' | 'select' | 'seek',
 *                        shuffle: bool (optional), repeatMode: <RepeatMode>, entity: string,
 *                        selectionId: number, position: number (seconds within the song)}
 * In return, the mpdcast sender informs us about the MPD state and the selectable MPD queue entries:
 *   sender -> receiver: {type: 'STATE', hasNext: bool, hasPrevious: bool, paused: bool,
 *                        shuffle: bool, repeatMode: <RepeatMode>}
 *   sender -> receiver: {type: 'BROWSE', title: string,
 *                        items: [{entity, title, subtitle, image, isRadio, isCurrent, duration}]}
 *   sender -> receiver: {type: 'SELECTED', selectionId: number}
 * Errors of the receiver are reported to the sender as well (see reportError):
 *   receiver -> sender: {type: 'ERROR', message: string}
 * (pychromecast overwrites a field named requestId in all messages, so selectionId is used)
 */
const MPDCAST_NAMESPACE = 'urn:x-cast:com.github.lamarqe.mpdcast';

const Command = cast.framework.messages.Command;
// The stream itself is not seekable. SEEK is only added for songs of MPD, see updateSupportedCommands
const BASE_COMMANDS =
  (Command.ALL_BASIC_MEDIA & ~Command.SEEK) |
  Command.STREAM_TRANSFER |
  Command.QUEUE_SHUFFLE |
  Command.QUEUE_REPEAT;

// repeat / random mode of MPD, reported in every media status (to the senders and the player UI)
let mpdRepeatMode = cast.framework.messages.RepeatMode.REPEAT_OFF;
let mpdShuffle    = false;
// queue commands supported by MPD in its current state
let mpdQueueCommands = 0;

function updateSupportedCommands() {
  let commands = BASE_COMMANDS | mpdQueueCommands;
  if (isSeekableSong()) {
    commands |= Command.SEEK;
  }
  playerManager.setSupportedMediaCommands(commands, false);
}

function applyMpdState(state) {
  mpdQueueCommands = 0;
  if (state.hasNext) {
    mpdQueueCommands |= Command.QUEUE_NEXT;
  }
  if (state.hasPrevious) {
    mpdQueueCommands |= Command.QUEUE_PREV;
  }
  if (state.repeatMode) {
    mpdRepeatMode = state.repeatMode;
  }
  mpdShuffle = Boolean(state.shuffle);
  if (state.paused) {
    // MPD got paused (eg via another MPD client): pause the player as well.
    // Resuming is done by the sender, which reloads the stream.
    const playerState = playerManager.getPlayerState();
    if (playerState === cast.framework.messages.PlayerState.PLAYING ||
        playerState === cast.framework.messages.PlayerState.BUFFERING) {
      playerManager.pause();
    }
  }
  updateSupportedCommands();
  // include the media / queue data: the player UI takes the shuffle and repeat state from there
  playerManager.broadcastStatus(true);
}

// Errors are forwarded to the sender, which writes them into its log
function reportError(text) {
  castDebugLogger.error(LOG_RECEIVER_TAG, text);
  try {
    context.sendCustomMessage(MPDCAST_NAMESPACE, undefined, {type: 'ERROR', message: text});
  } catch (error) {
    // eg the context is not started yet
  }
}

function forwardCommand(command, parameters = {}) {
  castDebugLogger.info(LOG_RECEIVER_TAG, `Forwarding command: ${command}`);
  const message = Object.assign({type: 'COMMAND', command: command}, parameters);
  // no sender id: broadcast to all connected senders
  context.sendCustomMessage(MPDCAST_NAMESPACE, undefined, message);
}

/*
 * Browse content: list of MPD queue entries, selectable on touch displays (eg Nest Hub).
 * Selecting an entry results in a LOAD request with the entity of the entry.
 */
const MPDCAST_ENTITY_PREFIX = 'mpdcast:';

// browse entries by entity, to show their details while the selection gets processed
let browseEntries = new Map();
// media information of the last regular load, ie the MPD stream
let streamMedia = null;
// select requests waiting for the confirmation of the sender, by selection id
const pendingSelections = new Map();
let lastSelectionId = 0;
// maximum time to wait for the confirmation, the stream is loaded afterwards in any case
const SELECTION_TIMEOUT_MS = 5000;

// Let MPD switch to the selected entry. Resolves once the sender confirmed the switch.
function requestSelection(entity) {
  const selectionId = ++lastSelectionId;
  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      castDebugLogger.warn(LOG_RECEIVER_TAG, `No confirmation for selection ${selectionId}`);
      pendingSelections.delete(selectionId);
      resolve();
    }, SELECTION_TIMEOUT_MS);
    pendingSelections.set(selectionId, () => {
      clearTimeout(timer);
      resolve();
    });
    forwardCommand('select', {entity: entity, selectionId: selectionId});
  });
}

function confirmSelection(selectionId) {
  const resolve = pendingSelections.get(selectionId);
  if (resolve) {
    pendingSelections.delete(selectionId);
    resolve();
  }
}

function applyBrowseContent(browse) {
  browseEntries = new Map((browse.items || []).map((entry) => [entry.entity, entry]));
  const items = (browse.items || []).map((entry) => {
    const item = new cast.framework.ui.BrowseItem();
    item.entity    = entry.entity;
    item.title     = entry.title;
    // CAF has no marker for the current entry
    item.subtitle  = entry.isCurrent ? ['\u25B6', entry.subtitle].filter(Boolean).join(' ') : entry.subtitle;
    item.image     = new cast.framework.messages.Image(entry.image);
    item.imageType = entry.isRadio ? cast.framework.ui.BrowseImageType.RADIO_STATION
                                   : cast.framework.ui.BrowseImageType.MUSIC_TRACK;
    if (entry.isRadio) {
      item.mediaBadge = cast.framework.ui.BrowseMediaBadge.LIVE;
    } else if (entry.duration > 0) {
      // shown on the image
      item.duration = Math.round(entry.duration);
    }
    return item;
  });
  let content = null;
  if (items.length > 0) {
    content = new cast.framework.ui.BrowseContent();
    content.title             = browse.title;
    content.items             = items;
    content.targetAspectRatio = cast.framework.ui.BrowseImageAspectRatio.SQUARE_1_TO_1;
  }
  cast.framework.ui.Controls.getInstance().setBrowseContent(content);
}

context.addCustomMessageListener(MPDCAST_NAMESPACE, (event) => {
  if (!event.data) {
    return;
  }
  try {
    if (event.data.type === 'STATE') {
      applyMpdState(event.data);
    } else if (event.data.type === 'BROWSE') {
      applyBrowseContent(event.data);
    } else if (event.data.type === 'SELECTED') {
      confirmSelection(event.data.selectionId);
    }
  } catch (error) {
    reportError(`Failed to apply ${event.data.type}: ${error}`);
  }
});

function createStreamLoad(loadRequestData, entity) {
  const entry = browseEntries.get(entity);
  const metadata = new cast.framework.messages.MusicTrackMediaMetadata();
  if (entry) {
    metadata.title  = entry.title;
    metadata.artist = entry.subtitle;
    metadata.images = [new cast.framework.messages.Image(entry.image)];
  }
  const media = new cast.framework.messages.MediaInformation();
  media.contentId   = streamMedia.contentId;
  media.contentUrl  = streamMedia.contentUrl;
  media.contentType = streamMedia.contentType;
  // the sender loads radio stations as live stream and songs as buffered (seekable) stream
  media.streamType  = entry ? (entry.isRadio ? cast.framework.messages.StreamType.LIVE
                                             : cast.framework.messages.StreamType.BUFFERED)
                            : streamMedia.streamType;
  media.metadata    = metadata;
  loadRequestData.media    = media;
  loadRequestData.autoplay = true;
  delete loadRequestData.entity;
  return loadRequestData;
}

playerManager.setMessageInterceptor(
  cast.framework.messages.MessageType.LOAD, (loadRequestData) => {
    // A selected browse entry: MPD has to play it. The load request itself must not be dropped,
    // as CAF would wait for its completion forever (and queue all further media commands).
    // So let MPD switch to the selected entry first, then (re)load the MPD stream.
    // Loading only afterwards avoids playing the end of the previous song from the stream buffer.
    // All other loads (the MPD stream, sent by the mpdcast sender) are processed as usual.
    const media = loadRequestData.media || {};
    // the loaded stream starts without progress, the sender provides it with the next metadata update
    currentSection = null;
    updateSupportedCommands();
    const entity = [media.entity, loadRequestData.entity, media.contentId]
      .find((value) => typeof value === 'string' && value.startsWith(MPDCAST_ENTITY_PREFIX));
    if (!entity) {
      streamMedia = media;
      return loadRequestData;
    }
    if (!streamMedia) {
      // should not happen: the receiver is only started by the sender to play the stream
      forwardCommand('select', {entity: entity});
      return new cast.framework.messages.ErrorData(cast.framework.messages.ErrorType.LOAD_CANCELLED);
    }
    return requestSelection(entity).then(() => createStreamLoad(loadRequestData, entity));
});

playerManager.setMessageInterceptor(
  cast.framework.messages.MessageType.QUEUE_UPDATE, (requestData) => {
    // Next / previous requests arrive as QUEUE_UPDATE with a jump. This includes the QUEUE_NEXT
    // and QUEUE_PREV messages: CAF converts them internally into a QUEUE_UPDATE.
    // (CAF does not allow interceptors for QUEUE_NEXT / QUEUE_PREV, setting one throws.)
    // Shuffle and repeat requests also arrive as QUEUE_UPDATE.
    // All other queue updates (metadata changes) are processed as usual.
    let forwarded = false;
    if (typeof requestData.jump === 'number' && requestData.jump !== 0) {
      forwardCommand(requestData.jump > 0 ? 'next' : 'previous');
      forwarded = true;
    }
    if (typeof requestData.shuffle === 'boolean') {
      forwardCommand('shuffle', {shuffle: requestData.shuffle});
      forwarded = true;
    }
    if (requestData.repeatMode) {
      forwardCommand('repeat', {repeatMode: requestData.repeatMode});
      forwarded = true;
    }
    if (!forwarded && Array.isArray(requestData.items)) {
      // Metadata update of the sender: CAF applies the media of the updated item, see applyProgress
      const currentItem = playerManager.getQueueManager().getCurrentItem();
      requestData.items.forEach((item) => {
        if (item.media && currentItem && item.itemId == currentItem.itemId) {
          try {
            applyProgress(item.media, item.customData);
          } catch (error) {
            reportError(`Failed to apply progress: ${error}`);
          }
        }
      });
    }
    return forwarded ? null : requestData;
});

playerManager.setMessageInterceptor(
  cast.framework.messages.MessageType.PAUSE, (requestData) => {
    // pause the player right away, MPD follows
    forwardCommand('pause');
    return requestData;
});

playerManager.setMessageInterceptor(
  cast.framework.messages.MessageType.PLAY, () => {
    // Do not resume the outdated stream buffer.
    // The sender resumes MPD and reloads the stream.
    forwardCommand('play');
    return null;
});

// time to wait for further seek requests before forwarding the last one
const SEEK_DEBOUNCE_MS = 400;
let seekTimer = null;
// Senders (eg Google Home app) repeat a seek request as long as it is not answered.
// Ignore repetitions of the last forwarded seek target within this time.
const SEEK_REPEAT_MS = 10000;
let lastSeek = {position: null, time: 0};

playerManager.setMessageInterceptor(
  cast.framework.messages.MessageType.SEEK, (requestData) => {
    // The stream is not seekable: let MPD seek within the current song, the sender reloads the stream.
    // Seek targets are positions within the song, as reported by the media status (see sectionRelativeStatus).
    if (!isSeekableSong()) {
      return null;
    }
    let position;
    if (typeof requestData.currentTime === 'number') {
      position = requestData.currentTime;
    } else if (typeof requestData.relativeTime === 'number') {
      position = playerManager.getCurrentTimeSec() - currentSection.start + requestData.relativeTime;
    } else {
      return null;
    }
    position = Math.max(0, Math.min(position, currentSection.duration - 1));
    if (position === lastSeek.position && Date.now() - lastSeek.time < SEEK_REPEAT_MS) {
      return null;
    }
    // Dragging or repeated tapping creates several seek requests in a row. Each seek reloads the stream,
    // so only forward the last one.
    clearTimeout(seekTimer);
    seekTimer = setTimeout(() => {
      lastSeek = {position: position, time: Date.now()};
      forwardCommand('seek', {position: position});
    }, SEEK_DEBOUNCE_MS);
    return null;
});

playerManager.setMessageInterceptor(
  cast.framework.messages.MessageType.STOP, (requestData) => {
    forwardCommand('stop');
    return requestData;
});

/*
 * Buttons of the player UI on touch displays (eg Nest Hub).
 * By default, only previous / next are shown. Add shuffle and repeat.
 * Buttons are only displayed if the corresponding command is supported.
 */
try {
  const controls = cast.framework.ui.Controls.getInstance();
  const Slot   = cast.framework.ui.ControlsSlot;
  const Button = cast.framework.ui.ControlsButton;
  controls.clearDefaultSlotAssignments();
  controls.assignButton(Slot.SLOT_SECONDARY_1, Button.SHUFFLE);
  controls.assignButton(Slot.SLOT_PRIMARY_1,   Button.QUEUE_PREV);
  controls.assignButton(Slot.SLOT_PRIMARY_2,   Button.QUEUE_NEXT);
  controls.assignButton(Slot.SLOT_SECONDARY_2, Button.REPEAT);
} catch (error) {
  // never prevent the receiver from starting because of the UI customization
  reportError(`Failed to assign UI buttons: ${error}`);
}

playerManager.setMessageInterceptor(
  cast.framework.messages.MessageType.MEDIA_STATUS, (status) => {
    // the queue of the receiver only consists of the stream, show the repeat / random mode of MPD instead
    // The player UI of touch displays takes the state of the shuffle / repeat buttons from the queue data.
    // A plain LOAD (as sent by mpdcast) creates no queue data, so provide it here.
    status.repeatMode = mpdRepeatMode;
    if (status.media || status.queueData) {
      if (!status.queueData) {
        status.queueData = new cast.framework.messages.QueueData();
      }
      status.queueData.repeatMode = mpdRepeatMode;
      status.queueData.shuffle    = mpdShuffle;
    }
    return sectionRelativeStatus(status);
});

/*
 * The UIs (touch UI and senders like the Google Home app or the Android media notification) show
 * the player time and the media duration of the media status. Senders ignore the section metadata.
 * So for songs and shows, report the position within the song / show and its duration instead of
 * the time within the endless stream. Shows (live stream) are reported as buffered stream:
 * the Google Home app ignores the time and duration of live streams.
 */
function sectionRelativeStatus(status) {
  if (!currentSection) {
    return status;
  }
  if (typeof status.currentTime === 'number') {
    status.currentTime = Math.max(0, status.currentTime - currentSection.start);
  }
  if (status.media) {
    // copy, to keep the media information of the player unchanged
    const media = Object.assign({}, status.media, {duration: currentSection.duration});
    if (!currentSection.seekable) {
      media.streamType = cast.framework.messages.StreamType.BUFFERED;
    }
    if (media.metadata) {
      // the reported time is already relative to the song / show
      media.metadata = Object.assign({}, media.metadata);
      delete media.metadata.sectionStartTimeInMedia;
      delete media.metadata.sectionDuration;
    }
    status.media = media;
  }
  return status;
}

/*
 * Configure the CastReceiverOptions.
 */
const castReceiverOptions = new cast.framework.CastReceiverOptions();
castReceiverOptions.customNamespaces = {
  [MPDCAST_NAMESPACE]: cast.framework.system.MessageType.JSON
};

/*
 * Set the player configuration.
 */
const playbackConfig = new cast.framework.PlaybackConfig();
playbackConfig.autoResumeDuration = 1;
castReceiverOptions.playbackConfig = playbackConfig;
castDebugLogger.info(LOG_RECEIVER_TAG,
  `autoResumeDuration set to: ${playbackConfig.autoResumeDuration}`);

/* 
 * Set the SupportedMediaCommands.
 */
castReceiverOptions.supportedCommands = BASE_COMMANDS;

context.start(castReceiverOptions);

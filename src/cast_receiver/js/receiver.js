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
    castDebugLogger.error(LOG_RECEIVER_TAG,
      'Error occured. Detailed Error Code: ' + event.detailedErrorCode);
		}
});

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
        playerManager.setMediaInformation(mediaInformation);
      }
    });
});


/*
 * MPD remote control.
 * The cast receiver only plays the MPD http stream, the actual playback is controlled by MPD.
 * Requests of the cast senders (eg Google Home app, Android media notification, touch display
 * or voice commands) are therefore forwarded to the mpdcast sender via a custom namespace:
 *   receiver -> sender: {type: 'COMMAND', command: 'next' | 'previous' | 'play' | 'pause' | 'stop'
 *                                                  | 'shuffle' | 'repeat',
 *                        shuffle: bool (optional), repeatMode: <RepeatMode>}
 * In return, the mpdcast sender informs us about the MPD state:
 *   sender -> receiver: {type: 'STATE', hasNext: bool, hasPrevious: bool, paused: bool,
 *                        shuffle: bool, repeatMode: <RepeatMode>}
 */
const MPDCAST_NAMESPACE = 'urn:x-cast:com.github.lamarqe.mpdcast';

const Command = cast.framework.messages.Command;
const BASE_COMMANDS =
  Command.ALL_BASIC_MEDIA |
  Command.STREAM_TRANSFER |
  Command.QUEUE_SHUFFLE |
  Command.QUEUE_REPEAT;

// repeat / random mode of MPD, reported in every media status (to the senders and the player UI)
let mpdRepeatMode = cast.framework.messages.RepeatMode.REPEAT_OFF;
let mpdShuffle    = false;

function applyMpdState(state) {
  let commands = BASE_COMMANDS;
  if (state.hasNext) {
    commands |= Command.QUEUE_NEXT;
  }
  if (state.hasPrevious) {
    commands |= Command.QUEUE_PREV;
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
  playerManager.setSupportedMediaCommands(commands, false);
  // include the media / queue data: the player UI takes the shuffle and repeat state from there
  playerManager.broadcastStatus(true);
}

function forwardCommand(command, parameters = {}) {
  castDebugLogger.info(LOG_RECEIVER_TAG, `Forwarding command: ${command}`);
  const message = Object.assign({type: 'COMMAND', command: command}, parameters);
  // no sender id: broadcast to all connected senders
  context.sendCustomMessage(MPDCAST_NAMESPACE, undefined, message);
}

context.addCustomMessageListener(MPDCAST_NAMESPACE, (event) => {
  if (event.data && event.data.type === 'STATE') {
    applyMpdState(event.data);
  }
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
  castDebugLogger.error(LOG_RECEIVER_TAG, `Failed to assign UI buttons: ${error}`);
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
    return status;
});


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

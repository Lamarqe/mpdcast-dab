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
 * Playlist navigation.
 * The cast receiver only plays the MPD http stream, the actual playlist is managed by MPD.
 * Next / previous requests of the cast senders (eg Google Home app, Android media notification,
 * touch display or voice commands) are therefore forwarded to the mpdcast sender via a custom
 * namespace. In return, the mpdcast sender informs us whether a next / previous song is available.
 */
const MPDCAST_NAMESPACE = 'urn:x-cast:com.github.lamarqe.mpdcast';

const BASE_COMMANDS =
  cast.framework.messages.Command.ALL_BASIC_MEDIA |
  cast.framework.messages.Command.STREAM_TRANSFER;

function setNavigationState(hasNext, hasPrevious) {
  let commands = BASE_COMMANDS;
  if (hasNext) {
    commands |= cast.framework.messages.Command.QUEUE_NEXT;
  }
  if (hasPrevious) {
    commands |= cast.framework.messages.Command.QUEUE_PREV;
  }
  playerManager.setSupportedMediaCommands(commands, true);
}

function forwardNavigation(direction) {
  castDebugLogger.info(LOG_RECEIVER_TAG, `Forwarding navigation request: ${direction}`);
  // no sender id: broadcast to all connected senders
  context.sendCustomMessage(MPDCAST_NAMESPACE, undefined, {type: 'NAVIGATE', direction: direction});
}

context.addCustomMessageListener(MPDCAST_NAMESPACE, (event) => {
  if (event.data && event.data.type === 'NAVIGATION_STATE') {
    setNavigationState(Boolean(event.data.hasNext), Boolean(event.data.hasPrevious));
  }
});

playerManager.setMessageInterceptor(
  cast.framework.messages.MessageType.QUEUE_UPDATE, (requestData) => {
    // Next / previous requests arrive as QUEUE_UPDATE with a jump. This includes the QUEUE_NEXT
    // and QUEUE_PREV messages: CAF converts them internally into a QUEUE_UPDATE.
    // (CAF does not allow interceptors for QUEUE_NEXT / QUEUE_PREV, setting one throws.)
    // All other queue updates (metadata changes) are processed as usual.
    if (typeof requestData.jump === 'number' && requestData.jump !== 0) {
      forwardNavigation(requestData.jump > 0 ? 'next' : 'previous');
      return null;
    }
    return requestData;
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

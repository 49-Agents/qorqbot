'use strict';
// Which web permissions the app's windows get. Electron grants every request when no handler is set; the app sets one
// so only the local dashboard gets permissions at all, and its microphone (voice input) but never the camera or screen.

function originOf(url) {
  try {
    return new URL(url).origin;
  } catch (_) {
    return null;
  }
}

/** A media request asks for the microphone alone: getUserMedia({audio: true}). */
function audioOnly(mediaTypes) {
  return Array.isArray(mediaTypes) && mediaTypes.length > 0 && mediaTypes.every((type) => type === 'audio');
}

/** setPermissionRequestHandler's answer: DASHBOARD is the local server's origin, or null before it runs. */
function allowRequest(permission, details, dashboard) {
  const origin = originOf((details && details.requestingUrl) || '');
  if (!dashboard || origin !== dashboard) return false;
  if (permission === 'media') return audioOnly(details.mediaTypes);
  return true;
}

/** setPermissionCheckHandler's answer for the same rule; a media check names one mediaType. */
function allowCheck(permission, requestingOrigin, details, dashboard) {
  const origin = originOf(requestingOrigin || (details && details.requestingUrl) || '');
  if (!dashboard || origin !== dashboard) return false;
  if (permission === 'media') return Boolean(details) && details.mediaType === 'audio';
  return true;
}

/** Installs both handlers on SESSION; DASHBOARD() returns the current dashboard origin. */
function installPermissionHandlers(session, dashboard) {
  session.setPermissionRequestHandler((_contents, permission, callback, details) => {
    callback(allowRequest(permission, details, dashboard()));
  });
  session.setPermissionCheckHandler((_contents, permission, requestingOrigin, details) => (
    allowCheck(permission, requestingOrigin, details, dashboard())
  ));
}

module.exports = { allowRequest, allowCheck, installPermissionHandlers };

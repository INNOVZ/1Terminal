import {
  SNAPSHOT_EVENT_NAME,
  createNotificationRuntime,
  type CandidateSnapshotEventDetail,
  type NotificationEndpoint,
  type NotificationRuntime,
} from "./candidateNotifications";
import { pbuEpisodeHref } from "./pbuEpisode";
import { screenerPublication } from "./screenerPublication";

let browserRuntime: NotificationRuntime | null = null;

function readBrowserStorage(): Storage | null {
  if (typeof window === "undefined") return null;
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

/** Emit a live candidate snapshot from page polls (`/`, `/watchlist`) into the cross-tab runtime. */
export function emitCandidateSnapshot(
  endpoint: NotificationEndpoint,
  payload: unknown,
  requestStartedAtMs: number,
): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(
    new CustomEvent<CandidateSnapshotEventDetail>(SNAPSHOT_EVENT_NAME, {
      detail: {
        endpoint,
        payload,
        requestStartedAtMs,
      },
    }),
  );
}

/** Return the browser singleton notification runtime bound to browser APIs and domain helpers. */
export function getBrowserNotificationRuntime(): NotificationRuntime {
  if (typeof window === "undefined") {
    return createNotificationRuntime({
      storage: null,
      locks: null,
      fetchImpl: null,
      NotificationCtor: null,
      broadcastChannel: null,
      windowRef: null,
      documentRef: null,
      resolvePublication: screenerPublication,
      buildPbuEpisodeHref: pbuEpisodeHref,
    });
  }

  if (!browserRuntime) {
    browserRuntime = createNotificationRuntime({
      storage: readBrowserStorage(),
      locks: typeof navigator !== "undefined" ? (navigator.locks ?? null) : null,
      fetchImpl: typeof window.fetch === "function" ? window.fetch.bind(window) : null,
      NotificationCtor: "Notification" in window ? window.Notification : null,
      BroadcastChannelCtor:
        typeof window.BroadcastChannel === "function" ? window.BroadcastChannel : null,
      windowRef: window,
      documentRef: typeof document !== "undefined" ? document : null,
      resolvePublication: screenerPublication,
      buildPbuEpisodeHref: pbuEpisodeHref,
    });
  }

  return browserRuntime;
}

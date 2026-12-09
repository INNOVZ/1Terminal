"use client";

import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { useRouter } from "next/navigation";
import { Bell, BellOff, BellRing } from "lucide-react";
import {
  DEFAULT_NOTIFICATION_PREFS,
  type NotificationEndpoint,
  type NotificationEventType,
  type NotificationPrefs,
  type NotificationRuntimeSnapshot,
  type NotificationSupportReason,
  type NotificationSupportStatus,
} from "../lib/candidateNotifications";
import { getBrowserNotificationRuntime } from "../lib/candidateNotificationRuntime";

interface ClientNotificationSnapshot extends NotificationRuntimeSnapshot {
  hydrated: boolean;
}

type BellVisualTone =
  | "ssr"
  | "active"
  | "ready"
  | "paused"
  | "denied"
  | "unsupported";

interface BellVisualState {
  tone: BellVisualTone;
  dotColor: string;
  dotGlow: string;
  tooltip: string;
  badgeText: string;
  badgeColor: string;
  badgeBg: string;
  badgeBorder: string;
}

interface InlineFeedback {
  kind: "success" | "error";
  message: string;
}

const SERVER_SNAPSHOT: ClientNotificationSnapshot = {
  hydrated: false,
  prefs: DEFAULT_NOTIFICATION_PREFS,
  support: {
    supported: false,
    permission: "unsupported",
  },
};

let cachedClientKey = "";
let cachedClientSnapshot: ClientNotificationSnapshot = SERVER_SNAPSHOT;

function getClientNotificationSnapshot(): ClientNotificationSnapshot {
  if (typeof window === "undefined") {
    return SERVER_SNAPSHOT;
  }
  const runtime = getBrowserNotificationRuntime();
  const prefs = runtime.getPrefs();
  const support = runtime.getSupport();
  const nextKey = JSON.stringify({ prefs, support });
  if (nextKey !== cachedClientKey || !cachedClientSnapshot.hydrated) {
    cachedClientKey = nextKey;
    cachedClientSnapshot = {
      hydrated: true,
      prefs,
      support,
    };
  }
  return cachedClientSnapshot;
}

function getServerNotificationSnapshot(): ClientNotificationSnapshot {
  return SERVER_SNAPSHOT;
}

function subscribeNotificationSnapshot(onStoreChange: () => void): () => void {
  const runtime = getBrowserNotificationRuntime();
  return runtime.subscribe(() => {
    onStoreChange();
  });
}

const LIST_OPTIONS: ReadonlyArray<{
  key: NotificationEndpoint;
  label: string;
  detail: string;
}> = [
  { key: "radar", label: "5/5 Live Radar", detail: "Screener entries & exits" },
  {
    key: "watchlist",
    label: "48h Auto-Watchlist",
    detail: "48h episode additions & exits",
  },
  {
    key: "pbu",
    label: "PBU Shadow Shorts",
    detail: "Staged watches & active shorts",
  },
];

const EVENT_OPTIONS: ReadonlyArray<{
  key: NotificationEventType;
  label: string;
}> = [
  { key: "added", label: "Candidate Added" },
  { key: "removed", label: "Candidate Removed" },
];

function deriveBellVisualState(
  snapshot: ClientNotificationSnapshot,
): BellVisualState {
  if (!snapshot.hydrated) {
    return {
      tone: "ssr",
      dotColor: "rgba(255, 255, 255, 0.3)",
      dotGlow: "none",
      tooltip: "Browser Notifications",
      badgeText: "Loading",
      badgeColor: "rgba(255, 255, 255, 0.6)",
      badgeBg: "rgba(255, 255, 255, 0.06)",
      badgeBorder: "rgba(255, 255, 255, 0.14)",
    };
  }

  const { support, prefs } = snapshot;

  if (!support.supported) {
    return {
      tone: "unsupported",
      dotColor: "rgba(255, 255, 255, 0.3)",
      dotGlow: "none",
      tooltip: "Alerts Unavailable",
      badgeText: "Unavailable",
      badgeColor: "rgba(255, 255, 255, 0.65)",
      badgeBg: "rgba(255, 255, 255, 0.06)",
      badgeBorder: "rgba(255, 255, 255, 0.14)",
    };
  }

  if (support.permission === "denied") {
    return {
      tone: "denied",
      dotColor: "#f87171",
      dotGlow: "0 0 6px rgba(248, 113, 113, 0.7)",
      tooltip: "Alerts Blocked",
      badgeText: "Blocked",
      badgeColor: "#f87171",
      badgeBg: "rgba(239, 68, 68, 0.12)",
      badgeBorder: "rgba(239, 68, 68, 0.32)",
    };
  }

  if (support.permission === "granted" && prefs.enabled) {
    return {
      tone: "active",
      dotColor: "#10b981",
      dotGlow: "0 0 6px rgba(16, 185, 129, 0.8)",
      tooltip: "Browser Alerts Active",
      badgeText: "Active",
      badgeColor: "#10b981",
      badgeBg: "rgba(16, 185, 129, 0.14)",
      badgeBorder: "rgba(16, 185, 129, 0.35)",
    };
  }

  if (support.permission === "granted") {
    return {
      tone: "paused",
      dotColor: "#f49d0d",
      dotGlow: "0 0 6px rgba(244, 157, 13, 0.75)",
      tooltip: "Browser Alerts Paused",
      badgeText: "Paused",
      badgeColor: "#f49d0d",
      badgeBg: "rgba(244, 157, 13, 0.14)",
      badgeBorder: "rgba(244, 157, 13, 0.35)",
    };
  }

  return {
    tone: "ready",
    dotColor: "#f49d0d",
    dotGlow: "0 0 6px rgba(244, 157, 13, 0.75)",
    tooltip: "Enable Browser Alerts",
    badgeText: "Off",
    badgeColor: "#f49d0d",
    badgeBg: "rgba(244, 157, 13, 0.14)",
    badgeBorder: "rgba(244, 157, 13, 0.35)",
  };
}

function formatUnsupportedReason(reason?: NotificationSupportReason): string {
  switch (reason) {
    case "insecure_context":
      return "Current page is not running in a secure context (HTTPS or localhost required).";
    case "no_notification_api":
      return "This browser does not expose the Web Notifications API.";
    case "no_web_locks":
      return "This browser does not support the Web Locks API.";
    case "constructor_unsupported":
      return "Direct Notification construction is blocked in this browser.";
    default:
      return "A desktop browser with secure context, Notifications, and Web Locks is required.";
  }
}

function UnsupportedView({ support }: { support: NotificationSupportStatus }) {
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: "8px",
        padding: "10px",
        borderRadius: "10px",
        background: "rgba(255, 255, 255, 0.03)",
        border: "1px solid var(--border-subtle)",
      }}
    >
      <div
        style={{
          fontSize: "12px",
          fontWeight: 700,
          color: "var(--text-primary)",
        }}
      >
        Desktop Browser Required
      </div>
      <div
        style={{
          fontSize: "11px",
          color: "var(--text-secondary)",
          lineHeight: 1.45,
        }}
      >
        Browser notifications require a desktop browser in a secure context
        (HTTPS or localhost) with Notifications and Web Locks enabled. Mobile
        browsers are unsupported.
      </div>
      <div
        style={{
          fontSize: "10.5px",
          color: "var(--text-muted)",
          lineHeight: 1.4,
        }}
      >
        {formatUnsupportedReason(support.reason)}
      </div>
    </div>
  );
}

function DefaultPermissionView({
  isEnabling,
  onEnableClick,
}: {
  isEnabling: boolean;
  onEnableClick: () => void;
}) {
  return (
    <>
      <div
        style={{
          fontSize: "11.5px",
          color: "var(--text-secondary)",
          lineHeight: 1.45,
        }}
      >
        Receive desktop notifications when setups are added to or removed from
        Live Radar, 48h Auto-Watchlist, or PBU Shadow Shorts.
      </div>
      <button
        type="button"
        onClick={onEnableClick}
        disabled={isEnabling}
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          gap: "7px",
          width: "100%",
          padding: "9px 12px",
          borderRadius: "8px",
          background: "#f49d0d",
          border: "none",
          color: "#07090e",
          fontSize: "12px",
          fontWeight: 800,
          cursor: isEnabling ? "wait" : "pointer",
          opacity: isEnabling ? 0.75 : 1,
        }}
      >
        <BellRing size={14} />
        {isEnabling ? "Requesting Permission..." : "Enable Browser Notifications"}
      </button>
    </>
  );
}

function DeniedPermissionView() {
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: "6px",
        padding: "10px",
        borderRadius: "10px",
        background: "rgba(239, 68, 68, 0.08)",
        border: "1px solid rgba(239, 68, 68, 0.28)",
      }}
    >
      <div
        style={{
          fontSize: "12px",
          fontWeight: 700,
          color: "#f87171",
        }}
      >
        Notifications Blocked in Browser
      </div>
      <div
        style={{
          fontSize: "11px",
          color: "var(--text-secondary)",
          lineHeight: 1.45,
        }}
      >
        To re-enable alerts: click the lock/tune icon in the address bar →
        Notifications → Allow, then return to this tab.
      </div>
    </div>
  );
}

function GrantedControlsView({
  prefs,
  isSendingTest,
  onMasterToggle,
  onListChange,
  onEventChange,
  onSendTestAlert,
}: {
  prefs: NotificationPrefs;
  isSendingTest: boolean;
  onMasterToggle: () => void;
  onListChange: (list: NotificationEndpoint, checked: boolean) => void;
  onEventChange: (eventType: NotificationEventType, checked: boolean) => void;
  onSendTestAlert: () => void;
}) {
  return (
    <>
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          padding: "8px 10px",
          borderRadius: "9px",
          background: prefs.enabled
            ? "rgba(16, 185, 129, 0.08)"
            : "rgba(255, 255, 255, 0.03)",
          border: prefs.enabled
            ? "1px solid rgba(16, 185, 129, 0.28)"
            : "1px solid var(--border-subtle)",
        }}
      >
        <div>
          <div
            style={{
              fontSize: "12px",
              fontWeight: 700,
              color: "var(--text-primary)",
            }}
          >
            Browser Alerts
          </div>
          <div
            style={{
              fontSize: "10.5px",
              color: prefs.enabled ? "#10b981" : "var(--text-muted)",
              fontWeight: 600,
            }}
          >
            {prefs.enabled ? "On" : "Off"}
          </div>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={prefs.enabled}
          aria-label="Browser Alerts"
          onClick={onMasterToggle}
          style={{
            position: "relative",
            width: "40px",
            height: "22px",
            borderRadius: "999px",
            border: "1px solid rgba(255, 255, 255, 0.16)",
            background: prefs.enabled ? "#10b981" : "rgba(255, 255, 255, 0.14)",
            cursor: "pointer",
            transition: "background 0.15s ease",
            padding: 0,
            flexShrink: 0,
          }}
        >
          <span
            aria-hidden="true"
            style={{
              position: "absolute",
              top: "2px",
              left: prefs.enabled ? "20px" : "2px",
              width: "16px",
              height: "16px",
              borderRadius: "50%",
              background: "#ffffff",
              transition: "left 0.15s ease",
            }}
          />
        </button>
      </div>

      <div
        style={{
          display: "flex",
          flexDirection: "column",
          gap: "6px",
          opacity: prefs.enabled ? 1 : 0.72,
        }}
      >
        <div
          style={{
            fontSize: "10px",
            fontWeight: 800,
            letterSpacing: "0.06em",
            textTransform: "uppercase",
            color: "var(--text-muted)",
          }}
        >
          Lists
        </div>
        {LIST_OPTIONS.map((item) => (
          <label
            key={item.key}
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: "8px",
              padding: "6px 8px",
              borderRadius: "8px",
              background: "rgba(255, 255, 255, 0.03)",
              border: "1px solid var(--border-subtle)",
              cursor: "pointer",
            }}
          >
            <div style={{ minWidth: 0 }}>
              <div
                style={{
                  fontSize: "11.5px",
                  fontWeight: 700,
                  color: "var(--text-primary)",
                }}
              >
                {item.label}
              </div>
              <div
                style={{
                  fontSize: "10px",
                  color: "var(--text-muted)",
                }}
              >
                {item.detail}
              </div>
            </div>
            <input
              type="checkbox"
              checked={prefs.lists[item.key]}
              onChange={(e) => onListChange(item.key, e.target.checked)}
              style={{
                width: "15px",
                height: "15px",
                accentColor: "#f49d0d",
                cursor: "pointer",
                flexShrink: 0,
              }}
            />
          </label>
        ))}
      </div>

      <div
        style={{
          display: "flex",
          flexDirection: "column",
          gap: "6px",
          opacity: prefs.enabled ? 1 : 0.72,
        }}
      >
        <div
          style={{
            fontSize: "10px",
            fontWeight: 800,
            letterSpacing: "0.06em",
            textTransform: "uppercase",
            color: "var(--text-muted)",
          }}
        >
          Events
        </div>
        <div
          style={{
            display: "grid",
            gridTemplateColumns: "1fr 1fr",
            gap: "6px",
          }}
        >
          {EVENT_OPTIONS.map((item) => (
            <label
              key={item.key}
              style={{
                display: "flex",
                alignItems: "center",
                gap: "6px",
                padding: "6px 8px",
                borderRadius: "8px",
                background: "rgba(255, 255, 255, 0.03)",
                border: "1px solid var(--border-subtle)",
                cursor: "pointer",
                fontSize: "11px",
                fontWeight: 600,
                color: "var(--text-primary)",
              }}
            >
              <input
                type="checkbox"
                checked={prefs.events[item.key]}
                onChange={(e) => onEventChange(item.key, e.target.checked)}
                style={{
                  width: "14px",
                  height: "14px",
                  accentColor: "#f49d0d",
                  cursor: "pointer",
                  flexShrink: 0,
                }}
              />
              <span>{item.label}</span>
            </label>
          ))}
        </div>
      </div>

      <button
        type="button"
        onClick={onSendTestAlert}
        disabled={isSendingTest}
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          gap: "6px",
          width: "100%",
          padding: "8px 12px",
          borderRadius: "8px",
          background: "rgba(244, 157, 13, 0.12)",
          border: "1px solid rgba(244, 157, 13, 0.3)",
          color: "#f49d0d",
          fontSize: "12px",
          fontWeight: 700,
          cursor: isSendingTest ? "wait" : "pointer",
          opacity: isSendingTest ? 0.75 : 1,
        }}
      >
        <BellRing size={13} />
        {isSendingTest ? "Sending Test Alert..." : "Send Test Alert"}
      </button>
    </>
  );
}

/** Dock button and popover controller for cross-tab desktop browser notifications. */
export default function NotificationBellControl() {
  const router = useRouter();
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [popoverOpen, setPopoverOpen] = useState(false);
  const [isEnabling, setIsEnabling] = useState(false);
  const [isSendingTest, setIsSendingTest] = useState(false);
  const [feedback, setFeedback] = useState<InlineFeedback | null>(null);

  const snapshot = useSyncExternalStore(
    subscribeNotificationSnapshot,
    getClientNotificationSnapshot,
    getServerNotificationSnapshot,
  );

  useEffect(() => {
    const runtime = getBrowserNotificationRuntime();
    return runtime.start((href) => router.push(href));
  }, [router]);

  useEffect(() => {
    const handleAuthModalOpen = () => setPopoverOpen(false);
    window.addEventListener("atlas:supabase-auth-required", handleAuthModalOpen);
    return () => {
      window.removeEventListener(
        "atlas:supabase-auth-required",
        handleAuthModalOpen,
      );
    };
  }, []);

  useEffect(() => {
    if (!popoverOpen) return;
    const closeIfOutside = (target: EventTarget | null) => {
      if (containerRef.current && !containerRef.current.contains(target as Node)) {
        setPopoverOpen(false);
      }
    };
    const handleOutsideMouseDown = (e: MouseEvent) => closeIfOutside(e.target);
    const handleOutsideClick = (e: MouseEvent) => closeIfOutside(e.target);
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setPopoverOpen(false);
      }
    };
    document.addEventListener("mousedown", handleOutsideMouseDown);
    document.addEventListener("click", handleOutsideClick);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("mousedown", handleOutsideMouseDown);
      document.removeEventListener("click", handleOutsideClick);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [popoverOpen]);

  const visual = deriveBellVisualState(snapshot);
  const { hydrated, prefs, support } = snapshot;

  const handleTogglePopover = () => {
    setFeedback(null);
    setPopoverOpen((prev) => !prev);
  };

  const handleEnableClick = () => {
    if (isEnabling) return;
    const runtime = getBrowserNotificationRuntime();
    // Call enableWithPermission() directly inside the click gesture before awaiting any lock.
    const request = runtime.enableWithPermission();
    setFeedback(null);
    setIsEnabling(true);
    void request
      .then((res) => {
        if (!res.ok) {
          if (res.permission === "default") {
            setFeedback({
              kind: "error",
              message:
                "Permission prompt was dismissed. Click Enable again to allow alerts.",
            });
          } else if (res.support.reason === "constructor_unsupported") {
            setFeedback({
              kind: "error",
              message: "Your browser blocked creating desktop notifications.",
            });
          }
        }
      })
      .catch(() => {
        setFeedback({
          kind: "error",
          message: "Could not request browser notification permission.",
        });
      })
      .finally(() => {
        setIsEnabling(false);
      });
  };

  const handleMasterToggle = () => {
    setFeedback(null);
    const runtime = getBrowserNotificationRuntime();
    void runtime.setMasterEnabled(!prefs.enabled);
  };

  const handleListChange = (list: NotificationEndpoint, checked: boolean) => {
    const runtime = getBrowserNotificationRuntime();
    void runtime.setListEnabled(list, checked);
  };

  const handleEventChange = (
    eventType: NotificationEventType,
    checked: boolean,
  ) => {
    const runtime = getBrowserNotificationRuntime();
    void runtime.setEventEnabled(eventType, checked);
  };

  const handleSendTestAlert = async () => {
    if (isSendingTest) return;
    setIsSendingTest(true);
    setFeedback(null);
    const runtime = getBrowserNotificationRuntime();
    try {
      const res = await runtime.sendTestAlert();
      if (res.ok) {
        setFeedback({
          kind: "success",
          message: "Test alert dispatched to your desktop.",
        });
      } else {
        setFeedback({
          kind: "error",
          message:
            res.reason === "constructor_unsupported"
              ? "Browser blocked creating the notification."
              : res.reason === "permission_not_granted"
                ? "Notification permission is not granted."
                : "Browser blocked or failed to display the test alert.",
        });
      }
    } catch {
      setFeedback({
        kind: "error",
        message: "Browser blocked or failed to display the test alert.",
      });
    } finally {
      setIsSendingTest(false);
    }
  };

  const renderBellIcon = () => {
    if (visual.tone === "active") {
      return <BellRing size={18} strokeWidth={1.75} />;
    }
    if (visual.tone === "denied" || visual.tone === "unsupported") {
      return <BellOff size={18} strokeWidth={1.75} />;
    }
    return <Bell size={18} strokeWidth={1.75} />;
  };

  const buttonBorderColor =
    visual.tone === "active"
      ? "rgba(16, 185, 129, 0.4)"
      : popoverOpen
        ? "rgba(244, 157, 13, 0.4)"
        : undefined;

  const buttonBackground =
    visual.tone === "active"
      ? "rgba(16, 185, 129, 0.12)"
      : popoverOpen
        ? "rgba(244, 157, 13, 0.12)"
        : undefined;

  const buttonColor =
    visual.tone === "active"
      ? "var(--accent-emerald)"
      : popoverOpen
        ? "#f49d0d"
        : visual.tone === "denied"
          ? "#f87171"
          : visual.tone === "unsupported"
            ? "var(--text-muted)"
            : undefined;

  return (
    <div ref={containerRef} style={{ position: "relative" }}>
      <button
        type="button"
        id="dock-notifications"
        aria-label="Browser Notifications"
        aria-expanded={popoverOpen}
        aria-haspopup="dialog"
        onClick={handleTogglePopover}
        className={`dock-item ${popoverOpen || visual.tone === "active" ? "active" : ""}`}
        style={{
          borderColor: buttonBorderColor,
          background: buttonBackground,
          color: buttonColor,
        }}
      >
        {renderBellIcon()}
        <span
          aria-hidden="true"
          style={{
            position: "absolute",
            top: "8px",
            right: "8px",
            width: "7px",
            height: "7px",
            borderRadius: "50%",
            background: visual.dotColor,
            boxShadow: visual.dotGlow,
          }}
        />
        {!popoverOpen && <span className="dock-tooltip">{visual.tooltip}</span>}
      </button>

      {popoverOpen && hydrated && (
        <div
          role="dialog"
          aria-label="Browser Notification Settings"
          className="glass-panel"
          style={{
            position: "absolute",
            bottom: "68px",
            right: "-60px",
            width: "min(296px, calc(100vw - 24px))",
            padding: "14px",
            background: "rgba(11, 15, 25, 0.97)",
            border: "1px solid var(--border-medium)",
            borderRadius: "14px",
            boxShadow: "0 16px 40px rgba(0, 0, 0, 0.65)",
            display: "flex",
            flexDirection: "column",
            gap: "10px",
            zIndex: 10001,
          }}
        >
          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: "8px",
              paddingBottom: "8px",
              borderBottom: "1px solid var(--border-subtle)",
            }}
          >
            <div style={{ display: "flex", alignItems: "center", gap: "7px" }}>
              <Bell size={14} color={visual.badgeColor} />
              <span
                style={{
                  fontSize: "13px",
                  fontWeight: 800,
                  color: "var(--text-primary)",
                }}
              >
                Browser Alerts
              </span>
            </div>
            <span
              style={{
                fontSize: "10.5px",
                fontWeight: 700,
                fontFamily: "var(--font-mono)",
                padding: "2px 7px",
                borderRadius: "999px",
                color: visual.badgeColor,
                background: visual.badgeBg,
                border: `1px solid ${visual.badgeBorder}`,
              }}
            >
              {visual.badgeText}
            </span>
          </div>

          {!support.supported ? (
            <UnsupportedView support={support} />
          ) : support.permission === "default" ? (
            <DefaultPermissionView
              isEnabling={isEnabling}
              onEnableClick={handleEnableClick}
            />
          ) : support.permission === "denied" ? (
            <DeniedPermissionView />
          ) : (
            <GrantedControlsView
              prefs={prefs}
              isSendingTest={isSendingTest}
              onMasterToggle={handleMasterToggle}
              onListChange={handleListChange}
              onEventChange={handleEventChange}
              onSendTestAlert={handleSendTestAlert}
            />
          )}

          {feedback && (
            <div
              role="status"
              aria-live="polite"
              style={{
                fontSize: "11px",
                lineHeight: 1.4,
                padding: "7px 9px",
                borderRadius: "8px",
                color: feedback.kind === "success" ? "#10b981" : "#f87171",
                background:
                  feedback.kind === "success"
                    ? "rgba(16, 185, 129, 0.1)"
                    : "rgba(239, 68, 68, 0.1)",
                border:
                  feedback.kind === "success"
                    ? "1px solid rgba(16, 185, 129, 0.3)"
                    : "1px solid rgba(239, 68, 68, 0.3)",
              }}
            >
              {feedback.message}
            </div>
          )}

          <div
            style={{
              fontSize: "10.5px",
              color: "var(--text-muted)",
              lineHeight: 1.35,
              borderTop: "1px solid var(--border-subtle)",
              paddingTop: "8px",
            }}
          >
            Best-effort alerts while this desktop browser tab stays open.
          </div>
        </div>
      )}
    </div>
  );
}

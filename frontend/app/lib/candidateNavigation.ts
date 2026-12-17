/**
 * Pure keyboard navigation helpers for the main `/` CandidateSidebar.
 *
 * Intentionally contains zero relative imports so Node native TS tests and Next.js
 * both execute this module directly.
 */

export type CandidateArrowDirection = "ArrowDown" | "ArrowUp";

export interface CandidateKeyEventLike {
  key: string;
  altKey?: boolean;
  ctrlKey?: boolean;
  metaKey?: boolean;
  shiftKey?: boolean;
  defaultPrevented?: boolean;
  targetTagName?: string | null;
  targetIsContentEditable?: boolean;
  isSidebarSearchInput?: boolean;
  hasOpenModal?: boolean;
}

export function oppNavId(symbol: string): string {
  return `opp:${symbol.toUpperCase()}`;
}

export function st2NavId(episodeId: string): string {
  return `st2:${episodeId}`;
}

export function watchlistNavId(episodeId: string): string {
  return `watchlist:${episodeId}`;
}

export function pbuActiveNavId(episodeId: string): string {
  return `pbu-active:${episodeId}`;
}

export function pbuStagedNavId(symbol: string): string {
  return `pbu-staged:${symbol.toUpperCase()}`;
}

export function universeNavId(symbol: string): string {
  return `universe:${symbol.toUpperCase()}`;
}

/**
 * Determine whether a keydown event should step the sidebar candidate selection.
 * Ignores modifier combos, open modal dialogs, and text-editing fields except
 * the sidebar's own single-line search input.
 */
export function shouldHandleCandidateArrowKey(
  event: CandidateKeyEventLike,
): CandidateArrowDirection | null {
  if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return null;
  if (
    event.defaultPrevented ||
    event.altKey ||
    event.ctrlKey ||
    event.metaKey ||
    event.shiftKey ||
    event.hasOpenModal
  ) {
    return null;
  }
  if (event.targetIsContentEditable) return null;

  const tag = (event.targetTagName || "").toUpperCase();
  if (tag === "TEXTAREA" || tag === "SELECT") return null;
  if (tag === "INPUT" && !event.isSidebarSearchInput) return null;

  return event.key;
}

/**
 * Compute the next clamped candidate index for ArrowDown / ArrowUp navigation.
 * Returns null when the list is empty or already at the requested boundary.
 */
export function resolveNextCandidateIndex(
  currentIndex: number,
  total: number,
  direction: CandidateArrowDirection,
): number | null {
  if (total <= 0) return null;
  if (currentIndex < 0 || currentIndex >= total) {
    return direction === "ArrowDown" ? 0 : total - 1;
  }
  const nextIndex =
    direction === "ArrowDown"
      ? Math.min(total - 1, currentIndex + 1)
      : Math.max(0, currentIndex - 1);
  return nextIndex === currentIndex ? null : nextIndex;
}


/** URL-authoritative `/watchlist` workspace tab helpers. */
export type WatchlistTab = "auto" | "st2" | "shadow" | "personal";

/** Parse URL `?tab=` parameter into a canonical WatchlistTab. */
export function parseWatchlistTab(raw: string | null | undefined): WatchlistTab {
  if (raw === "st2") return "st2";
  if (raw === "shadow") return "shadow";
  if (raw === "personal") return "personal";
  return "auto";
}

/** Build the authoritative `/watchlist` route URL for a given WatchlistTab. */
export function watchlistTabHref(tab: WatchlistTab): string {
  if (tab === "st2") return "/watchlist?tab=st2";
  if (tab === "shadow") return "/watchlist?tab=shadow";
  if (tab === "personal") return "/watchlist?tab=personal";
  return "/watchlist";
}


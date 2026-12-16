import { NextRequest, NextResponse } from "next/server";
import { proxyToBackend } from "../_lib/backendProxy";

// Public reads also pass the shared transport boundary; never use a blanket external rewrite.
const PUBLIC_READ_PATHS = new Set([
  "macro", "macro/overextension", "watchlist/audit", "watchlist/auto",
  "screener/short-watch", "screener/pbu-watch", "screener/st2-momentum",
  "screener/cron/status", "screener/universe",
]);

export async function GET(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> },
) {
  const { path } = await context.params;
  const joined = path.join("/");
  const isChart = path.length === 2 && path[0] === "chart" && /^[\p{L}\p{N}_]+$/u.test(path[1]);
  const isInsight = path.length === 2 && path[0] === "insights" && /^[A-Za-z0-9_]{2,20}$/.test(path[1]);
  if (!isChart && !isInsight && !PUBLIC_READ_PATHS.has(joined)) {
    return NextResponse.json({ detail: "Not found" }, { status: 404 });
  }
  return proxyToBackend(request, `/api/${path.map(encodeURIComponent).join("/")}`);
}

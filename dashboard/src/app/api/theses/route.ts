import { NextResponse } from "next/server";
import { getExperimentFromRequest, queryAll } from "@/lib/db";
import type { PositionThesis, UpcomingEvent } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  try {
    const exp = getExperimentFromRequest(request);
    const theses = queryAll<PositionThesis>(
      `SELECT * FROM position_theses WHERE status = 'ACTIVE' ORDER BY updated_at DESC`,
      [],
      exp
    );
    const today = new Date().toISOString().split("T")[0];
    const events = queryAll<UpcomingEvent>(
      `SELECT symbol, event_type, event_date, details, source
       FROM upcoming_events
       WHERE event_date >= ?
       ORDER BY event_date ASC LIMIT 50`,
      [today],
      exp
    );
    return NextResponse.json({ theses, upcoming_events: events });
  } catch {
    return NextResponse.json({ theses: [], upcoming_events: [] });
  }
}

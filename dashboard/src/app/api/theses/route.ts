import { NextResponse } from "next/server";
import { queryAll } from "@/lib/db";
import type { PositionThesis, UpcomingEvent } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function GET() {
  try {
    const theses = queryAll<PositionThesis>(
      `SELECT * FROM position_theses WHERE status = 'ACTIVE' ORDER BY updated_at DESC`
    );
    const today = new Date().toISOString().split("T")[0];
    const events = queryAll<UpcomingEvent>(
      `SELECT symbol, event_type, event_date, details, source
       FROM upcoming_events
       WHERE event_date >= ?
       ORDER BY event_date ASC LIMIT 50`,
      [today]
    );
    return NextResponse.json({ theses, upcoming_events: events });
  } catch {
    return NextResponse.json({ theses: [], upcoming_events: [] });
  }
}

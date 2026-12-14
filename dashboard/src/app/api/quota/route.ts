import { NextResponse } from "next/server";
import { getExperimentFromRequest, queryAll, queryOne } from "@/lib/db";
import type { QuotaSnapshot } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  try {
    const exp = getExperimentFromRequest(request);
    const latest = queryOne<QuotaSnapshot>(
      `SELECT timestamp, group_name, five_hour_pct, weekly_pct,
              reset_time_5h, reset_time_weekly, alert_level
       FROM quota_snapshots
       ORDER BY timestamp DESC LIMIT 1`,
      [],
      exp
    );
    const history = queryAll<QuotaSnapshot>(
      `SELECT timestamp, group_name, five_hour_pct, weekly_pct,
              reset_time_5h, reset_time_weekly, alert_level
       FROM quota_snapshots
       ORDER BY timestamp DESC LIMIT 20`,
      [],
      exp
    );
    return NextResponse.json({ latest: latest ?? null, history });
  } catch {
    // Gracefully support pre-v2 DBs without quota_snapshots
    return NextResponse.json({ latest: null, history: [] });
  }
}

import { NextResponse } from "next/server";
import { queryAll, queryOne } from "@/lib/db";
import type { QuotaSnapshot } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function GET() {
  try {
    const latest = queryOne<QuotaSnapshot>(
      `SELECT timestamp, group_name, five_hour_pct, weekly_pct,
              reset_time_5h, reset_time_weekly, alert_level
       FROM quota_snapshots
       ORDER BY timestamp DESC LIMIT 1`
    );
    const history = queryAll<QuotaSnapshot>(
      `SELECT timestamp, group_name, five_hour_pct, weekly_pct,
              reset_time_5h, reset_time_weekly, alert_level
       FROM quota_snapshots
       ORDER BY timestamp DESC LIMIT 20`
    );
    return NextResponse.json({ latest: latest ?? null, history });
  } catch {
    // Gracefully support pre-v2 DBs without quota_snapshots
    return NextResponse.json({ latest: null, history: [] });
  }
}

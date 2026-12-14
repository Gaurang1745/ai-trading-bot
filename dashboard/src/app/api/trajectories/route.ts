import { NextResponse } from "next/server";
import fs from "fs";
import path from "path";
import { getExperimentConfig, getExperimentFromRequest } from "@/lib/db";

export const dynamic = "force-dynamic";

const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

function isSafeName(s: string): boolean {
  return !s.includes("..") && !s.includes("/") && !s.includes("\\") && !s.includes("\0");
}

/**
 * GET /api/trajectories                     -> list dates with trajectories/
 * GET /api/trajectories?date=YYYY-MM-DD     -> list trajectory files + summary metadata
 * GET /api/trajectories?date=...&file=...   -> return full trajectory JSON (steps, tool calls, usage)
 */
export async function GET(request: Request) {
  try {
    const LOG_ROOT = getExperimentConfig(getExperimentFromRequest(request)).logRoot;
    const { searchParams } = new URL(request.url);
    const date = searchParams.get("date");
    const file = searchParams.get("file");

    if (!fs.existsSync(LOG_ROOT)) return NextResponse.json([]);

    if (!date) {
      const dates = fs
        .readdirSync(LOG_ROOT)
        .filter((d) => DATE_RE.test(d))
        .filter((d) => fs.existsSync(path.join(LOG_ROOT, d, "trajectories")))
        .sort()
        .reverse();
      return NextResponse.json(dates);
    }

    if (!DATE_RE.test(date)) {
      return NextResponse.json({ error: "invalid date" }, { status: 400 });
    }
    if (file && !isSafeName(file)) {
      return NextResponse.json({ error: "invalid file" }, { status: 400 });
    }

    const trajDir = path.join(LOG_ROOT, date, "trajectories");
    if (!fs.existsSync(trajDir)) return NextResponse.json([]);

    if (!file) {
      const files = fs
        .readdirSync(trajDir)
        .filter((f) => f.endsWith(".json"))
        .sort()
        .reverse();

      const summaries = files.map((f) => {
        try {
          const parsed = JSON.parse(fs.readFileSync(path.join(trajDir, f), "utf-8"));
          return {
            file: f,
            agent_name: parsed.agent_name ?? "unknown",
            model: parsed.model ?? "",
            trigger_reason: parsed.trigger_reason ?? "",
            started_at: parsed.started_at ?? "",
            duration_seconds: parsed.duration_seconds ?? 0,
            status: parsed.status ?? "UNKNOWN",
            tool_calls_count: parsed.tool_calls_count ?? 0,
            usage: parsed.usage ?? {},
          };
        } catch {
          return { file: f, agent_name: f, status: "PARSE_ERROR" };
        }
      });
      return NextResponse.json(summaries);
    }

    const full = path.join(trajDir, file);
    if (!fs.existsSync(full)) {
      return NextResponse.json({ error: "not found" }, { status: 404 });
    }
    const content = JSON.parse(fs.readFileSync(full, "utf-8"));
    return NextResponse.json(content);
  } catch (e) {
    return NextResponse.json({ error: String(e) }, { status: 500 });
  }
}

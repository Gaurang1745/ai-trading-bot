import { NextResponse } from "next/server";
import fs from "fs";
import path from "path";
import type { PlaybookRule } from "@/lib/types";

export const dynamic = "force-dynamic";

const BOT_ROOT =
  process.env.TRADING_BOT_ROOT ||
  path.resolve(__dirname, "../../../../../ai-trading-bot");

function stripQuotes(s: string): string {
  const t = s.trim();
  if ((t.startsWith('"') && t.endsWith('"')) || (t.startsWith("'") && t.endsWith("'"))) {
    return t.slice(1, -1);
  }
  return t;
}

function parsePlaybookYaml(raw: string): { updated_at: string | null; rules: PlaybookRule[] } {
  let updated_at: string | null = null;
  const rules: PlaybookRule[] = [];
  let inRules = false;
  let cur: Partial<PlaybookRule> | null = null;

  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;

    if (!line.startsWith(" ") && !line.startsWith("-")) {
      if (cur && cur.id) rules.push(cur as PlaybookRule);
      cur = null;
      inRules = trimmed.startsWith("rules:");
      if (trimmed.startsWith("updated_at:")) {
        updated_at = stripQuotes(trimmed.slice("updated_at:".length));
      }
      continue;
    }

    if (!inRules) continue;

    if (trimmed.startsWith("- ")) {
      if (cur && cur.id) rules.push(cur as PlaybookRule);
      cur = { id: "", text: "", evidence: "", added_at: "", updated_at: "", review_by: "" };
      const rest = trimmed.slice(2);
      const colon = rest.indexOf(":");
      if (colon > 0) {
        const k = rest.slice(0, colon).trim() as keyof PlaybookRule;
        cur[k] = stripQuotes(rest.slice(colon + 1));
      }
    } else if (cur) {
      const colon = trimmed.indexOf(":");
      if (colon > 0) {
        const k = trimmed.slice(0, colon).trim() as keyof PlaybookRule;
        if (k in cur) {
          cur[k] = stripQuotes(trimmed.slice(colon + 1));
        }
      }
    }
  }
  if (cur && cur.id) rules.push(cur as PlaybookRule);
  return { updated_at, rules };
}

function parseRiskYaml(raw: string): {
  overrides: Record<string, number>;
  expires_at: string | null;
} {
  const overrides: Record<string, number> = {};
  let expires_at: string | null = null;
  let inOverrides = false;

  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;

    if (!line.startsWith(" ")) {
      if (trimmed.startsWith("expires_at:")) {
        const val = stripQuotes(trimmed.slice("expires_at:".length));
        expires_at = val === "null" || !val ? null : val;
      }
      inOverrides = trimmed.startsWith("overrides:");
      continue;
    }

    if (!inOverrides) continue;
    if (trimmed === "risk:" || trimmed === "trading:" || trimmed.endsWith(": {}")) continue;
    const colon = trimmed.indexOf(":");
    if (colon > 0) {
      const key = trimmed.slice(0, colon).trim();
      const valNum = Number(trimmed.slice(colon + 1).trim());
      if (!Number.isNaN(valNum) && key !== "expires_at") {
        overrides[key] = valNum;
      }
    }
  }
  return { overrides, expires_at };
}

export async function GET() {
  try {
    const playbookPath = path.join(BOT_ROOT, "config", "playbook.yaml");
    const riskPath = path.join(BOT_ROOT, "src", "agents", "risk_config.yaml");

    const pb = fs.existsSync(playbookPath)
      ? parsePlaybookYaml(fs.readFileSync(playbookPath, "utf-8"))
      : { updated_at: null, rules: [] };

    const rk = fs.existsSync(riskPath)
      ? parseRiskYaml(fs.readFileSync(riskPath, "utf-8"))
      : { overrides: {}, expires_at: null };

    return NextResponse.json({
      updated_at: pb.updated_at,
      rules: pb.rules,
      risk_overrides: rk.overrides,
      overrides_expires_at: rk.expires_at,
    });
  } catch (e) {
    return NextResponse.json({ error: String(e) }, { status: 500 });
  }
}

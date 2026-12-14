import Database from "better-sqlite3";
import fs from "fs";
import path from "path";

export type ExperimentId = "swing" | "intraday";

export interface ExperimentConfig {
  id: ExperimentId;
  name: string;
  shortName: string;
  subtitle: string;
  dbPath: string;
  logRoot: string;
  playbookPath: string;
  riskConfigPath: string;
  outputsRoot: string;
}

const BOT_ROOT =
  process.env.TRADING_BOT_ROOT ||
  path.resolve(process.cwd(), "../ai-trading-bot");

export const EXPERIMENTS: Record<ExperimentId, ExperimentConfig> = {
  swing: {
    id: "swing",
    name: "Exp 2A: Hybrid Swing + MIS",
    shortName: "Swing + MIS",
    subtitle: "CNC Swings (1–30d) + 5× MIS · 45m cadence",
    dbPath:
      process.env.TRADING_DB_PATH ||
      path.join(BOT_ROOT, "data", "trading_bot.db"),
    logRoot:
      process.env.TRADING_LOG_PATH ||
      path.join(BOT_ROOT, "logs"),
    playbookPath: path.join(BOT_ROOT, "config", "playbook.yaml"),
    riskConfigPath: path.join(BOT_ROOT, "src", "agents", "risk_config.yaml"),
    outputsRoot:
      process.env.TRADING_AGENT_OUTPUTS_PATH ||
      path.join(BOT_ROOT, "src", "agents", "outputs"),
  },
  intraday: {
    id: "intraday",
    name: "Exp 2B: Pure Intraday 5×",
    shortName: "Pure Intraday 5×",
    subtitle: "MIS Only (5× Margin, Flat by 15:00) · 25–30m cadence",
    dbPath:
      process.env.TRADING_INTRADAY_DB_PATH ||
      path.join(BOT_ROOT, "data", "intraday_bot.db"),
    logRoot: path.join(BOT_ROOT, "logs_intraday"),
    playbookPath: path.join(BOT_ROOT, "config", "playbook_intraday.yaml"),
    riskConfigPath: path.join(BOT_ROOT, "src", "agents", "risk_config_intraday.yaml"),
    outputsRoot: path.join(BOT_ROOT, "src", "agents", "outputs_intraday"),
  },
};

export function normalizeExperimentId(raw?: string | null): ExperimentId {
  return raw === "intraday" ? "intraday" : "swing";
}

export function getExperimentFromRequest(request?: Request): ExperimentId {
  if (!request) return "swing";
  try {
    const { searchParams } = new URL(request.url);
    return normalizeExperimentId(searchParams.get("exp"));
  } catch {
    return "swing";
  }
}

export function getExperimentConfig(expId: ExperimentId = "swing"): ExperimentConfig {
  return EXPERIMENTS[expId] ?? EXPERIMENTS.swing;
}

const dbs = new Map<ExperimentId, Database.Database>();

export function dbExists(expId: ExperimentId = "swing"): boolean {
  const cfg = getExperimentConfig(expId);
  return fs.existsSync(cfg.dbPath);
}

export function getDb(expId: ExperimentId = "swing"): Database.Database | null {
  const cfg = getExperimentConfig(expId);
  if (!fs.existsSync(cfg.dbPath)) {
    return null;
  }
  let conn = dbs.get(expId);
  if (!conn) {
    conn = new Database(cfg.dbPath, { readonly: true, fileMustExist: true });
    conn.pragma("journal_mode = WAL");
    dbs.set(expId, conn);
  }
  return conn;
}

export function queryAll<T = Record<string, unknown>>(
  sql: string,
  params: unknown[] = [],
  expId: ExperimentId = "swing"
): T[] {
  const conn = getDb(expId);
  if (!conn) return [];
  return conn.prepare(sql).all(...params) as T[];
}

export function queryOne<T = Record<string, unknown>>(
  sql: string,
  params: unknown[] = [],
  expId: ExperimentId = "swing"
): T | undefined {
  const conn = getDb(expId);
  if (!conn) return undefined;
  return conn.prepare(sql).get(...params) as T | undefined;
}

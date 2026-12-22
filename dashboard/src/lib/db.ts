import Database from "better-sqlite3";
import fs from "fs";
import path from "path";

export type ExperimentId =
  | "swing"
  | "intraday"
  | "claude_swing"
  | "claude_intraday"
  | "codex_swing"
  | "codex_intraday"
  | "gemini_yolo"
  | "claude_yolo"
  | "codex_yolo";

export const EXPERIMENT_IDS: ExperimentId[] = [
  "swing",
  "claude_swing",
  "codex_swing",
  "intraday",
  "claude_intraday",
  "codex_intraday",
  "gemini_yolo",
  "claude_yolo",
  "codex_yolo",
];

export interface ExperimentConfig {
  id: ExperimentId;
  name: string;
  shortName: string;
  subtitle: string;
  provider: "Gemini" | "Claude" | "Codex";
  strategy: "Swing + MIS" | "Pure Intraday 5×" | "YOLO Intraday 5×";
  modelBadge: string;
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
    name: "Exp 2A: Gemini Swing + MIS",
    shortName: "Gemini Swing",
    subtitle: "CNC Swings + 5× MIS · Gemini 4 Neon (XHigh)",
    provider: "Gemini",
    strategy: "Swing + MIS",
    modelBadge: "Gemini 4 Neon · XHigh",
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
  claude_swing: {
    id: "claude_swing",
    name: "Exp 3A: Claude Swing + MIS",
    shortName: "Claude Swing",
    subtitle: "CNC Swings + 5× MIS · Claude Opus 5.6 (Max)",
    provider: "Claude",
    strategy: "Swing + MIS",
    modelBadge: "Claude Opus 5.6 · Max",
    dbPath: path.join(BOT_ROOT, "data", "claude_swing_bot.db"),
    logRoot: path.join(BOT_ROOT, "logs_claude_swing"),
    playbookPath: path.join(BOT_ROOT, "config", "playbook_claude_swing.yaml"),
    riskConfigPath: path.join(BOT_ROOT, "src", "agents", "risk_config_claude_swing.yaml"),
    outputsRoot: path.join(BOT_ROOT, "src", "agents", "outputs_claude_swing"),
  },
  codex_swing: {
    id: "codex_swing",
    name: "Exp 4A: Codex Swing + MIS",
    shortName: "Codex Swing",
    subtitle: "CNC Swings + 5× MIS · GPT-6.3 Astra (Max)",
    provider: "Codex",
    strategy: "Swing + MIS",
    modelBadge: "GPT-6.3 Astra · Max",
    dbPath: path.join(BOT_ROOT, "data", "codex_swing_bot.db"),
    logRoot: path.join(BOT_ROOT, "logs_codex_swing"),
    playbookPath: path.join(BOT_ROOT, "config", "playbook_codex_swing.yaml"),
    riskConfigPath: path.join(BOT_ROOT, "src", "agents", "risk_config_codex_swing.yaml"),
    outputsRoot: path.join(BOT_ROOT, "src", "agents", "outputs_codex_swing"),
  },
  intraday: {
    id: "intraday",
    name: "Exp 2B: Gemini Intraday 5×",
    shortName: "Gemini Intraday",
    subtitle: "MIS Only (5× Guarded) · Gemini 4 Neon (XHigh)",
    provider: "Gemini",
    strategy: "Pure Intraday 5×",
    modelBadge: "Gemini 4 Neon · XHigh",
    dbPath:
      process.env.TRADING_INTRADAY_DB_PATH ||
      path.join(BOT_ROOT, "data", "intraday_bot.db"),
    logRoot: path.join(BOT_ROOT, "logs_intraday"),
    playbookPath: path.join(BOT_ROOT, "config", "playbook_intraday.yaml"),
    riskConfigPath: path.join(BOT_ROOT, "src", "agents", "risk_config_intraday.yaml"),
    outputsRoot: path.join(BOT_ROOT, "src", "agents", "outputs_intraday"),
  },
  claude_intraday: {
    id: "claude_intraday",
    name: "Exp 3B: Claude Intraday 5×",
    shortName: "Claude Intraday",
    subtitle: "MIS Only (5× Guarded) · Claude Opus 5.6 (Max)",
    provider: "Claude",
    strategy: "Pure Intraday 5×",
    modelBadge: "Claude Opus 5.6 · Max",
    dbPath: path.join(BOT_ROOT, "data", "claude_intraday_bot.db"),
    logRoot: path.join(BOT_ROOT, "logs_claude_intraday"),
    playbookPath: path.join(BOT_ROOT, "config", "playbook_claude_intraday.yaml"),
    riskConfigPath: path.join(BOT_ROOT, "src", "agents", "risk_config_claude_intraday.yaml"),
    outputsRoot: path.join(BOT_ROOT, "src", "agents", "outputs_claude_intraday"),
  },
  codex_intraday: {
    id: "codex_intraday",
    name: "Exp 4B: Codex Intraday 5×",
    shortName: "Codex Intraday",
    subtitle: "MIS Only (5× Guarded) · GPT-6.3 Astra (Max)",
    provider: "Codex",
    strategy: "Pure Intraday 5×",
    modelBadge: "GPT-6.3 Astra · Max",
    dbPath: path.join(BOT_ROOT, "data", "codex_intraday_bot.db"),
    logRoot: path.join(BOT_ROOT, "logs_codex_intraday"),
    playbookPath: path.join(BOT_ROOT, "config", "playbook_codex_intraday.yaml"),
    riskConfigPath: path.join(BOT_ROOT, "src", "agents", "risk_config_codex_intraday.yaml"),
    outputsRoot: path.join(BOT_ROOT, "src", "agents", "outputs_codex_intraday"),
  },
  gemini_yolo: {
    id: "gemini_yolo",
    name: "Exp 2C: Gemini YOLO 5×",
    shortName: "Gemini YOLO",
    subtitle: "Unconstrained 500% MIS · Gemini 4 Neon (XHigh)",
    provider: "Gemini",
    strategy: "YOLO Intraday 5×",
    modelBadge: "Gemini 4 Neon · XHigh",
    dbPath: path.join(BOT_ROOT, "data", "gemini_yolo_bot.db"),
    logRoot: path.join(BOT_ROOT, "logs_gemini_yolo"),
    playbookPath: path.join(BOT_ROOT, "config", "playbook_gemini_yolo.yaml"),
    riskConfigPath: path.join(BOT_ROOT, "src", "agents", "risk_config_gemini_yolo.yaml"),
    outputsRoot: path.join(BOT_ROOT, "src", "agents", "outputs_gemini_yolo"),
  },
  claude_yolo: {
    id: "claude_yolo",
    name: "Exp 3C: Claude YOLO 5×",
    shortName: "Claude YOLO",
    subtitle: "Unconstrained 500% MIS · Claude Opus 5.6 (Max)",
    provider: "Claude",
    strategy: "YOLO Intraday 5×",
    modelBadge: "Claude Opus 5.6 · Max",
    dbPath: path.join(BOT_ROOT, "data", "claude_yolo_bot.db"),
    logRoot: path.join(BOT_ROOT, "logs_claude_yolo"),
    playbookPath: path.join(BOT_ROOT, "config", "playbook_claude_yolo.yaml"),
    riskConfigPath: path.join(BOT_ROOT, "src", "agents", "risk_config_claude_yolo.yaml"),
    outputsRoot: path.join(BOT_ROOT, "src", "agents", "outputs_claude_yolo"),
  },
  codex_yolo: {
    id: "codex_yolo",
    name: "Exp 4C: Codex YOLO 5×",
    shortName: "Codex YOLO",
    subtitle: "Unconstrained 500% MIS · GPT-6.3 Astra (Max)",
    provider: "Codex",
    strategy: "YOLO Intraday 5×",
    modelBadge: "GPT-6.3 Astra · Max",
    dbPath: path.join(BOT_ROOT, "data", "codex_yolo_bot.db"),
    logRoot: path.join(BOT_ROOT, "logs_codex_yolo"),
    playbookPath: path.join(BOT_ROOT, "config", "playbook_codex_yolo.yaml"),
    riskConfigPath: path.join(BOT_ROOT, "src", "agents", "risk_config_codex_yolo.yaml"),
    outputsRoot: path.join(BOT_ROOT, "src", "agents", "outputs_codex_yolo"),
  },
};

export function normalizeExperimentId(raw?: string | null): ExperimentId {
  if (raw && raw in EXPERIMENTS) {
    return raw as ExperimentId;
  }
  return "swing";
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

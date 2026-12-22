"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import type {
  SummaryStats,
  Trade,
  AgentRunRow,
  LLMCall,
  DailySummary,
  ActivePosition,
  ActivePositionsResponse,
  QuotaSnapshot,
  PlaybookResponse,
} from "@/lib/types";

function formatModelName(model?: string | null): string {
  if (!model) return "-";
  const m = model.toLowerCase();
  if (m.includes("neon")) {
    if (m.includes("xhigh")) return "Neon (XHigh)";
    if (m.includes("high")) return "Neon (High)";
    if (m.includes("medium")) return "Neon (Med)";
    return "Neon";
  }
  if (m.includes("carbon")) return "Carbon";
  if (m.includes("hydrogen")) return "Hydrogen";
  if (m.includes("astra") || m.includes("gpt-6.3")) return "Astra 6.3";
  if (m.includes("opus-5-6")) return "Opus 5.6";
  if (m.includes("sonnet-5-6")) return "Sonnet 5.6";
  if (m.includes("opus-5-5")) return "Opus 5.5";
  if (m.includes("opus")) return "Opus";
  if (m.includes("sonnet")) return "Sonnet";
  if (m.includes("haiku")) return "Haiku";
  return model;
}

function quotaColor(level?: string): string {
  if (level === "CRITICAL" || level === "EXHAUSTED" || level === "AUTH_ERROR") {
    return "var(--negative)";
  }
  if (level === "WARNING") return "#b7791f";
  return "var(--positive)";
}

function formatINR(n: number): string {
  return new Intl.NumberFormat("en-IN", {
    style: "currency",
    currency: "INR",
    maximumFractionDigits: 0,
  }).format(n);
}

function pnlColor(n: number): string {
  return n > 0 ? "var(--positive)" : n < 0 ? "var(--negative)" : "inherit";
}

function StatusTag({ status }: { status: string }) {
  const cls =
    status === "SUCCESS" || status === "COMPLETE"
      ? "tag tag-success"
      : status === "ERROR" || status === "REJECTED"
        ? "tag tag-error"
        : status === "TIMEOUT"
          ? "tag tag-timeout"
          : "tag tag-running";
  return <span className={cls}>{status}</span>;
}

function SideTag({ side }: { side: string }) {
  return (
    <span className={side === "BUY" ? "tag tag-buy" : "tag tag-sell"}>
      {side}
    </span>
  );
}

type ExperimentId =
  | "swing"
  | "intraday"
  | "claude_swing"
  | "claude_intraday"
  | "codex_swing"
  | "codex_intraday"
  | "gemini_yolo"
  | "claude_yolo"
  | "codex_yolo";

const VALID_EXP_IDS: readonly ExperimentId[] = [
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

type ExperimentSummary = {
  id: ExperimentId;
  name: string;
  shortName: string;
  subtitle: string;
  provider?: "Gemini" | "Claude" | "Codex";
  strategy?: "Swing + MIS" | "Pure Intraday 5×" | "YOLO Intraday 5×";
  modelBadge?: string;
  available: boolean;
  portfolio_value: number;
  cash: number;
  total_pnl: number;
  day_pnl: number;
  trades_today: number;
  open_count: number;
};

export default function Dashboard() {
  const [exp, setExp] = useState<ExperimentId>("swing");
  const [experiments, setExperiments] = useState<ExperimentSummary[]>([]);
  const [summary, setSummary] = useState<SummaryStats | null>(null);
  const [trades, setTrades] = useState<Trade[]>([]);
  const [tradeHistory, setTradeHistory] = useState<Trade[]>([]);
  const [agents, setAgents] = useState<AgentRunRow[]>([]);
  const [llmCalls, setLlmCalls] = useState<LLMCall[]>([]);
  const [performance, setPerformance] = useState<DailySummary[]>([]);
  const [positions, setPositions] = useState<ActivePosition[]>([]);
  const [positionsSnapshotTs, setPositionsSnapshotTs] = useState<string | null>(null);
  const [quota, setQuota] = useState<QuotaSnapshot | null>(null);
  const [playbook, setPlaybook] = useState<PlaybookResponse | null>(null);
  const [expandedSymbol, setExpandedSymbol] = useState<string | null>(null);
  const [lastRefresh, setLastRefresh] = useState<string>("");
  const [error, setError] = useState<string>("");

  // Read initial ?exp= query param on mount
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const raw = params.get("exp");
    if (raw && (VALID_EXP_IDS as readonly string[]).includes(raw)) {
      setExp(raw as ExperimentId);
    }
  }, []);

  const selectExp = (next: ExperimentId) => {
    setExp(next);
    setExpandedSymbol(null);
    const url = new URL(window.location.href);
    url.searchParams.set("exp", next);
    window.history.replaceState({}, "", url.toString());
  };

  const refresh = async (activeExp: ExperimentId = exp) => {
    const q = `?exp=${activeExp}`;
    try {
      const [expRes, sumRes, trRes, agRes, llmRes, perfRes, posRes, histRes, quotaRes, pbRes] =
        await Promise.all([
          fetch("/api/experiments"),
          fetch(`/api/summary${q}`),
          fetch(`/api/trades${q}`),
          fetch(`/api/agents${q}`),
          fetch(`/api/llm-calls${q}`),
          fetch(`/api/performance${q}`),
          fetch(`/api/positions${q}`),
          fetch(`/api/trade-history${q}`),
          fetch(`/api/quota${q}`),
          fetch(`/api/playbook${q}`),
        ]);

      if (expRes.ok) setExperiments(await expRes.json());
      if (sumRes.ok) setSummary(await sumRes.json());
      if (trRes.ok) setTrades(await trRes.json());
      if (agRes.ok) setAgents(await agRes.json());
      if (llmRes.ok) setLlmCalls(await llmRes.json());
      if (perfRes.ok) setPerformance(await perfRes.json());
      if (posRes.ok) {
        const data: ActivePositionsResponse = await posRes.json();
        setPositions(data.rows ?? []);
        setPositionsSnapshotTs(data.snapshot_timestamp ?? null);
      }
      if (histRes.ok) setTradeHistory(await histRes.json());
      if (quotaRes.ok) {
        const qData = await quotaRes.json();
        setQuota(qData.latest ?? null);
      }
      if (pbRes.ok) setPlaybook(await pbRes.json());

      setLastRefresh(new Date().toLocaleTimeString());
      setError("");
    } catch (e) {
      setError(String(e));
    }
  };

  useEffect(() => {
    const timer = setTimeout(() => {
      void refresh(exp);
    }, 0);
    const interval = setInterval(() => {
      void refresh(exp);
    }, 15000);
    return () => {
      clearTimeout(timer);
      clearInterval(interval);
    };
  }, [exp]);

  const isMarketOpen = (() => {
    const now = new Date();
    const h = now.getHours();
    const m = now.getMinutes();
    const day = now.getDay();
    if (day === 0 || day === 6) return false;
    const t = h * 60 + m;
    return t >= 555 && t <= 930; // 9:15 - 15:30
  })();

  const activeMeta = experiments.find((e) => e.id === exp);

  return (
    <main style={{ maxWidth: 1080, margin: "0 auto", padding: "2rem 1rem" }}>
      {/* Header */}
      <header style={{ marginBottom: "2rem" }}>
        <h1 style={{ fontSize: "1.8rem", fontWeight: 700, marginBottom: "0.25rem" }}>
          AI Trading Bot
        </h1>
        <p style={{ color: "var(--muted)", fontSize: "0.9rem" }}>
          Multi-Model Autonomous Trading Arena (Gemini · Claude · Codex) &nbsp;
          <span
            style={{
              display: "inline-block",
              width: 8,
              height: 8,
              borderRadius: "50%",
              background: isMarketOpen ? "var(--positive)" : "var(--negative)",
              marginRight: 4,
            }}
          />
          {isMarketOpen ? "MARKET OPEN" : "MARKET CLOSED"} &nbsp;&middot;&nbsp;
          Last refresh: {lastRefresh || "loading..."} &nbsp;&middot;&nbsp;
          <Link href={`/logs?exp=${exp}`} style={{ color: "var(--foreground)", textDecoration: "underline" }}>
            Browse Trajectories &amp; AI Logs →
          </Link>
        </p>

        {/* 6-Experiment Arena Switcher (3 Providers x 2 Strategies) */}
        <div
          style={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fit, minmax(290px, 1fr))",
            gap: "0.7rem",
            marginTop: "1rem",
          }}
        >
          {(experiments.length > 0
            ? experiments
            : [
                {
                  id: "swing" as const,
                  name: "Exp 2A: Gemini Swing + MIS",
                  shortName: "Gemini Swing",
                  subtitle: "CNC Swings + 5× MIS · Gemini 4 Neon (XHigh)",
                  provider: "Gemini" as const,
                  strategy: "Swing + MIS" as const,
                  modelBadge: "Gemini 4 Neon · XHigh",
                  available: true,
                  portfolio_value: summary?.portfolio_value ?? 1000000,
                  cash: summary?.cash ?? 0,
                  total_pnl: summary?.total_pnl ?? 0,
                  day_pnl: summary?.day_pnl ?? 0,
                  trades_today: summary?.trades_today ?? 0,
                  open_count: (summary?.holdings_count ?? 0) + (summary?.positions_count ?? 0),
                },
              ]
          ).map((item) => {
            const active = exp === item.id;
            const pct = ((item.portfolio_value - 1000000) / 1000000) * 100;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => selectExp(item.id)}
                style={{
                  textAlign: "left",
                  padding: "0.7rem 0.9rem",
                  borderRadius: 8,
                  border: active
                    ? "2px solid var(--foreground)"
                    : "1px solid var(--border)",
                  background: active ? "var(--card-bg)" : "transparent",
                  cursor: "pointer",
                  opacity: active ? 1 : item.available ? 0.8 : 0.5,
                }}
              >
                <div
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "baseline",
                    gap: "0.5rem",
                  }}
                >
                  <strong style={{ fontSize: "0.9rem" }}>{item.name}</strong>
                  <span
                    style={{
                      fontSize: "0.82rem",
                      fontWeight: 600,
                      color: pnlColor(item.total_pnl),
                    }}
                  >
                    {item.total_pnl >= 0 ? "+" : ""}
                    {formatINR(item.total_pnl)} ({pct >= 0 ? "+" : ""}
                    {pct.toFixed(2)}%)
                  </span>
                </div>
                <div
                  style={{
                    fontSize: "0.75rem",
                    color: "var(--muted)",
                    marginTop: "0.2rem",
                  }}
                >
                  {item.subtitle}
                </div>
                <div
                  style={{
                    fontSize: "0.76rem",
                    marginTop: "0.3rem",
                    display: "flex",
                    gap: "0.75rem",
                  }}
                >
                  <span>Eq: {formatINR(item.portfolio_value)}</span>
                  <span>Open: {item.open_count}</span>
                  <span>Today: {item.trades_today}</span>
                </div>
              </button>
            );
          })}
        </div>

        {error && (
          <p style={{ color: "var(--negative)", fontSize: "0.8rem" }}>{error}</p>
        )}
      </header>

      {/* Summary Stats */}
      {summary && (
        <div
          style={{
            display: "flex",
            flexWrap: "wrap",
            gap: "1rem",
            marginBottom: "2rem",
          }}
        >
          <StatCard
            label="Portfolio Value"
            value={formatINR(summary.portfolio_value)}
            sub={
              summary.snapshot_timestamp
                ? `as of ${summary.snapshot_timestamp.split(" ")[1]?.slice(0, 5) ?? ""}`
                : "no snapshot yet"
            }
          />
          <StatCard label="Available Cash" value={formatINR(summary.cash)} />
          <StatCard
            label="Day P&L"
            value={formatINR(summary.day_pnl)}
            color={pnlColor(summary.day_pnl)}
            sub="realized (closed trades today)"
          />
          <StatCard
            label="Total P&L"
            value={formatINR(summary.total_pnl)}
            color={pnlColor(summary.total_pnl)}
            sub={`Realized ${formatINR(summary.total_pnl_realized)} · Unrealized ${formatINR(summary.total_pnl_unrealized)}`}
          />
          <StatCard
            label="Win Rate"
            value={`${(summary.win_rate * 100).toFixed(0)}%`}
            sub={`${summary.trades_today} trades today`}
          />
          {quota ? (
            <StatCard
              label="Gemini Quota"
              value={`5h ${quota.five_hour_pct ?? "?"}% · Wk ${quota.weekly_pct ?? "?"}%`}
              color={quotaColor(quota.alert_level)}
              sub={`Status: ${quota.alert_level} · ${quota.timestamp.split(" ")[1]?.slice(0, 5) ?? ""}`}
            />
          ) : (
            <StatCard
              label="Active Model"
              value={activeMeta?.modelBadge ?? "Subscription"}
              sub={`${activeMeta?.provider ?? "AI"} OAuth · $0 API`}
            />
          )}
        </div>
      )}

      {/* Today's Trades */}
      <Section title="Today's Trades">
        {trades.length === 0 ? (
          <Empty>No trades today</Empty>
        ) : (
          <table>
            <thead>
              <tr>
                <th>Time</th>
                <th>Symbol</th>
                <th>Action</th>
                <th>Qty</th>
                <th>Price</th>
                <th>Type</th>
                <th>P&L</th>
                <th>Status</th>
              </tr>
            </thead>
            <tbody>
              {trades.map((t) => (
                <tr key={t.id}>
                  <td className="mono">{t.timestamp.split(" ")[1]?.slice(0, 5)}</td>
                  <td style={{ fontWeight: 600 }}>{t.symbol}</td>
                  <td><SideTag side={t.transaction_type} /></td>
                  <td className="mono">{t.quantity}</td>
                  <td className="mono">{t.fill_price?.toFixed(2) ?? t.price.toFixed(2)}</td>
                  <td>{t.product}</td>
                  <td className="mono" style={{ color: pnlColor(t.pnl ?? 0) }}>
                    {t.pnl != null ? formatINR(t.pnl) : "-"}
                  </td>
                  <td><StatusTag status={t.status} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Section>

      {/* Active Positions — live book + structured Thesis Journal */}
      <Section
        title="Active Positions & Theses"
        subtitle={
          positionsSnapshotTs
            ? `as of ${positionsSnapshotTs.replace("T", " ").slice(0, 16)} · click a row for thesis`
            : undefined
        }
      >
        {positions.length === 0 ? (
          <Empty>No open positions</Empty>
        ) : (
          <table>
            <thead>
              <tr>
                <th>Symbol</th>
                <th>Side</th>
                <th>Type</th>
                <th>Qty</th>
                <th>Days</th>
                <th>Entry</th>
                <th>LTP</th>
                <th>P&L</th>
                <th>P&L %</th>
                <th>SL</th>
                <th>Target</th>
              </tr>
            </thead>
            <tbody>
              {positions.map((p) => {
                const rowKey = `${p.symbol}-${p.product}-${p.side}`;
                const isExp = expandedSymbol === rowKey;
                const hasDetail = Boolean(p.thesis || (p.upcoming_events && p.upcoming_events.length > 0));
                return (
                  <tr
                    key={rowKey}
                    onClick={() => hasDetail && setExpandedSymbol(isExp ? null : rowKey)}
                    style={{ cursor: hasDetail ? "pointer" : "default" }}
                  >
                    <td style={{ fontWeight: 600 }}>
                      {p.symbol}
                      {p.upcoming_events && p.upcoming_events.length > 0 && (
                        <span
                          title={p.upcoming_events.map((e) => `${e.event_date}: ${e.event_type} ${e.details}`).join("\n")}
                          style={{
                            marginLeft: 6,
                            fontSize: "0.65rem",
                            padding: "1px 5px",
                            borderRadius: 4,
                            background: "#fef3c7",
                            color: "#92400e",
                            fontWeight: 600,
                          }}
                        >
                          {p.upcoming_events[0].event_type}
                        </span>
                      )}
                      {isExp && p.thesis && (
                        <div style={{ fontWeight: 400, fontSize: "0.75rem", color: "var(--muted)", marginTop: 6, lineHeight: 1.4 }}>
                          <div><strong>Thesis:</strong> {p.thesis.entry_thesis}</div>
                          {p.thesis.invalidation_trigger && (
                            <div><strong>Invalidation:</strong> {p.thesis.invalidation_trigger}</div>
                          )}
                          {p.thesis.catalyst_notes && (
                            <div><strong>Catalysts:</strong> {p.thesis.catalyst_notes}</div>
                          )}
                        </div>
                      )}
                    </td>
                    <td><SideTag side={p.side} /></td>
                    <td>{p.product}</td>
                    <td className="mono">{p.quantity}</td>
                    <td className="mono">{p.days_held}d</td>
                    <td className="mono">{p.entry_price.toFixed(2)}</td>
                    <td className="mono">
                      {p.last_price ? p.last_price.toFixed(2) : "-"}
                    </td>
                    <td className="mono" style={{ color: pnlColor(p.pnl) }}>
                      {formatINR(p.pnl)}
                    </td>
                    <td className="mono" style={{ color: pnlColor(p.pnl_pct) }}>
                      {p.pnl_pct.toFixed(2)}%
                    </td>
                    <td className="mono">
                      {p.stop_loss ? p.stop_loss.toFixed(2) : "-"}
                    </td>
                    <td className="mono">
                      {p.target ? p.target.toFixed(2) : "-"}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </Section>

      {/* Strategy Playbook & Risk Overrides */}
      {playbook && (
        <Section
          title="Strategy Playbook & Risk Overrides"
          subtitle={`${playbook.rules.length}/12 active rules · ${Object.keys(playbook.risk_overrides).length} overrides`}
          defaultOpen={false}
        >
          {Object.keys(playbook.risk_overrides).length > 0 && (
            <div
              style={{
                padding: "0.6rem 0.8rem",
                marginBottom: "0.75rem",
                borderRadius: 6,
                border: "1px solid var(--border)",
                fontSize: "0.8rem",
              }}
            >
              <strong>Active Risk Overrides</strong>
              {playbook.overrides_expires_at && (
                <span style={{ color: "var(--muted)", marginLeft: 8 }}>
                  (expires {playbook.overrides_expires_at})
                </span>
              )}
              <div className="mono" style={{ marginTop: 4 }}>
                {Object.entries(playbook.risk_overrides)
                  .map(([k, v]) => `${k}=${v}`)
                  .join("  ·  ")}
              </div>
            </div>
          )}
          {playbook.rules.length === 0 ? (
            <Empty>No active playbook rules</Empty>
          ) : (
            <table>
              <thead>
                <tr>
                  <th>ID</th>
                  <th>Rule</th>
                  <th>Review By</th>
                </tr>
              </thead>
              <tbody>
                {playbook.rules.map((r) => (
                  <tr key={r.id}>
                    <td className="mono" style={{ fontWeight: 700 }}>{r.id}</td>
                    <td style={{ fontSize: "0.82rem", lineHeight: 1.4 }}>
                      <div>{r.text}</div>
                      {r.evidence && (
                        <div style={{ fontSize: "0.72rem", color: "var(--muted)", marginTop: 2 }}>
                          Evidence: {r.evidence}
                        </div>
                      )}
                    </td>
                    <td className="mono" style={{ fontSize: "0.75rem", whiteSpace: "nowrap" }}>
                      {r.review_by || "-"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Section>
      )}

      {/* Trade History — every paper trade across all dates, newest first */}
      <Section
        title="Trade History"
        subtitle={
          tradeHistory.length > 0
            ? `${tradeHistory.length} trades`
            : undefined
        }
        defaultOpen={false}
      >
        {tradeHistory.length === 0 ? (
          <Empty>No trades yet</Empty>
        ) : (
          <table>
            <thead>
              <tr>
                <th>Date</th>
                <th>Time</th>
                <th>Symbol</th>
                <th>Action</th>
                <th>Qty</th>
                <th>Price</th>
                <th>Type</th>
                <th>P&L</th>
                <th>Status</th>
              </tr>
            </thead>
            <tbody>
              {tradeHistory.map((t) => {
                const [d, time] = t.timestamp.split(" ");
                return (
                  <tr key={t.id}>
                    <td className="mono">{d}</td>
                    <td className="mono">{time?.slice(0, 5)}</td>
                    <td style={{ fontWeight: 600 }}>{t.symbol}</td>
                    <td><SideTag side={t.transaction_type} /></td>
                    <td className="mono">{t.quantity}</td>
                    <td className="mono">
                      {t.fill_price?.toFixed(2) ?? t.price.toFixed(2)}
                    </td>
                    <td>{t.product}</td>
                    <td className="mono" style={{ color: pnlColor(t.pnl ?? 0) }}>
                      {t.pnl != null ? formatINR(t.pnl) : "-"}
                    </td>
                    <td><StatusTag status={t.status} /></td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </Section>

      {/* Agent Activity */}
      <Section title="Agent Activity">
        {agents.length === 0 ? (
          <Empty>No agent runs yet</Empty>
        ) : (
          <table>
            <thead>
              <tr>
                <th>Time</th>
                <th>Agent</th>
                <th>Model</th>
                <th>Trigger</th>
                <th>Tools</th>
                <th>Status</th>
                <th>Duration</th>
              </tr>
            </thead>
            <tbody>
              {agents.map((a) => (
                <tr key={a.id}>
                  <td className="mono">{a.started_at.split(" ")[1]?.slice(0, 5)}</td>
                  <td style={{ fontWeight: 600 }}>{a.agent_name}</td>
                  <td style={{ fontSize: "0.78rem" }}>{formatModelName(a.model)}</td>
                  <td style={{ fontSize: "0.75rem", color: "var(--muted)" }}>
                    {a.trigger_reason || "-"}
                  </td>
                  <td className="mono">{a.tool_calls_count ?? "-"}</td>
                  <td><StatusTag status={a.status} /></td>
                  <td className="mono">{a.duration_seconds?.toFixed(1)}s</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Section>

      {/* AI Call Log */}
      <Section title="AI Call Log">
        {llmCalls.length === 0 ? (
          <Empty>No AI calls yet</Empty>
        ) : (
          <table>
            <thead>
              <tr>
                <th>Time</th>
                <th>Model</th>
                <th>Type</th>
                <th>Tokens</th>
                <th>Cache</th>
                <th>Latency</th>
                <th>Status</th>
              </tr>
            </thead>
            <tbody>
              {llmCalls.map((c) => (
                <tr key={c.call_id}>
                  <td className="mono">{c.timestamp.split(" ")[1]?.slice(0, 5)}</td>
                  <td>{formatModelName(c.model)}</td>
                  <td>{c.call_type}</td>
                  <td className="mono">{(c.input_tokens + c.output_tokens).toLocaleString()}</td>
                  <td className="mono">
                    {c.cache_read_tokens ? c.cache_read_tokens.toLocaleString() : "-"}
                  </td>
                  <td className="mono">{(c.latency_ms / 1000).toFixed(1)}s</td>
                  <td><StatusTag status={c.status} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Section>

      {/* Performance */}
      <Section title="Daily Performance (Last 15 Days)">
        {performance.length === 0 ? (
          <Empty>No performance data yet</Empty>
        ) : (
          <table>
            <thead>
              <tr>
                <th>Date</th>
                <th>Day</th>
                <th>Trades</th>
                <th>W/L</th>
                <th>Day P&L</th>
                <th>Cumulative</th>
                <th>Portfolio</th>
              </tr>
            </thead>
            <tbody>
              {performance.map((d) => (
                <tr key={d.date}>
                  <td className="mono">{d.date}</td>
                  <td className="mono">{d.day_number}</td>
                  <td className="mono">{d.trades_count}</td>
                  <td className="mono">{d.wins}/{d.losses}</td>
                  <td className="mono" style={{ color: pnlColor(d.total_pnl) }}>
                    {formatINR(d.total_pnl)}
                  </td>
                  <td className="mono" style={{ color: pnlColor(d.cumulative_pnl) }}>
                    {formatINR(d.cumulative_pnl)}
                  </td>
                  <td className="mono">{formatINR(d.portfolio_value)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Section>

      {/* Footer */}
      <footer style={{ marginTop: "2rem", textAlign: "center", color: "var(--muted)", fontSize: "0.75rem" }}>
        Refreshes every 15 seconds during market hours
      </footer>
    </main>
  );
}

function StatCard({
  label,
  value,
  sub,
  color,
}: {
  label: string;
  value: string;
  sub?: string;
  color?: string;
}) {
  return (
    <div
      style={{
        flex: "1 1 180px",
        background: "var(--card-bg)",
        border: "1px solid var(--border)",
        borderRadius: 8,
        padding: "1rem 1.2rem",
      }}
    >
      <div
        style={{
          fontSize: "0.7rem",
          textTransform: "uppercase",
          letterSpacing: "0.05em",
          color: "var(--muted)",
          marginBottom: "0.3rem",
        }}
      >
        {label}
      </div>
      <div className="mono" style={{ fontSize: "1.3rem", fontWeight: 700, color }}>
        {value}
      </div>
      {sub && (
        <div style={{ fontSize: "0.75rem", color: "var(--muted)", marginTop: "0.2rem" }}>
          {sub}
        </div>
      )}
    </div>
  );
}

function Section({
  title,
  subtitle,
  defaultOpen = true,
  children,
}: {
  title: string;
  subtitle?: string;
  defaultOpen?: boolean;
  children: React.ReactNode;
}) {
  // Persist open/closed per section across refreshes. The key is derived from
  // the title so adding new sections doesn't disturb existing user state.
  const storageKey = `dash.section.open.${title}`;
  const [open, setOpen] = useState<boolean>(defaultOpen);
  const [hydrated, setHydrated] = useState(false);

  useEffect(() => {
    const timer = setTimeout(() => {
      try {
        const stored = localStorage.getItem(storageKey);
        if (stored !== null) setOpen(stored === "1");
      } catch {
        // localStorage unavailable (private mode, SSR mismatch) — keep default
      }
      setHydrated(true);
    }, 0);
    return () => clearTimeout(timer);
  }, [storageKey]);

  const toggle = () => {
    setOpen((prev) => {
      const next = !prev;
      try {
        localStorage.setItem(storageKey, next ? "1" : "0");
      } catch {}
      return next;
    });
  };

  return (
    <section style={{ marginBottom: "2rem" }}>
      <h2
        onClick={toggle}
        role="button"
        tabIndex={0}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            toggle();
          }
        }}
        style={{
          fontSize: "1rem",
          fontWeight: 700,
          marginBottom: open ? "0.75rem" : 0,
          paddingBottom: "0.5rem",
          borderBottom: "2px solid var(--foreground)",
          display: "flex",
          alignItems: "baseline",
          justifyContent: "space-between",
          gap: "1rem",
          cursor: "pointer",
          userSelect: "none",
        }}
      >
        <span style={{ display: "flex", alignItems: "baseline", gap: "0.5rem" }}>
          <span
            aria-hidden="true"
            style={{
              display: "inline-block",
              width: "0.7rem",
              fontSize: "0.7rem",
              color: "var(--muted)",
              transition: "transform 120ms ease",
              transform: open ? "rotate(90deg)" : "rotate(0deg)",
              transformOrigin: "center",
            }}
          >
            ▶
          </span>
          {title}
        </span>
        {subtitle && (
          <span
            style={{
              fontSize: "0.75rem",
              fontWeight: 400,
              color: "var(--muted)",
            }}
          >
            {subtitle}
          </span>
        )}
      </h2>
      {/* Avoid SSR/CSR open-state mismatch: only show body once hydrated has
          read localStorage. defaultOpen still renders on first paint pre-JS. */}
      {(hydrated ? open : defaultOpen) && children}
    </section>
  );
}

function Empty({ children }: { children: React.ReactNode }) {
  return (
    <p style={{ color: "var(--muted)", fontStyle: "italic", padding: "1rem 0" }}>
      {children}
    </p>
  );
}

"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import FormattedView from "@/components/FormattedView";

type CallEntry = {
  dir: string;
  metadata: {
    call_id?: string;
    model?: string;
    call_type?: string;
    timestamp?: string;
    tokens?: { input?: number; output?: number; cache_read?: number };
    cost_usd?: { total_cost_usd?: number };
    latency_ms?: number;
    status?: string;
  } | null;
};

type TrajectorySummary = {
  file: string;
  agent_name: string;
  model?: string;
  trigger_reason?: string;
  started_at?: string;
  duration_seconds?: number;
  status: string;
  tool_calls_count?: number;
  usage?: {
    input_tokens?: number;
    output_tokens?: number;
    thinking_tokens?: number;
    cache_read_tokens?: number;
  };
};

type TrajectoryStep = {
  step_index?: number;
  step_type?: string;
  tool_name?: string;
  parameters?: Record<string, unknown>;
  output_preview?: string;
  text_preview?: string;
  duration_seconds?: number;
  error?: unknown;
};

type TrajectoryDetail = TrajectorySummary & {
  conversation_id?: string;
  error_message?: string | null;
  prompt?: string;
  response?: string;
  structured_output?: Record<string, unknown> | null;
  steps?: TrajectoryStep[];
};

type Tab = "trajectories" | "ai" | "agents";

type ExperimentId =
  | "swing"
  | "claude_swing"
  | "codex_swing"
  | "intraday"
  | "claude_intraday"
  | "codex_intraday"
  | "gemini_yolo"
  | "claude_yolo"
  | "codex_yolo";

const EXP_TABS: { id: ExperimentId; label: string }[] = [
  { id: "swing", label: "2A: Gemini Swing" },
  { id: "claude_swing", label: "3A: Claude Swing" },
  { id: "codex_swing", label: "4A: Codex Swing" },
  { id: "intraday", label: "2B: Gemini Intraday" },
  { id: "claude_intraday", label: "3B: Claude Intraday" },
  { id: "codex_intraday", label: "4B: Codex Intraday" },
  { id: "gemini_yolo", label: "2C: Gemini YOLO" },
  { id: "claude_yolo", label: "3C: Claude YOLO" },
  { id: "codex_yolo", label: "4C: Codex YOLO" },
];

export default function LogsBrowser() {
  const [exp, setExp] = useState<ExperimentId>("swing");
  const [tab, setTab] = useState<Tab>("trajectories");
  const [dates, setDates] = useState<string[]>([]);
  const [date, setDate] = useState<string>("");

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const raw = params.get("exp");
    if (raw && EXP_TABS.some((t) => t.id === raw)) {
      setExp(raw as ExperimentId);
    }
  }, []);

  const selectExp = (next: ExperimentId) => {
    setExp(next);
    setDate("");
    setSelectedTraj("");
    setTrajDetail(null);
    setSelectedCall("");
    setCallFiles({});
    setActiveFile("");
    setSelectedAgentFile("");
    setAgentFileContent("");
    const url = new URL(window.location.href);
    url.searchParams.set("exp", next);
    window.history.replaceState({}, "", url.toString());
  };

  // Trajectories
  const [trajectories, setTrajectories] = useState<TrajectorySummary[]>([]);
  const [selectedTraj, setSelectedTraj] = useState<string>("");
  const [trajDetail, setTrajDetail] = useState<TrajectoryDetail | null>(null);
  const [showPrompt, setShowPrompt] = useState<boolean>(false);

  // AI calls
  const [calls, setCalls] = useState<CallEntry[]>([]);
  const [selectedCall, setSelectedCall] = useState<string>("");
  const [callFiles, setCallFiles] = useState<Record<string, string>>({});
  const [activeFile, setActiveFile] = useState<string>("");

  // Agent outputs
  const [agentFiles, setAgentFiles] = useState<string[]>([]);
  const [selectedAgentFile, setSelectedAgentFile] = useState<string>("");
  const [agentFileContent, setAgentFileContent] = useState<string>("");

  const [viewMode, setViewMode] = useState<"formatted" | "raw">("formatted");

  const switchTab = (next: Tab) => {
    setTab(next);
    setSelectedTraj("");
    setTrajDetail(null);
    setSelectedCall("");
    setCallFiles({});
    setActiveFile("");
    setSelectedAgentFile("");
    setAgentFileContent("");
  };

  // Load dates whenever tab or experiment changes
  useEffect(() => {
    const base =
      tab === "trajectories"
        ? "/api/trajectories"
        : tab === "ai"
          ? "/api/ai-logs"
          : "/api/agent-outputs";
    fetch(`${base}?exp=${exp}`)
      .then((r) => r.json())
      .then((d: string[]) => {
        setDates(Array.isArray(d) ? d : []);
        setDate(Array.isArray(d) && d.length > 0 ? d[0] : "");
      });
  }, [tab, exp]);

  // Load entries for selected date
  useEffect(() => {
    if (!date) {
      setTrajectories([]);
      setCalls([]);
      setAgentFiles([]);
      return;
    }
    if (tab === "trajectories") {
      fetch(`/api/trajectories?exp=${exp}&date=${date}`)
        .then((r) => r.json())
        .then((d: TrajectorySummary[]) => setTrajectories(Array.isArray(d) ? d : []));
    } else if (tab === "ai") {
      fetch(`/api/ai-logs?exp=${exp}&date=${date}`)
        .then((r) => r.json())
        .then((d: CallEntry[]) => setCalls(Array.isArray(d) ? d : []));
    } else {
      fetch(`/api/agent-outputs?exp=${exp}&date=${date}`)
        .then((r) => r.json())
        .then((d: string[]) => setAgentFiles(Array.isArray(d) ? d : []));
    }
  }, [date, tab, exp]);

  // Load single trajectory detail
  useEffect(() => {
    if (tab !== "trajectories" || !date || !selectedTraj) return;
    fetch(`/api/trajectories?exp=${exp}&date=${date}&file=${encodeURIComponent(selectedTraj)}`)
      .then((r) => r.json())
      .then((d: TrajectoryDetail) => setTrajDetail(d));
  }, [selectedTraj, date, tab, exp]);

  // Load AI call files
  useEffect(() => {
    if (tab !== "ai" || !date || !selectedCall) return;
    fetch(`/api/ai-logs?exp=${exp}&date=${date}&call=${encodeURIComponent(selectedCall)}`)
      .then((r) => r.json())
      .then((d: Record<string, string>) => {
        setCallFiles(d);
        const keys = Object.keys(d);
        if (keys.includes("metadata.json")) setActiveFile("metadata.json");
        else if (keys.length) setActiveFile(keys[0]);
      });
  }, [selectedCall, date, tab, exp]);

  // Load agent output file
  useEffect(() => {
    if (tab !== "agents" || !date || !selectedAgentFile) return;
    fetch(
      `/api/agent-outputs?exp=${exp}&date=${date}&file=${encodeURIComponent(selectedAgentFile)}`
    ).then(async (r) => {
      const ct = r.headers.get("content-type") || "";
      if (ct.includes("application/json")) {
        const j = await r.json();
        setAgentFileContent(JSON.stringify(j, null, 2));
      } else {
        setAgentFileContent(await r.text());
      }
    });
  }, [selectedAgentFile, date, tab, exp]);

  const formatMeta = (m: CallEntry["metadata"]) => {
    if (!m) return "";
    const model = m.model || "?";
    const type = m.call_type || "?";
    const toks = m.tokens ? `${m.tokens.input ?? 0}+${m.tokens.output ?? 0}` : "";
    const lat = m.latency_ms ? `${(m.latency_ms / 1000).toFixed(1)}s` : "";
    return `${model} · ${type} · ${toks} tok · ${lat}`;
  };

  return (
    <main style={{ maxWidth: 1200, margin: "0 auto", padding: "2rem 1rem" }}>
      <header style={{ marginBottom: "1.5rem" }}>
        <Link href={`/?exp=${exp}`} style={{ color: "var(--muted)", fontSize: "0.85rem" }}>
          ← Back to dashboard
        </Link>
        <h1 style={{ fontSize: "1.8rem", fontWeight: 700, marginTop: "0.5rem" }}>
          Agent Trajectories &amp; Logs
        </h1>
        <p style={{ color: "var(--muted)", fontSize: "0.9rem" }}>
          Inspect step-by-step MCP tool calls, web searches, AI calls, and agent output files
        </p>
        <div style={{ display: "flex", flexWrap: "wrap", gap: "0.5rem", marginTop: "0.75rem" }}>
          {EXP_TABS.map((item) => (
            <TabBtn key={item.id} active={exp === item.id} onClick={() => selectExp(item.id)}>
              {item.label}
            </TabBtn>
          ))}
        </div>
      </header>

      {/* Tab switcher */}
      <div style={{ display: "flex", gap: "0.5rem", marginBottom: "1rem" }}>
        <TabBtn active={tab === "trajectories"} onClick={() => switchTab("trajectories")}>
          Tool Trajectories
        </TabBtn>
        <TabBtn active={tab === "ai"} onClick={() => switchTab("ai")}>
          AI Calls
        </TabBtn>
        <TabBtn active={tab === "agents"} onClick={() => switchTab("agents")}>
          Agent Outputs
        </TabBtn>
      </div>

      {/* Date selector */}
      <div style={{ marginBottom: "1rem" }}>
        <label style={{ fontSize: "0.85rem", color: "var(--muted)", marginRight: "0.5rem" }}>
          Date:
        </label>
        <select
          value={date}
          onChange={(e) => setDate(e.target.value)}
          style={{ padding: "0.3rem 0.5rem", fontSize: "0.9rem" }}
        >
          {dates.length === 0 && <option value="">No dates</option>}
          {dates.map((d) => (
            <option key={d} value={d}>
              {d}
            </option>
          ))}
        </select>
      </div>

      {tab === "trajectories" ? (
        <div style={{ display: "grid", gridTemplateColumns: "340px 1fr", gap: "1rem" }}>
          {/* Trajectory list */}
          <div style={{ border: "1px solid var(--border)", borderRadius: 6 }}>
            <div style={{ padding: "0.5rem 0.75rem", borderBottom: "1px solid var(--border)", fontWeight: 600, fontSize: "0.85rem" }}>
              Runs ({trajectories.length})
            </div>
            <div style={{ maxHeight: 650, overflow: "auto" }}>
              {trajectories.length === 0 ? (
                <div style={{ padding: "1rem", color: "var(--muted)", fontSize: "0.85rem" }}>
                  No trajectory logs for this date.
                </div>
              ) : (
                trajectories.map((t) => (
                  <div
                    key={t.file}
                    onClick={() => setSelectedTraj(t.file)}
                    style={{
                      padding: "0.55rem 0.75rem",
                      borderBottom: "1px solid var(--border)",
                      cursor: "pointer",
                      background: selectedTraj === t.file ? "#f0ece0" : "transparent",
                      fontSize: "0.8rem",
                    }}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", fontWeight: 600 }}>
                      <span>{t.agent_name}</span>
                      <span className="mono" style={{ fontSize: "0.72rem" }}>{t.status}</span>
                    </div>
                    <div style={{ color: "var(--muted)", fontSize: "0.72rem", marginTop: 2 }}>
                      {t.file.split("_")[1] ?? ""} · {t.trigger_reason || "scheduled"} · {t.tool_calls_count ?? 0} tools · {(t.duration_seconds ?? 0).toFixed(1)}s
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>

          {/* Trajectory detail timeline */}
          <div style={{ border: "1px solid var(--border)", borderRadius: 6, minHeight: 650, padding: "1rem" }}>
            {trajDetail ? (
              <div>
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", borderBottom: "1px solid var(--border)", paddingBottom: "0.6rem", marginBottom: "0.8rem" }}>
                  <div>
                    <strong style={{ fontSize: "1rem" }}>{trajDetail.agent_name}</strong>
                    <span style={{ color: "var(--muted)", fontSize: "0.8rem", marginLeft: 8 }}>
                      {trajDetail.model} · {trajDetail.trigger_reason}
                    </span>
                  </div>
                  <div className="mono" style={{ fontSize: "0.75rem", color: "var(--muted)" }}>
                    {trajDetail.duration_seconds?.toFixed(1)}s · {trajDetail.tool_calls_count ?? 0} tool calls
                  </div>
                </div>

                {/* Token usage strip */}
                <div className="mono" style={{ fontSize: "0.75rem", color: "var(--muted)", marginBottom: "0.8rem", display: "flex", gap: "1rem", flexWrap: "wrap" }}>
                  <span>In: {(trajDetail.usage?.input_tokens ?? 0).toLocaleString()}</span>
                  <span>Out: {(trajDetail.usage?.output_tokens ?? 0).toLocaleString()}</span>
                  <span>Think: {(trajDetail.usage?.thinking_tokens ?? 0).toLocaleString()}</span>
                  <span>Cache Read: {(trajDetail.usage?.cache_read_tokens ?? 0).toLocaleString()}</span>
                  {trajDetail.conversation_id && <span>Conv: {trajDetail.conversation_id.slice(0, 8)}</span>}
                </div>

                {trajDetail.error_message && (
                  <div style={{ color: "var(--negative)", fontSize: "0.82rem", marginBottom: "0.8rem" }}>
                    Error: {trajDetail.error_message}
                  </div>
                )}

                <button
                  onClick={() => setShowPrompt((p) => !p)}
                  style={{ fontSize: "0.75rem", padding: "0.25rem 0.6rem", marginBottom: "0.8rem", cursor: "pointer" }}
                >
                  {showPrompt ? "Hide Prompt" : "Show Prompt"}
                </button>
                {showPrompt && trajDetail.prompt && (
                  <pre style={{ background: "var(--card-bg)", padding: "0.75rem", borderRadius: 6, fontSize: "0.72rem", whiteSpace: "pre-wrap", marginBottom: "1rem", maxHeight: 220, overflow: "auto" }}>
                    {trajDetail.prompt}
                  </pre>
                )}

                {/* Step-by-step tool timeline */}
                <h3 style={{ fontSize: "0.9rem", fontWeight: 700, marginBottom: "0.5rem" }}>
                  Execution Timeline ({trajDetail.steps?.length ?? 0} steps)
                </h3>
                <div style={{ display: "flex", flexDirection: "column", gap: "0.5rem", marginBottom: "1rem" }}>
                  {(trajDetail.steps ?? []).map((st, idx) => (
                    <details
                      key={idx}
                      style={{ border: "1px solid var(--border)", borderRadius: 6, padding: "0.5rem 0.7rem", fontSize: "0.8rem" }}
                    >
                      <summary style={{ cursor: "pointer", fontWeight: 600 }}>
                        <span className="mono" style={{ color: "var(--muted)", marginRight: 6 }}>#{idx + 1}</span>
                        {st.tool_name ? `Tool: ${st.tool_name}` : st.step_type || "step"}
                        {st.duration_seconds != null && (
                          <span className="mono" style={{ color: "var(--muted)", marginLeft: 8, fontWeight: 400 }}>
                            ({st.duration_seconds.toFixed(2)}s)
                          </span>
                        )}
                      </summary>
                      <div style={{ marginTop: "0.5rem" }}>
                        {st.parameters && (
                          <div style={{ marginBottom: "0.4rem" }}>
                            <div style={{ fontSize: "0.7rem", color: "var(--muted)", textTransform: "uppercase" }}>Parameters</div>
                            <pre style={{ fontSize: "0.72rem", whiteSpace: "pre-wrap", margin: 0, maxHeight: 160, overflow: "auto" }}>
                              {JSON.stringify(st.parameters, null, 2)}
                            </pre>
                          </div>
                        )}
                        {st.output_preview && (
                          <div>
                            <div style={{ fontSize: "0.7rem", color: "var(--muted)", textTransform: "uppercase" }}>Output Preview</div>
                            <pre style={{ fontSize: "0.72rem", whiteSpace: "pre-wrap", margin: 0, maxHeight: 200, overflow: "auto" }}>
                              {st.output_preview}
                            </pre>
                          </div>
                        )}
                        {st.text_preview && (
                          <pre style={{ fontSize: "0.75rem", whiteSpace: "pre-wrap", margin: 0 }}>
                            {st.text_preview}
                          </pre>
                        )}
                      </div>
                    </details>
                  ))}
                </div>

                {/* Final response / structured output */}
                <h3 style={{ fontSize: "0.9rem", fontWeight: 700, marginBottom: "0.4rem" }}>
                  Final Output
                </h3>
                <pre style={{ background: "var(--card-bg)", padding: "0.75rem", borderRadius: 6, fontSize: "0.74rem", whiteSpace: "pre-wrap", maxHeight: 300, overflow: "auto" }}>
                  {trajDetail.structured_output
                    ? JSON.stringify(trajDetail.structured_output, null, 2)
                    : trajDetail.response || "(empty)"}
                </pre>
              </div>
            ) : (
              <div style={{ padding: "2rem", color: "var(--muted)" }}>
                Select an agent run on the left to inspect its MCP tool calls, web searches, and reasoning telemetry.
              </div>
            )}
          </div>
        </div>
      ) : tab === "ai" ? (
        <div style={{ display: "grid", gridTemplateColumns: "320px 1fr", gap: "1rem" }}>
          <div style={{ border: "1px solid var(--border)", borderRadius: 6 }}>
            <div style={{ padding: "0.5rem 0.75rem", borderBottom: "1px solid var(--border)", fontWeight: 600, fontSize: "0.85rem" }}>
              AI Calls ({calls.length})
            </div>
            <div style={{ maxHeight: 600, overflow: "auto" }}>
              {calls.map((c) => (
                <div
                  key={c.dir}
                  onClick={() => setSelectedCall(c.dir)}
                  style={{
                    padding: "0.5rem 0.75rem",
                    borderBottom: "1px solid var(--border)",
                    cursor: "pointer",
                    background: selectedCall === c.dir ? "#f0ece0" : "transparent",
                    fontSize: "0.8rem",
                  }}
                >
                  <div style={{ fontWeight: 600 }}>{c.dir}</div>
                  <div style={{ color: "var(--muted)", fontSize: "0.7rem" }}>
                    {formatMeta(c.metadata)}
                  </div>
                </div>
              ))}
            </div>
          </div>

          <div style={{ border: "1px solid var(--border)", borderRadius: 6, minHeight: 600 }}>
            {selectedCall ? (
              <>
                <div style={{ display: "flex", borderBottom: "1px solid var(--border)", justifyContent: "space-between" }}>
                  <div style={{ display: "flex", flexWrap: "wrap" }}>
                    {Object.keys(callFiles).map((f) => (
                      <button
                        key={f}
                        onClick={() => setActiveFile(f)}
                        style={{
                          padding: "0.5rem 0.85rem",
                          background: activeFile === f ? "#f0ece0" : "transparent",
                          border: "none",
                          borderRight: "1px solid var(--border)",
                          cursor: "pointer",
                          fontSize: "0.8rem",
                          fontFamily: "inherit",
                        }}
                      >
                        {f}
                      </button>
                    ))}
                  </div>
                  <ViewToggle value={viewMode} onChange={setViewMode} />
                </div>
                {viewMode === "formatted" ? (
                  <FormattedView filename={activeFile} content={callFiles[activeFile] || ""} />
                ) : (
                  <pre style={{ padding: "1rem", fontSize: "0.75rem", fontFamily: "SF Mono, Cascadia Code, Fira Code, monospace", whiteSpace: "pre-wrap", wordBreak: "break-word", maxHeight: 560, overflow: "auto", margin: 0 }}>
                    {callFiles[activeFile] || ""}
                  </pre>
                )}
              </>
            ) : (
              <div style={{ padding: "2rem", color: "var(--muted)" }}>
                Select a call on the left to inspect its prompt, response, and metadata files.
              </div>
            )}
          </div>
        </div>
      ) : (
        <div style={{ display: "grid", gridTemplateColumns: "320px 1fr", gap: "1rem" }}>
          <div style={{ border: "1px solid var(--border)", borderRadius: 6 }}>
            <div style={{ padding: "0.5rem 0.75rem", borderBottom: "1px solid var(--border)", fontWeight: 600, fontSize: "0.85rem" }}>
              Agent Outputs ({agentFiles.length})
            </div>
            <div style={{ maxHeight: 600, overflow: "auto" }}>
              {agentFiles.map((f) => (
                <div
                  key={f}
                  onClick={() => setSelectedAgentFile(f)}
                  style={{
                    padding: "0.5rem 0.75rem",
                    borderBottom: "1px solid var(--border)",
                    cursor: "pointer",
                    background: selectedAgentFile === f ? "#f0ece0" : "transparent",
                    fontSize: "0.8rem",
                  }}
                >
                  {f}
                </div>
              ))}
            </div>
          </div>

          <div style={{ border: "1px solid var(--border)", borderRadius: 6, minHeight: 600 }}>
            {selectedAgentFile ? (
              <>
                <div style={{ display: "flex", justifyContent: "flex-end", borderBottom: "1px solid var(--border)", padding: "0.25rem 0.5rem" }}>
                  <ViewToggle value={viewMode} onChange={setViewMode} />
                </div>
                {viewMode === "formatted" ? (
                  <FormattedView filename={selectedAgentFile} content={agentFileContent} />
                ) : (
                  <pre style={{ padding: "1rem", fontSize: "0.75rem", fontFamily: "SF Mono, Cascadia Code, Fira Code, monospace", whiteSpace: "pre-wrap", wordBreak: "break-word", maxHeight: 560, overflow: "auto", margin: 0 }}>
                    {agentFileContent}
                  </pre>
                )}
              </>
            ) : (
              <div style={{ padding: "2rem", color: "var(--muted)" }}>
                Select an output file on the left to view its contents.
              </div>
            )}
          </div>
        </div>
      )}
    </main>
  );
}

function TabBtn({
  active,
  onClick,
  children,
}: {
  active: boolean;
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      onClick={onClick}
      style={{
        padding: "0.5rem 1rem",
        fontSize: "0.85rem",
        fontFamily: "inherit",
        background: active ? "var(--foreground)" : "transparent",
        color: active ? "var(--background)" : "var(--foreground)",
        border: "1px solid var(--border)",
        borderRadius: 4,
        cursor: "pointer",
      }}
    >
      {children}
    </button>
  );
}

function ViewToggle({
  value,
  onChange,
}: {
  value: "formatted" | "raw";
  onChange: (v: "formatted" | "raw") => void;
}) {
  const btn = (label: string, v: "formatted" | "raw") => (
    <button
      onClick={() => onChange(v)}
      style={{
        padding: "0.3rem 0.7rem",
        fontSize: "0.7rem",
        fontFamily: "inherit",
        background: value === v ? "var(--foreground)" : "transparent",
        color: value === v ? "var(--background)" : "var(--foreground)",
        border: "1px solid var(--border)",
        cursor: "pointer",
        textTransform: "uppercase",
        letterSpacing: "0.03em",
      }}
    >
      {label}
    </button>
  );
  return (
    <div style={{ display: "flex", alignItems: "center", gap: "0.3rem", padding: "0.3rem" }}>
      {btn("Formatted", "formatted")}
      {btn("Raw", "raw")}
    </div>
  );
}

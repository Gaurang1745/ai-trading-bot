import { NextResponse } from "next/server";
import { EXPERIMENTS, EXPERIMENT_IDS, dbExists, queryOne, queryAll } from "@/lib/db";

export const dynamic = "force-dynamic";

export async function GET() {
  const today = new Date().toISOString().split("T")[0];

  const items = EXPERIMENT_IDS.map((id) => {
    const cfg = EXPERIMENTS[id];
    const available = dbExists(id);
    if (!available) {
      return {
        id: cfg.id,
        name: cfg.name,
        shortName: cfg.shortName,
        subtitle: cfg.subtitle,
        provider: cfg.provider,
        strategy: cfg.strategy,
        modelBadge: cfg.modelBadge,
        available: false,
        portfolio_value: 1000000,
        cash: 1000000,
        total_pnl: 0,
        day_pnl: 0,
        trades_today: 0,
        open_count: 0,
      };
    }

    const snap = queryOne<{ total_value: number; cash_available: number; cumulative_pnl: number }>(
      `SELECT total_value, cash_available, cumulative_pnl
       FROM portfolio_snapshots WHERE mode = 'PAPER'
       ORDER BY timestamp DESC LIMIT 1`,
      [],
      id
    );
    const cashRow = queryOne<{ balance: number }>(
      "SELECT balance FROM paper_cash WHERE id = 1",
      [],
      id
    );
    const holdings = queryAll<{ quantity: number; avg_price: number }>(
      "SELECT quantity, avg_price FROM paper_holdings WHERE quantity > 0",
      [],
      id
    );
    const positions = queryAll(
      "SELECT id FROM paper_positions WHERE quantity != 0",
      [],
      id
    );
    const tradesRow = queryOne<{ cnt: number; pnl: number }>(
      `SELECT COUNT(*) as cnt, COALESCE(SUM(pnl), 0) as pnl
       FROM trades WHERE DATE(timestamp) = ? AND mode = 'PAPER' AND status = 'COMPLETE'`,
      [today],
      id
    );

    const cashFallback = cashRow?.balance ?? 1000000;
    const costBasis = holdings.reduce((s, h) => s + h.quantity * h.avg_price, 0);

    return {
      id: cfg.id,
      name: cfg.name,
      shortName: cfg.shortName,
      subtitle: cfg.subtitle,
      provider: cfg.provider,
      strategy: cfg.strategy,
      modelBadge: cfg.modelBadge,
      available: true,
      portfolio_value: snap ? snap.total_value : cashFallback + costBasis,
      cash: snap ? snap.cash_available : cashFallback,
      total_pnl: snap?.cumulative_pnl ?? 0,
      day_pnl: tradesRow?.pnl ?? 0,
      trades_today: tradesRow?.cnt ?? 0,
      open_count: holdings.length + positions.length,
    };
  });

  return NextResponse.json(items);
}

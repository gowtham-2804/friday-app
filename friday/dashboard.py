"""Legacy browser dashboard writer.

The dashboard now lives in the FRIDAY app window, but this regenerates the
standalone dashboard.html for anyone who still opens it in a browser.
"""

from __future__ import annotations

from datetime import datetime

from .config import Config
from .db import DB
from .heartbeat import is_alive
from .models import Market


def write(cfg: Config, db: DB, engine) -> str:

    alive = is_alive(db)
    # Always render every market, so CRYPTO is visible even when empty.
    sections = []
    for m in Market:
        broker = engine.brokers.get(m)
        positions = broker.get_positions() if broker is not None else {}
        prices = db.last_prices(m.value)
        if positions:
            rows = "".join(
                f"<tr><td>{m.value}</td><td>{sym}</td><td>{p.qty:g}</td><td>{p.avg_price:.2f}</td>"
                f"<td>{prices.get(sym, float('nan')):.2f}</td>"
                f"<td>{p.qty * (prices[sym] - p.avg_price):+.2f}</td></tr>"
                if sym in prices else
                f"<tr><td>{m.value}</td><td>{sym}</td><td>{p.qty:g}</td><td>{p.avg_price:.2f}</td>"
                f"<td>-</td><td>-</td></tr>"
                for sym, p in positions.items())
            sections.append(f"<h3>{m.value}</h3>\n"
                            f"<table><tr><th>Symbol</th><th>Qty</th><th>Avg</th>"
                            f"<th>Last</th><th>Unrealised</th></tr>{rows}</table>")
        else:
            sections.append(f"<h3>{m.value}</h3>\n"
                            f"<p class='muted'>no open positions</p>")

    orders_html = "".join(
        f"<tr><td>{str(r[1])[5:16].replace('T', ' ')}</td><td>{r[2]} {r[4].upper()} {r[5]} x "
        f"{r[3]} @ {r[6]:.2f}</td><td>{r[8]}</td><td>{str(r[9] or '')[:70]}</td></tr>"
        for r in db.recent("orders", 15))

    positions_html = "\n".join(sections)

    status = ("FRIDAY running" if alive else "FRIDAY NOT running")
    kill = "kill switch ON" if engine.kill_switch else "kill switch off"
    halt = "risk halt YES" if engine.halted else "risk halt no"
    updated = datetime.now().strftime("%d %b %H:%M")

    html = f"""<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="60"><title>FRIDAY dashboard</title>
<style>
body{{font-family:system-ui,Segoe UI,sans-serif;margin:0;padding:16px;background:#fafafa;color:#222}}
h1{{margin:0 0 4px}} .muted,small{{color:#888}}
.card{{border:1px solid #ddd;background:#fff;border-radius:10px;padding:14px;margin:12px 0;max-width:1100px}}
table{{border-collapse:collapse;width:100%;font-size:14px}}
th,td{{text-align:left;padding:6px 10px;border-bottom:1px solid #8883}} th{{background:#eee}}
.warn{{background:#b45309;color:#fff;padding:10px 14px;border-radius:8px;max-width:1100px}}
@media(prefers-color-scheme:dark){{body{{background:#16181c;color:#e6e6e6}}.card{{background:#1e2127;border-color:#2e323a}}}}
</style></head><body>
<h1>FRIDAY</h1>
<div class="muted">Updated {updated} | {status} | {kill} | {halt} | paper mode</div>
{"<div class='warn'><b>FRIDAY is NOT running.</b> Start it with <code>python main.py run</code>.</div>" if not alive else ""}
<div class="card"><h2>Open paper positions</h2>
<table><tr><th>Market</th><th>Symbol</th><th>Qty</th><th>Avg</th><th>Last</th><th>Unrealised</th></tr>
{positions_html}</table></div>
<div class="card"><h2>Recent orders</h2>
<table><tr><th>When</th><th>Order</th><th>Status</th><th>Reason</th></tr>
{orders_html or "<tr><td colspan=4 class='muted'>none yet</td></tr>"}</table></div>
<p class="muted">Paper trading only. Nothing here is investment advice.</p>
</body></html>"""
    with open("dashboard.html", "w", encoding="utf-8") as f:
        f.write(html)
    return "dashboard.html written"

"""Self-contained HTML5 execution report generator (XSS-safe, print-ready)."""

from __future__ import annotations

from datetime import datetime
import html
from pathlib import Path

from ssh_updater.domain.models import RunLogEntry
from ssh_updater.domain.package_diff import format_package_diffs


def export_logs_html(
    entries: list[RunLogEntry],
    dest_path: Path,
    title: str = "SSH Server Updater — Execution Report",
) -> int:
    """Render run logs to a self-contained HTML file and return the row count."""
    total = len(entries)
    succeeded = sum(1 for e in entries if e.success)
    upgraded = sum(1 for e in entries if e.success and e.upgraded)
    reboot_req = sum(1 for e in entries if e.reboot_required)
    failed = sum(1 for e in entries if not e.success and e.status != "cancelled")
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    rows_html: list[str] = []
    for entry in entries:
        if entry.reboot_required:
            badge_cls = "badge-warn"
        elif not entry.success and entry.status != "cancelled":
            badge_cls = "badge-err"
        elif entry.upgraded or entry.success:
            badge_cls = "badge-ok"
        else:
            badge_cls = "badge-muted"

        formatted_pkgs = format_package_diffs(entry.packages, entry.distro) if entry.packages else []
        pkgs_html = (
            "<br>".join(html.escape(p) for p in formatted_pkgs)
            if formatted_pkgs
            else "-"
        )
        reboot_label = "YES" if entry.reboot_required else "No"
        if entry.reboot_packages:
            reboot_label += " (" + html.escape(", ".join(entry.reboot_packages)) + ")"

        err_block = (
            f"<div class='err-note'>{html.escape(entry.error_message)}</div>"
            if entry.error_message
            else ""
        )
        output_text = html.escape(entry.output_log or "(no output captured)")

        rows_html.append(
            "<tr>"
            f"<td class='mono'>{html.escape(entry.started_at)}</td>"
            f"<td><strong>{html.escape(entry.alias)}</strong></td>"
            f"<td>{html.escape(entry.action)}</td>"
            f"<td><span class='badge {badge_cls}'>{html.escape(entry.status)}</span>{err_block}</td>"
            f"<td>{entry.updates_found}</td>"
            f"<td class='mono pkgs'>{pkgs_html}</td>"
            f"<td>{reboot_label}</td>"
            f"<td class='mono'>{entry.duration_sec:.1f}s</td>"
            "<td>"
            "<details><summary>Output</summary>"
            f"<pre>{output_text}</pre>"
            "</details>"
            "</td>"
            "</tr>"
        )

    body_rows = "\n".join(rows_html) if rows_html else (
        "<tr><td colspan='9' class='empty'>No run logs matched the filter.</td></tr>"
    )

    document = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  :root {{
    --bg: #0f172a; --card: #1e293b; --border: #334155;
    --fg: #f8fafc; --muted: #94a3b8;
    --ok: #22c55e; --warn: #f59e0b; --err: #ef4444; --info: #38bdf8;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 24px; background: var(--bg); color: var(--fg); font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; }}
  .wrap {{ max-width: 1280px; margin: 0 auto; }}
  header {{ display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 12px; margin-bottom: 18px; }}
  h1 {{ margin: 0; font-size: 22px; }}
  .meta {{ color: var(--muted); font-size: 13px; }}
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 20px; }}
  .kpi {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }}
  .kpi-label {{ color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }}
  .kpi-val {{ font-size: 26px; font-weight: 700; margin-top: 4px; }}
  .table-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ padding: 10px 12px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }}
  th {{ color: var(--muted); font-weight: 600; background: rgba(15, 23, 42, 0.55); }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12px; }}
  .pkgs {{ max-width: 300px; word-break: break-word; }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-weight: 600; font-size: 11px; }}
  .badge-ok {{ background: rgba(34,197,94,.16); color: var(--ok); }}
  .badge-warn {{ background: rgba(245,158,11,.16); color: var(--warn); }}
  .badge-err {{ background: rgba(239,68,68,.16); color: var(--err); }}
  .badge-muted {{ background: rgba(148,163,184,.16); color: var(--muted); }}
  .err-note {{ color: var(--err); font-size: 12px; margin-top: 4px; }}
  details summary {{ cursor: pointer; color: var(--info); font-weight: 600; }}
  pre {{ background: #020617; color: #e2e8f0; padding: 10px; border-radius: 6px; max-width: 480px; max-height: 240px; overflow: auto; white-space: pre-wrap; margin: 6px 0 0; font-size: 11px; }}
  .empty {{ text-align: center; color: var(--muted); padding: 28px; }}
  @media print {{
    body {{ background: #fff; color: #111827; padding: 8px; }}
    .kpi, .table-card {{ background: #fff; border-color: #d1d5db; }}
    th {{ background: #f3f4f6; color: #374151; }}
    pre {{ background: #f8fafc; color: #111827; border: 1px solid #e5e7eb; }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>{html.escape(title)}</h1>
    <div class="meta">Generated: {html.escape(generated_at)} &bull; Rows: {total}</div>
  </header>
  <section class="kpis">
    <div class="kpi"><div class="kpi-label">Total Runs</div><div class="kpi-val">{total}</div></div>
    <div class="kpi"><div class="kpi-label">Succeeded</div><div class="kpi-val" style="color:var(--ok)">{succeeded}</div></div>
    <div class="kpi"><div class="kpi-label">Upgraded</div><div class="kpi-val" style="color:var(--info)">{upgraded}</div></div>
    <div class="kpi"><div class="kpi-label">Needs Reboot</div><div class="kpi-val" style="color:var(--warn)">{reboot_req}</div></div>
    <div class="kpi"><div class="kpi-label">Failed</div><div class="kpi-val" style="color:var(--err)">{failed}</div></div>
  </section>
  <section class="table-card">
    <table>
      <thead>
        <tr>
          <th>Time</th><th>Alias</th><th>Action</th><th>Status</th>
          <th>Updates</th><th>Packages</th><th>Reboot</th><th>Duration</th><th>Log</th>
        </tr>
      </thead>
      <tbody>
        {body_rows}
      </tbody>
    </table>
  </section>
</div>
</body>
</html>
"""
    out = Path(dest_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(document, encoding="utf-8")
    return total

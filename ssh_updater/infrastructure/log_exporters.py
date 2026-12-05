"""Run log exporters (CSV, TXT, and self-contained HTML5 reports)."""

import csv
from pathlib import Path

from ssh_updater.domain.models import RunLogEntry
from ssh_updater.infrastructure.report_html import export_logs_html as render_logs_html

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_csv_cell(value: object) -> object:
    """Neutralize spreadsheet formula prefixes (=, +, -, @, tab, CR) in CSV string cells."""
    if isinstance(value, str):
        stripped = value.lstrip(" ")
        if value.startswith(_CSV_FORMULA_PREFIXES) or stripped.startswith(_CSV_FORMULA_PREFIXES):
            return "'" + value
    return value


def export_logs_csv(entries: list[RunLogEntry], dest_path: Path) -> int:
    """Export run log entries to a UTF-8 CSV file and return the exported row count."""
    out = Path(dest_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "id",
                "batch_id",
                "alias",
                "action",
                "started_at",
                "finished_at",
                "duration_sec",
                "status",
                "success",
                "updates_found",
                "upgraded",
                "reboot_required",
                "reboot_packages",
                "error_message",
                "output_log",
            ]
        )
        for e in entries:
            row = [
                e.id,
                e.batch_id,
                e.alias,
                e.action,
                e.started_at,
                e.finished_at,
                e.duration_sec,
                e.status,
                int(e.success),
                e.updates_found,
                int(e.upgraded),
                int(e.reboot_required),
                ", ".join(e.reboot_packages),
                e.error_message,
                e.output_log,
            ]
            writer.writerow([sanitize_csv_cell(v) for v in row])
    return len(entries)


def export_logs_txt(entries: list[RunLogEntry], dest_path: Path) -> int:
    """Export run log entries to a human-readable UTF-8 text report."""
    out = Path(dest_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    blocks: list[str] = []
    for e in entries:
        header = [
            f"=== Run #{e.id} | {e.alias} | {e.action.upper()} | {e.status} ===",
            f"Started: {e.started_at} | Finished: {e.finished_at} | Duration: {e.duration_sec:.2f}s",
            f"Updates: {e.updates_found} | Reboot Required: {'YES' if e.reboot_required else 'No'}",
        ]
        if e.reboot_packages:
            header.append(f"Reboot Packages: {', '.join(e.reboot_packages)}")
        if e.error_message:
            header.append(f"Error: {e.error_message}")
        header.append(e.output_log.rstrip() if e.output_log else "(no output)")
        blocks.append("\n".join(header))
    out.write_text("\n\n".join(blocks) + ("\n" if blocks else ""), encoding="utf-8")
    return len(entries)


def export_logs_html(
    entries: list[RunLogEntry],
    dest_path: Path,
    title: str = "SSH Server Updater — Execution Report",
) -> int:
    """Export run log entries to a self-contained HTML5 report."""
    return render_logs_html(entries, dest_path, title=title)

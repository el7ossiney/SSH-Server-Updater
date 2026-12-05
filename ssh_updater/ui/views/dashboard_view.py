"""Dashboard view for server inventory CRUD, filtering, and live terminal output."""

import tkinter as tk
from tkinter import messagebox, ttk
from typing import Callable

from ssh_updater.domain.distros import get_distro
from ssh_updater.domain.models import ServerRunResult, ServerTarget
from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.infrastructure.ssh_config_parser import (
    SshConfigHost,
    format_endpoint_summary,
    parse_ssh_config_hosts,
)
from ssh_updater.ui.dialogs import ImportSshConfigDialog, ManageGroupsDialog, ServerDialog
from ssh_updater.ui.theme import (
    ACCENT_INFO,
    ACCENT_WARNING,
    BG_CANVAS,
    BG_SURFACE,
    BG_TERMINAL,
    BG_WARNING,
    BORDER,
    FG_ERROR,
    FG_INFO,
    FG_MUTED,
    FG_PRIMARY,
    FG_SECONDARY,
    FG_SUCCESS,
    FG_WARNING,
    FONT_MONO,
    FONT_SECTION,
    FONT_SMALL,
    make_button,
    make_card,
    make_entry,
)
from ssh_updater.ui.views import attach_tree_context_menu, configure_tree_tags, copy_text_widget


class DashboardView:
    """Manages Dashboard server table, filters, CRUD modals, and live terminal."""

    def __init__(
        self,
        parent: tk.Frame,
        root: tk.Tk,
        db: DatabaseStore,
        is_running: Callable[[], bool],
        on_selection_changed: Callable[[], None],
        set_banner: Callable[[str, str, str, str], None],
        update_kpis: Callable[[], None],
        batch_actions: dict[str, Callable[[], None]],
        server_actions: dict[str, Callable[[str], None]] | None = None,
    ) -> None:
        self.root = root
        self.db = db
        self._is_running = is_running
        self._on_selection_changed = on_selection_changed
        self._set_banner = set_banner
        self._update_kpis = update_kpis
        self._batch_actions = batch_actions
        self._server_actions = server_actions or {}

        self.servers: list[ServerTarget] = []
        self.row_by_alias: dict[str, str] = {}
        self._ssh_hosts_by_alias: dict[str, SshConfigHost] = {}
        self.var_group_filter = tk.StringVar(value="All Groups")
        self.var_server_search = tk.StringVar(value="")
        self.var_status_filter = tk.StringVar(value="All")
        self.var_ssh_meta = tk.StringVar(value="Select a server to inspect ~/.ssh/config endpoint & ProxyJump details.")

        self._build(parent)

    def _build(self, parent: tk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        toolbar = make_card(parent, padx=14, pady=10, bg=BG_SURFACE)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        toolbar.grid_columnconfigure(0, weight=1)

        row1 = tk.Frame(toolbar, bg=BG_SURFACE)
        row1.grid(row=0, column=0, sticky="ew")

        self.btn_run = make_button(
            row1, "Run All", lambda: self._batch_actions["run_all"](), variant="primary", padx=14, pady=6
        )
        self.btn_run.pack(side="left", padx=(0, 6))

        self.btn_check_only = make_button(
            row1, "Check Only", lambda: self._batch_actions["check_only"](), padx=12, pady=6
        )
        self.btn_check_only.pack(side="left", padx=(0, 6))

        self.btn_run_selected = make_button(
            row1, "Run Selected", lambda: self._batch_actions["run_selected"](), padx=12, pady=6
        )
        self.btn_run_selected.configure(state="disabled")
        self.btn_run_selected.pack(side="left", padx=(0, 6))

        self.btn_test_conn = make_button(
            row1, "Test Connection", lambda: self._batch_actions["test_conn"](), padx=12, pady=6
        )
        self.btn_test_conn.configure(state="disabled")
        self.btn_test_conn.pack(side="left", padx=(0, 6))

        self.btn_stop = make_button(row1, "Stop", lambda: self._batch_actions["stop"](), padx=12, pady=6)
        self.btn_stop.configure(state="disabled")
        self.btn_stop.pack(side="left")

        group_box = tk.Frame(row1, bg=BG_SURFACE)
        group_box.pack(side="right")
        tk.Label(group_box, text="Group:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.combo_group_filter = ttk.Combobox(
            group_box,
            textvariable=self.var_group_filter,
            values=["All Groups"],
            state="readonly",
            style="Modern.TCombobox",
            width=16,
        )
        self.combo_group_filter.pack(side="left", padx=(0, 6))
        self.combo_group_filter.bind("<<ComboboxSelected>>", lambda _e: self._on_group_filter_changed())

        self.btn_manage_groups = make_button(
            group_box, "Groups", self._on_manage_groups, padx=10, pady=5
        )
        self.btn_manage_groups.pack(side="left")

        row2 = tk.Frame(toolbar, bg=BG_SURFACE)
        row2.grid(row=1, column=0, sticky="ew", pady=(8, 0))

        self.btn_add = make_button(row2, "+ Add Server", self._on_add_server, padx=12, pady=5)
        self.btn_add.pack(side="left", padx=(0, 6))

        self.btn_import_ssh = make_button(
            row2, "Import SSH Config", self._on_import_ssh_config, padx=12, pady=5
        )
        self.btn_import_ssh.pack(side="left", padx=(0, 6))

        self.btn_edit = make_button(row2, "Edit", self._on_edit_server, padx=12, pady=5)
        self.btn_edit.configure(state="disabled")
        self.btn_edit.pack(side="left", padx=(0, 6))

        self.btn_delete = make_button(row2, "Delete", self._on_delete_server, padx=12, pady=5)
        self.btn_delete.configure(state="disabled")
        self.btn_delete.pack(side="left")

        self.btn_reboot = make_button(
            row2,
            "Reboot Selected",
            lambda: self._batch_actions["reboot_selected"](),
            variant="danger",
            padx=12,
            pady=5,
        )
        self.btn_reboot.configure(state="disabled")
        self.btn_reboot.pack(side="right")

        self.btn_rolling_reboot = make_button(
            row2,
            "Rolling Reboot",
            lambda: self._batch_actions["rolling_reboot"](),
            variant="secondary",
            padx=12,
            pady=5,
        )
        self.btn_rolling_reboot.configure(state="disabled")
        self.btn_rolling_reboot.pack(side="right", padx=(0, 6))

        row3 = tk.Frame(toolbar, bg=BG_SURFACE)
        row3.grid(row=2, column=0, sticky="ew", pady=(8, 0))

        tk.Label(row3, text="Search:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.entry_server_search = make_entry(row3, self.var_server_search, width=24)
        self.entry_server_search.pack(side="left", ipady=3, padx=(0, 14))
        self.entry_server_search.bind("<KeyRelease>", lambda _e: self.reload_servers_table())

        tk.Label(row3, text="Status:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.combo_status_filter = ttk.Combobox(
            row3,
            textvariable=self.var_status_filter,
            values=("All", "Needs Reboot", "Failed", "Up to date", "Updates Available", "Pending"),
            state="readonly",
            style="Modern.TCombobox",
            width=18,
        )
        self.combo_status_filter.pack(side="left")
        self.combo_status_filter.bind("<<ComboboxSelected>>", lambda _e: self.reload_servers_table())

        tk.Label(
            row3,
            text="Tip: Ctrl/Shift+Click to multi-select servers",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
        ).pack(side="right")

        paned = tk.PanedWindow(
            parent,
            orient="vertical",
            bg=BG_CANVAS,
            sashwidth=7,
            sashrelief="flat",
            bd=0,
        )
        paned.grid(row=1, column=0, sticky="nsew")

        table_card = make_card(paned, padx=12, pady=10, bg=BG_SURFACE)
        table_card.grid_rowconfigure(1, weight=1)
        table_card.grid_columnconfigure(0, weight=1)

        tk.Label(
            table_card,
            text="Configured Servers",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", pady=(0, 6))

        tree_wrap = tk.Frame(table_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        tree_wrap.grid(row=1, column=0, sticky="nsew")
        tree_wrap.grid_rowconfigure(0, weight=1)
        tree_wrap.grid_columnconfigure(0, weight=1)

        cols = ("alias", "group", "distro", "enabled", "status", "updates", "reboot", "last_run")
        self.tree = ttk.Treeview(
            tree_wrap,
            columns=cols,
            show="headings",
            style="Modern.Treeview",
            selectmode="extended",
        )
        headings = [
            ("alias", "Alias", 130, 95, "w", False),
            ("group", "Group", 100, 75, "w", False),
            ("distro", "Distro", 105, 85, "w", False),
            ("enabled", "Auto", 55, 50, "center", False),
            ("status", "Status", 205, 140, "w", True),
            ("updates", "Updates", 105, 85, "w", False),
            ("reboot", "Reboot Required", 185, 130, "w", True),
            ("last_run", "Last Run", 140, 120, "w", False),
        ]
        for col_id, text, width, minw, anchor, stretch in headings:
            self.tree.heading(col_id, text=text, anchor=anchor)
            self.tree.column(col_id, width=width, minwidth=minw, anchor=anchor, stretch=stretch)

        configure_tree_tags(self.tree)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._on_selection_changed())
        self.tree.bind("<Double-1>", lambda _e: self._on_edit_server())
        attach_tree_context_menu(self.tree, self._build_context_menu_items)

        tree_scroll = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview, style="Vertical.TScrollbar")
        tree_scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=tree_scroll.set)

        tk.Label(
            table_card,
            textvariable=self.var_ssh_meta,
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
            anchor="w",
        ).grid(row=2, column=0, sticky="ew", pady=(6, 0))

        term_card = make_card(paned, padx=12, pady=10, bg=BG_SURFACE)
        term_card.grid_rowconfigure(1, weight=1)
        term_card.grid_columnconfigure(0, weight=1)

        term_hdr = tk.Frame(term_card, bg=BG_SURFACE)
        term_hdr.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        tk.Label(term_hdr, text="Live Output", bg=BG_SURFACE, fg=FG_PRIMARY, font=FONT_SECTION).pack(
            side="left"
        )
        make_button(term_hdr, "Clear", self.clear_log, variant="ghost", padx=10, pady=3).pack(
            side="right"
        )
        make_button(
            term_hdr,
            "Copy",
            lambda: copy_text_widget(self.root, self.log_text, self._set_banner),
            variant="ghost",
            padx=10,
            pady=3,
        ).pack(side="right", padx=(0, 6))

        term_wrap = tk.Frame(term_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        term_wrap.grid(row=1, column=0, sticky="nsew")
        term_wrap.grid_rowconfigure(0, weight=1)
        term_wrap.grid_columnconfigure(0, weight=1)

        self.log_text = tk.Text(
            term_wrap,
            bg=BG_TERMINAL,
            fg="#e2e8f0",
            font=FONT_MONO,
            wrap="word",
            state="disabled",
            borderwidth=0,
            highlightthickness=0,
            padx=10,
            pady=8,
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")

        term_scroll = ttk.Scrollbar(
            term_wrap, orient="vertical", command=self.log_text.yview, style="Vertical.TScrollbar"
        )
        term_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=term_scroll.set)

        self.log_text.tag_configure("info", foreground=FG_INFO)
        self.log_text.tag_configure("success", foreground=FG_SUCCESS)
        self.log_text.tag_configure("warning", foreground=FG_WARNING)
        self.log_text.tag_configure("error", foreground=FG_ERROR)
        self.log_text.tag_configure("normal", foreground="#e2e8f0")

        paned.add(table_card, minsize=180, stretch="always")
        paned.add(term_card, minsize=160, stretch="always")

    def _build_context_menu_items(self, iid: str) -> list[tuple[str, Callable[[], None]] | None]:
        values = self.tree.item(iid, "values")
        if not values:
            return []
        alias = str(values[0])
        items: list[tuple[str, Callable[[], None]] | None] = []
        if "open_terminal" in self._server_actions:
            items.append(("Open SSH Terminal", lambda a=alias: self._server_actions["open_terminal"](a)))
        if not self._is_running():
            items.append(("Test Connection", lambda: self._batch_actions["test_conn"]()))
            items.append(("Run Selected", lambda: self._batch_actions["run_selected"]()))
        if "inspect_services" in self._server_actions:
            items.append(("Inspect Services...", lambda a=alias: self._server_actions["inspect_services"](a)))
        if "inspect_docker" in self._server_actions:
            items.append(("Inspect Docker...", lambda a=alias: self._server_actions["inspect_docker"](a)))
        if "file_transfer" in self._server_actions:
            items.append(("Transfer File (SCP)...", lambda a=alias: self._server_actions["file_transfer"](a)))
        items.append(None)
        if not self._is_running():
            items.append(("Edit Server", self._on_edit_server))
        if "copy_alias" in self._server_actions:
            items.append(("Copy Alias", lambda a=alias: self._server_actions["copy_alias"](a)))
        return items

    def _on_group_filter_changed(self) -> None:
        selected_group = self.var_group_filter.get()
        self.btn_run.configure(text="Run All" if selected_group == "All Groups" else "Run Group")
        self.reload_servers_table()

    def refresh_servers_snapshot(self) -> None:
        selected_group = self.var_group_filter.get()
        group_arg = None if selected_group == "All Groups" else selected_group
        self.servers = self.db.list_servers(only_enabled=False, group_name=group_arg)

    def filtered_enabled_targets(self) -> list[ServerTarget]:
        selected_group = self.var_group_filter.get()
        group_arg = None if selected_group == "All Groups" else selected_group
        return self.db.list_servers(only_enabled=True, group_name=group_arg)

    def selected_servers(self) -> list[ServerTarget]:
        sel = self.tree.selection()
        if not sel:
            return []
        by_alias = {s.alias: s for s in self.servers}
        picked: list[ServerTarget] = []
        for item_id in sel:
            values = self.tree.item(item_id, "values")
            if values:
                srv = by_alias.get(str(values[0]))
                if srv is not None:
                    picked.append(srv)
        return picked

    def selected_server(self) -> ServerTarget | None:
        picked = self.selected_servers()
        return picked[0] if len(picked) == 1 else None

    def append_log(self, text: str, tag: str = "normal") -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert(tk.END, text, tag)
        self.log_text.see(tk.END)
        self.log_text.configure(state="disabled")

    def clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state="disabled")

    def ssh_endpoint_for(self, alias: str) -> str:
        host = self._ssh_hosts_by_alias.get(alias)
        return format_endpoint_summary(host) if host is not None else ""

    def reload_servers_table(self) -> None:
        try:
            self._ssh_hosts_by_alias = {h.alias: h for h in parse_ssh_config_hosts()}
        except Exception:
            self._ssh_hosts_by_alias = {}
        groups = ["All Groups", *self.db.list_groups()]
        self.combo_group_filter.configure(values=groups)
        selected_group = self.var_group_filter.get()
        if selected_group not in groups:
            selected_group = "All Groups"
            self.var_group_filter.set("All Groups")
        self.btn_run.configure(text="Run All" if selected_group == "All Groups" else "Run Group")

        self.refresh_servers_snapshot()
        search_q = self.var_server_search.get().strip().lower()
        status_filter = self.var_status_filter.get()

        for item_id in self.tree.get_children():
            self.tree.delete(item_id)
        self.row_by_alias.clear()

        for srv in self.servers:
            if search_q:
                haystack = " ".join(
                    [srv.alias, srv.group_name, srv.distro, srv.notes, srv.last_status]
                ).lower()
                if search_q not in haystack:
                    continue

            distro_label = get_distro(srv.distro).short_label
            enabled_label = "Yes" if srv.enabled else "No"
            if srv.last_status:
                status_text = (
                    "Updates available (check only)"
                    if srv.last_status == "updates_available"
                    else srv.last_status
                )
                updates_text = str(srv.last_updates)
                if srv.last_reboot_required:
                    pkgs = ", ".join(srv.last_reboot_packages)
                    reboot_text = f"YES ({pkgs})" if pkgs else "YES"
                    tag = "reboot"
                elif "error" in srv.last_status or "failed" in srv.last_status:
                    reboot_text = "-"
                    tag = "error"
                elif srv.last_status == "cancelled":
                    reboot_text = "-"
                    tag = "cancelled"
                elif srv.last_status == "updates_available":
                    reboot_text = "No"
                    tag = "updates"
                elif srv.last_status == "upgraded":
                    reboot_text = "No"
                    tag = "upgraded"
                else:
                    reboot_text = "No"
                    tag = "uptodate"
            else:
                status_text = "Pending" if srv.enabled else "Disabled"
                updates_text = "-"
                reboot_text = "-"
                tag = "pending"

            if status_filter == "Needs Reboot" and not srv.last_reboot_required:
                continue
            if status_filter == "Failed" and tag != "error":
                continue
            if status_filter == "Up to date" and tag not in ("uptodate", "upgraded"):
                continue
            if status_filter == "Updates Available" and srv.last_status != "updates_available":
                continue
            if status_filter == "Pending" and tag != "pending":
                continue

            item_id = self.tree.insert(
                "",
                tk.END,
                values=(
                    srv.alias,
                    srv.group_name,
                    distro_label,
                    enabled_label,
                    status_text,
                    updates_text,
                    reboot_text,
                    srv.last_run_at or "-",
                ),
                tags=(tag,),
            )
            self.row_by_alias[srv.alias] = item_id

        self._update_kpis()
        if not self.servers and selected_group == "All Groups":
            self._set_banner(
                "No servers saved yet. Click '+ Add Server' or 'Import SSH Config' to get started.",
                BG_WARNING,
                FG_WARNING,
                ACCENT_WARNING,
            )
        elif not self._is_running():
            enabled_count = sum(1 for s in self.servers if s.enabled)
            self._set_banner(
                f"Showing {len(self.servers)} server(s) ({enabled_count} enabled) — ready.",
                BG_SURFACE,
                FG_SECONDARY,
                ACCENT_INFO,
            )

        self._on_selection_changed()

    def refresh_buttons(self, running: bool, run_results: dict[str, ServerRunResult]) -> None:
        if running:
            for btn in (
                self.btn_run,
                self.btn_check_only,
                self.btn_run_selected,
                self.btn_test_conn,
                self.btn_manage_groups,
                self.btn_import_ssh,
                self.btn_add,
                self.btn_edit,
                self.btn_delete,
                self.btn_reboot,
                self.btn_rolling_reboot,
            ):
                btn.configure(state="disabled")
            self.btn_stop.configure(state="normal")
            self.combo_group_filter.configure(state="disabled")
            return

        self.btn_run.configure(state="normal")
        self.btn_check_only.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.combo_group_filter.configure(state="readonly")
        self.btn_manage_groups.configure(state="normal")
        self.btn_import_ssh.configure(state="normal")
        self.btn_add.configure(state="normal")

        selected_list = self.selected_servers()
        single_selected = selected_list[0] if len(selected_list) == 1 else None
        if single_selected is not None:
            ep = self.ssh_endpoint_for(single_selected.alias)
            self.var_ssh_meta.set(
                f"SSH Target [{single_selected.alias}]: {ep}" if ep else f"SSH Target [{single_selected.alias}]: (no ~/.ssh/config metadata)"
            )
        elif len(selected_list) > 1:
            self.var_ssh_meta.set(f"Selected {len(selected_list)} servers.")
        else:
            self.var_ssh_meta.set("Select a server to inspect ~/.ssh/config endpoint & ProxyJump details.")
        single_state = "normal" if single_selected else "disabled"
        self.btn_run_selected.configure(state="normal" if selected_list else "disabled")
        self.btn_test_conn.configure(state=single_state)
        self.btn_edit.configure(state=single_state)
        self.btn_delete.configure(state=single_state)

        can_reboot = bool(
            single_selected
            and (
                (single_selected.alias in run_results and run_results[single_selected.alias].reboot_required)
                or single_selected.last_reboot_required
            )
        )
        self.btn_reboot.configure(state="normal" if can_reboot else "disabled")
        any_reboot = any(
            (s.alias in run_results and run_results[s.alias].reboot_required) or s.last_reboot_required
            for s in self.servers
        )
        self.btn_rolling_reboot.configure(state="normal" if any_reboot else "disabled")

    def _on_manage_groups(self) -> None:
        if self._is_running():
            return
        dlg = ManageGroupsDialog(self.root, self.db)
        self.root.wait_window(dlg)
        self.reload_servers_table()

    def _on_import_ssh_config(self) -> None:
        if self._is_running():
            return
        discovered = parse_ssh_config_hosts()
        if not discovered:
            messagebox.showinfo(
                "No Hosts Found",
                "No concrete Host aliases were found in ~/.ssh/config.",
            )
            return

        existing_aliases = {s.alias for s in self.db.list_servers(only_enabled=False)}
        dlg = ImportSshConfigDialog(
            self.root,
            discovered=discovered,
            existing_aliases=existing_aliases,
            existing_groups=self.db.list_groups(),
        )
        self.root.wait_window(dlg)
        if not dlg.result:
            return

        added = 0
        for alias, sudo_pw, distro_key, group_name in dlg.result:
            try:
                self.db.add_server(
                    alias=alias,
                    sudo_password=sudo_pw,
                    enabled=True,
                    distro=distro_key,
                    group_name=group_name,
                )
                added += 1
            except ValueError:
                continue
        self.reload_servers_table()
        if added > 0:
            self.append_log(f"[IMPORT] Added {added} server(s) from ~/.ssh/config.\n", "info")

    def _on_add_server(self) -> None:
        if self._is_running():
            return
        dlg = ServerDialog(self.root, existing=None, existing_groups=self.db.list_groups())
        self.root.wait_window(dlg)
        if dlg.result is None:
            return
        res = dlg.result
        try:
            self.db.add_server(
                alias=res.alias,
                sudo_password=res.sudo_password or "",
                enabled=res.enabled,
                notes=res.notes,
                distro=res.distro,
                group_name=res.group_name,
                autoremove=res.autoremove,
                security_only=res.security_only,
                health_check_cmd=res.health_check_cmd,
                pre_update_cmd=res.pre_update_cmd,
                exclude_packages=res.exclude_packages,
                tls_endpoints=res.tls_endpoints,
            )
            self.reload_servers_table()
        except Exception as exc:
            messagebox.showerror("Cannot Add Server", str(exc))

    def _on_edit_server(self) -> None:
        if self._is_running():
            return
        selected = self.selected_server()
        if selected is None or selected.id is None:
            return
        dlg = ServerDialog(self.root, existing=selected, existing_groups=self.db.list_groups())
        self.root.wait_window(dlg)
        if dlg.result is None:
            return
        res = dlg.result
        try:
            self.db.update_server(
                server_id=selected.id,
                alias=res.alias,
                sudo_password=res.sudo_password,
                enabled=res.enabled,
                notes=res.notes,
                distro=res.distro,
                group_name=res.group_name,
                autoremove=res.autoremove,
                security_only=res.security_only,
                health_check_cmd=res.health_check_cmd,
                pre_update_cmd=res.pre_update_cmd,
                exclude_packages=res.exclude_packages,
                tls_endpoints=res.tls_endpoints,
            )
            self.reload_servers_table()
        except Exception as exc:
            messagebox.showerror("Cannot Update Server", str(exc))

    def _on_delete_server(self) -> None:
        if self._is_running():
            return
        selected = self.selected_server()
        if selected is None or selected.id is None:
            return
        if not messagebox.askyesno("Delete Server", f"Delete server '{selected.alias}' from SQLite?"):
            return
        self.db.delete_server(selected.id)
        self.reload_servers_table()

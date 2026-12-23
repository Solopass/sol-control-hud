"""Tkinter desktop GUI for SOL Workspace Hygiene (extracted from workspace_hygiene.py)."""
from __future__ import annotations

import os
import queue
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from . import git_history


def launch_gui(workspace: Path) -> int:
    from .workspace_hygiene import (
        DEFAULT_WORKSPACE,
        SCRIPTS,
        SCRIPT_MAP,
        _run_script,
        batch_commit_gitignore,
        find_gitignore_only_repos,
        get_file_diff_preview,
        get_repo_git_details,
        git_commit_selected,
        git_create_or_switch_branch,
        git_merge_branch,
        git_push_all_ready,
        git_safe_pull,
        git_safe_push,
        init_allowlist_file,
        list_git_repos_chronological,
        load_latest_snapshot,
    )
    git_history.in_window = True
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    BG = "#0e131a"
    CARD = "#161e29"
    PANEL = "#111822"
    BORDER = "#243041"
    FG = "#e6edf3"
    DIM = "#8b9bb0"
    CYAN = "#38bdf8"
    GREEN = "#34d399"
    AMBER = "#fbbf24"
    RED = "#f87171"

    root = tk.Tk()
    root.title("SOL Workspace Hygiene — Python Runner")
    root.geometry("1120x740")
    root.minsize(860, 560)
    root.configure(bg=BG)

    msg_queue: queue.Queue[tuple[str, str]] = queue.Queue()
    stop_event = threading.Event()
    worker_ref: dict[str, threading.Thread | None] = {"thread": None}
    run_started: dict[str, float] = {"at": 0.0}
    selected_id = tk.StringVar(value=SCRIPTS[0].id)
    ws_var = tk.StringVar(value=str(workspace))
    filter_var = tk.StringVar(value="")
    status_var = tk.StringVar(value="Ready — choose a script and click Run.")

    # Top bar
    top = tk.Frame(root, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
    top.pack(fill="x", padx=12, pady=(12, 8))

    tk.Label(top, text="SOL WORKSPACE HYGIENE", bg=PANEL, fg=CYAN, font=("Segoe UI", 12, "bold")).pack(side="left", padx=(12, 16), pady=10)
    tk.Label(top, text="Workspace:", bg=PANEL, fg=DIM, font=("Segoe UI", 9)).pack(side="left")
    tk.Entry(top, textvariable=ws_var, bg=BG, fg=FG, insertbackground=FG, relief="flat", font=("Consolas", 10), width=36).pack(side="left", padx=8, ipady=4)

    def browse_ws() -> None:
        chosen = filedialog.askdirectory(initialdir=ws_var.get() or str(DEFAULT_WORKSPACE))
        if chosen:
            ws_var.set(chosen)

    tk.Button(top, text="Browse…", command=browse_ws, bg=CARD, fg=FG, activebackground=BORDER, activeforeground=FG, relief="flat", padx=10, pady=4).pack(side="left", padx=(0, 12))

    def _run_all_clicked() -> None:
        select_script("run_all_audits")
        start_run(False)

    def _open_allowlist() -> None:
        target, created = init_allowlist_file()
        status_var.set(f"{'Created' if created else 'Opened'} allowlist: {target}")
        try:
            if hasattr(os, "startfile"):
                os.startfile(str(target))  # type: ignore[attr-defined]
        except OSError as exc:
            status_var.set(f"Allowlist ready at {target} (could not open: {exc})")

    def _open_git_actions() -> None:
        ws_path = Path(ws_var.get().strip() or str(DEFAULT_WORKSPACE))

        def _format_repo_label(info: dict) -> str:
            tags: list[str] = []
            if info["ahead"] > 0:
                tags.append(f"↑{info['ahead']}")
            if info["behind"] > 0:
                tags.append(f"↓{info['behind']}")
            if info["dirty"] > 0:
                tags.append(f"{info['dirty']} dirty")
            if info["not_unpacked"]:
                tags.append(info["not_unpacked"].split(":")[0])
            if not tags:
                tags.append("clean")
            return f"{info['name']}  [{' · '.join(tags)} | {info['last_label']}]"

        label_to_name: dict[str, str] = {}
        all_entries_ref: dict[str, list[dict]] = {"items": []}

        win = tk.Toplevel(root)
        win.title("SOL Git Actions — Chronological Workbench")
        win.geometry("920x740")
        win.minsize(740, 580)
        win.configure(bg=BG)
        win.transient(root)

        repo_var = tk.StringVar(value="Scanning workspace repos…")
        filter_mode_var = tk.StringVar(value="Needs Attention")
        filter_count_var = tk.StringVar(value="")
        branch_var = tk.StringVar(value="")
        new_branch_var = tk.StringVar(value="")
        merge_branch_var = tk.StringVar(value="")
        no_ff_var = tk.BooleanVar(value=False)
        msg_var = tk.StringVar(value="")
        info_var = tk.StringVar(value="Scanning workspace repositories (newest first)…")
        file_vars: list[tuple[tk.BooleanVar, str]] = []
        busy = {"flag": False}
        refresh_seq = {"n": 0}
        diff_seq = {"n": 0}

        def _safe_after(fn: Callable[[], None]) -> None:
            try:
                if win.winfo_exists():
                    win.after(0, fn)
            except tk.TclError:
                pass

        def _log(text: str, tag: str = "info") -> None:
            msg_queue.put((tag, f"[git-actions] {text}"))

        def _cur_repo_name() -> str:
            return label_to_name.get(repo_var.get(), "")

        def _cur_repo() -> Path:
            return ws_path / _cur_repo_name()

        hdr = tk.Frame(win, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        hdr.pack(fill="x", padx=12, pady=(12, 8))
        tk.Label(hdr, text="Filter:", bg=PANEL, fg=DIM, font=("Segoe UI", 9, "bold")).pack(side="left", padx=(10, 4), pady=10)
        filter_cb = ttk.Combobox(
            hdr, textvariable=filter_mode_var,
            values=["Needs Attention", "Ahead", "Dirty", "All"],
            state="readonly", width=15,
        )
        filter_cb.pack(side="left", padx=(0, 4), pady=8)
        tk.Label(hdr, textvariable=filter_count_var, bg=PANEL, fg=CYAN, font=("Consolas", 8)).pack(side="left", padx=(0, 8))
        repo_cb = ttk.Combobox(hdr, textvariable=repo_var, values=["Scanning workspace repos…"], state="disabled", width=36)
        repo_cb.pack(side="left", padx=(0, 8), pady=8)

        # Status line
        tk.Label(win, textvariable=info_var, bg=BG, fg=CYAN, font=("Consolas", 9), anchor="w").pack(fill="x", padx=14, pady=(0, 6))

        # Branch row
        br_card = tk.Frame(win, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        br_card.pack(fill="x", padx=12, pady=(0, 8))
        tk.Label(br_card, text="BRANCHES & MERGE", bg=CARD, fg=DIM, font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=10, pady=(8, 4))

        br_row1 = tk.Frame(br_card, bg=CARD)
        br_row1.pack(fill="x", padx=10, pady=(0, 6))
        tk.Label(br_row1, text="Switch:", bg=CARD, fg=FG, font=("Segoe UI", 9)).pack(side="left")
        branch_cb = ttk.Combobox(br_row1, textvariable=branch_var, state="readonly", width=24)
        branch_cb.pack(side="left", padx=6)

        def do_switch() -> None:
            if busy["flag"]:
                return
            target = branch_var.get().strip()
            if not target:
                return
            ok, out = git_create_or_switch_branch(_cur_repo(), target, create=False)
            _log(out, "ok" if ok else "fail")
            status_var.set(out)
            if not ok:
                messagebox.showerror("Switch Branch Failed", out, parent=win)
            refresh_repo()

        tk.Button(br_row1, text="Checkout", command=do_switch, bg=PANEL, fg=FG, relief="flat", padx=10, pady=3).pack(side="left", padx=(0, 14))
        tk.Label(br_row1, text="New:", bg=CARD, fg=FG, font=("Segoe UI", 9)).pack(side="left")
        tk.Entry(br_row1, textvariable=new_branch_var, bg=BG, fg=FG, insertbackground=FG, relief="flat", font=("Consolas", 9), width=20).pack(side="left", padx=6, ipady=3)

        def do_new_branch() -> None:
            if busy["flag"]:
                return
            name = new_branch_var.get().strip()
            if not name:
                messagebox.showwarning("New Branch", "Enter a new branch name first.", parent=win)
                return
            if not messagebox.askyesno("Confirm New Branch", f"Create and switch to branch '{name}' in {_cur_repo_name()}?", parent=win):
                return
            ok, out = git_create_or_switch_branch(_cur_repo(), name, create=True)
            _log(out, "ok" if ok else "fail")
            status_var.set(out)
            if ok:
                new_branch_var.set("")
            else:
                messagebox.showerror("New Branch Failed", out, parent=win)
            refresh_repo()

        tk.Button(br_row1, text="+ Create", command=do_new_branch, bg="#0284c7", fg="white", relief="flat", padx=10, pady=3).pack(side="left")

        br_row2 = tk.Frame(br_card, bg=CARD)
        br_row2.pack(fill="x", padx=10, pady=(0, 10))
        tk.Label(br_row2, text="Merge into current:", bg=CARD, fg=FG, font=("Segoe UI", 9)).pack(side="left")
        merge_cb = ttk.Combobox(br_row2, textvariable=merge_branch_var, state="readonly", width=24)
        merge_cb.pack(side="left", padx=6)
        tk.Checkbutton(br_row2, text="--no-ff", variable=no_ff_var, bg=CARD, fg=DIM, selectcolor=BG, activebackground=CARD, activeforeground=FG).pack(side="left", padx=(0, 8))

        def do_merge() -> None:
            if busy["flag"]:
                return
            src = merge_branch_var.get().strip()
            if not src:
                messagebox.showwarning("Merge Branch", "Select a source branch to merge.", parent=win)
                return
            if not messagebox.askyesno("Confirm Merge", f"Merge '{src}' into the current branch of {_cur_repo_name()}?", parent=win):
                return
            ok, out = git_merge_branch(_cur_repo(), src, no_ff=no_ff_var.get())
            _log(out, "ok" if ok else "fail")
            status_var.set(out)
            if not ok:
                messagebox.showwarning("Merge Stopped", out, parent=win)
            refresh_repo()

        tk.Button(br_row2, text="Merge…", command=do_merge, bg="#92400e", fg="#fef3c7", relief="flat", padx=10, pady=3).pack(side="left")

        # Commit selected files card
        cm_card = tk.Frame(win, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        cm_card.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        cm_hdr = tk.Frame(cm_card, bg=CARD)
        cm_hdr.pack(fill="x", padx=10, pady=(8, 4))
        tk.Label(cm_hdr, text="COMMIT SELECTED FILES (never git add -A)", bg=CARD, fg=DIM, font=("Segoe UI", 8, "bold")).pack(side="left")

        def toggle_all(val: bool) -> None:
            for v, _ in file_vars:
                v.set(val)

        tk.Button(cm_hdr, text="None", command=lambda: toggle_all(False), bg=PANEL, fg=DIM, relief="flat", font=("Segoe UI", 8), padx=6).pack(side="right", padx=(4, 0))
        tk.Button(cm_hdr, text="All", command=lambda: toggle_all(True), bg=PANEL, fg=FG, relief="flat", font=("Segoe UI", 8), padx=6).pack(side="right")

        f_canvas = tk.Canvas(cm_card, bg=BG, highlightthickness=0, height=150)
        f_scroll = ttk.Scrollbar(cm_card, orient="vertical", command=f_canvas.yview)
        f_inner = tk.Frame(f_canvas, bg=BG)
        f_inner.bind("<Configure>", lambda _e: f_canvas.configure(scrollregion=f_canvas.bbox("all")))
        f_canvas.create_window((0, 0), window=f_inner, anchor="nw")
        f_canvas.configure(yscrollcommand=f_scroll.set)
        f_canvas.pack(side="top", fill="both", expand=True, padx=10, pady=(0, 6))
        f_scroll.place(in_=f_canvas, relx=1.0, rely=0.0, relheight=1.0, anchor="ne")

        # Inline diff preview
        diff_hdr = tk.Label(cm_card, text="DIFF PREVIEW (click 'Diff' on any file above)", bg=CARD, fg=DIM, font=("Segoe UI", 8, "bold"), anchor="w")
        diff_hdr.pack(fill="x", padx=10, pady=(2, 2))
        diff_box = scrolledtext.ScrolledText(
            cm_card, bg="#0a0f14", fg=FG, font=("Consolas", 8),
            relief="flat", height=8, wrap="none", state="disabled", padx=8, pady=4,
        )
        diff_box.pack(fill="x", padx=10, pady=(0, 8))
        diff_box.tag_config("add", foreground=GREEN)
        diff_box.tag_config("del", foreground=RED)
        diff_box.tag_config("hunk", foreground=CYAN)
        diff_box.tag_config("hdr", foreground=DIM)

        def _set_diff_text(content: str, title: str = "DIFF PREVIEW") -> None:
            diff_hdr.config(text=title)
            diff_box.configure(state="normal")
            diff_box.delete("1.0", "end")
            for ln in content.splitlines():
                if ln.startswith("+++") or ln.startswith("---") or ln.startswith("diff ") or ln.startswith("index ") or ln.startswith("==="):
                    tag = "hdr"
                elif ln.startswith("@@"):
                    tag = "hunk"
                elif ln.startswith("+"):
                    tag = "add"
                elif ln.startswith("-"):
                    tag = "del"
                else:
                    tag = ""
                diff_box.insert("end", ln + "\n", tag if tag else ())
            diff_box.configure(state="disabled")

        def show_file_diff(rel_path: str, code: str) -> None:
            rname = _cur_repo_name()
            if not rname:
                return
            rpath = ws_path / rname
            diff_seq["n"] += 1
            seq = diff_seq["n"]
            _set_diff_text("Loading diff…", f"DIFF PREVIEW — {rel_path}")

            def _worker() -> None:
                text = get_file_diff_preview(rpath, rel_path, code=code)
                _safe_after(lambda: _set_diff_text(text, f"DIFF PREVIEW — {rel_path}") if seq == diff_seq["n"] else None)

            threading.Thread(target=_worker, daemon=True).start()

        msg_row = tk.Frame(cm_card, bg=CARD)
        msg_row.pack(fill="x", padx=10, pady=(0, 10))
        tk.Label(msg_row, text="Message:", bg=CARD, fg=FG, font=("Segoe UI", 9)).pack(side="left")
        tk.Entry(msg_row, textvariable=msg_var, bg=BG, fg=FG, insertbackground=FG, relief="flat", font=("Segoe UI", 9)).pack(side="left", fill="x", expand=True, padx=8, ipady=4)

        def do_commit() -> None:
            if busy["flag"]:
                return
            chosen = [p for v, p in file_vars if v.get()]
            msg = msg_var.get().strip()
            if not chosen:
                messagebox.showwarning("Commit", "Check at least one file to commit.", parent=win)
                return
            if not msg:
                messagebox.showwarning("Commit", "Enter a commit message.", parent=win)
                return
            preview = "\n".join(chosen[:10]) + ("\n…" if len(chosen) > 10 else "")
            if not messagebox.askyesno("Confirm Commit", f"Commit {len(chosen)} file(s) in {_cur_repo_name()}?\n\n{preview}\n\nMessage: {msg}", parent=win):
                return
            rpath = _cur_repo()
            _set_busy(True, f"Committing in {rpath.name} (its pre-commit checks may take minutes)…")

            def _worker() -> None:
                ok, out = git_commit_selected(rpath, chosen, msg)

                def _done() -> None:
                    _set_busy(False)
                    _log(out, "ok" if ok else "fail")
                    status_var.set(out)
                    if ok:
                        msg_var.set("")
                    else:
                        messagebox.showerror("Commit Failed", out, parent=win)
                    refresh_repo()

                _safe_after(_done)

            threading.Thread(target=_worker, daemon=True).start()

        def _set_busy(state: bool, text: str = "") -> None:
            busy["flag"] = state
            btn_state = "disabled" if state else "normal"
            cb_state = "disabled" if (state or not label_to_name) else "readonly"
            repo_cb.configure(state=cb_state)
            filter_cb.configure(state="disabled" if state else "readonly")
            pull_btn.configure(state=btn_state if label_to_name else "disabled")
            push_btn.configure(state=btn_state if label_to_name else "disabled")
            commit_push_btn.configure(state=btn_state if label_to_name else "disabled")
            push_all_btn.configure(state=btn_state if label_to_name else "disabled")
            gi_batch_btn.configure(state=btn_state if label_to_name else "disabled")
            commit_btn.configure(state=btn_state if label_to_name else "disabled")
            refresh_btn.configure(state=btn_state)
            if text:
                info_var.set(text)

        def _filtered_entries(entries: list[dict]) -> list[dict]:
            mode = filter_mode_var.get()
            if mode == "Ahead":
                return [e for e in entries if e["ahead"] > 0]
            if mode == "Dirty":
                return [e for e in entries if e["dirty"] > 0]
            if mode == "Needs Attention":
                return [e for e in entries if e["ahead"] > 0 or e["behind"] > 0 or e["dirty"] > 0 or e["not_unpacked"]]
            return list(entries)

        def _apply_repo_list(entries: list[dict], keep_name: str | None = None, *, allow_fallback: bool = True) -> None:
            all_entries_ref["items"] = list(entries)
            shown = _filtered_entries(entries)
            if not shown and entries and allow_fallback and filter_mode_var.get() != "All":
                filter_mode_var.set("All")
                shown = list(entries)
            filter_count_var.set(f"{len(shown)}/{len(entries)}")
            label_to_name.clear()
            new_values: list[str] = []
            selected_lbl = ""
            for entry in shown:
                lbl = _format_repo_label(entry)
                label_to_name[lbl] = entry["name"]
                new_values.append(lbl)
                if keep_name and entry["name"] == keep_name:
                    selected_lbl = lbl
            if not new_values:
                msg = f"(no repos match '{filter_mode_var.get()}')" if entries else "(no Git repos found)"
                repo_cb["values"] = [msg]
                repo_var.set(msg)
                info_var.set(f"No matching repositories for filter '{filter_mode_var.get()}'.")
                _set_busy(False)
                for w in f_inner.winfo_children():
                    w.destroy()
                file_vars.clear()
                _set_diff_text("", "DIFF PREVIEW")
                tk.Label(f_inner, text=msg, bg=BG, fg=AMBER, font=("Consolas", 9)).pack(anchor="w", padx=8, pady=8)
                return
            repo_cb["values"] = new_values
            if selected_lbl:
                repo_var.set(selected_lbl)
            else:
                repo_var.set(new_values[0])
            _set_busy(False)

        def _on_filter_changed(*_args: object) -> None:
            if busy["flag"] or not all_entries_ref["items"]:
                return
            _apply_repo_list(all_entries_ref["items"], keep_name=_cur_repo_name(), allow_fallback=False)
            if label_to_name:
                refresh_repo()

        def do_commit_and_push() -> None:
            if busy["flag"]:
                return
            rname = _cur_repo_name()
            if not rname:
                return
            chosen = [p for v, p in file_vars if v.get()]
            msg = msg_var.get().strip()
            if not chosen:
                messagebox.showwarning("Commit & Push", "Check at least one file to commit.", parent=win)
                return
            if not msg:
                messagebox.showwarning("Commit & Push", "Enter a commit message.", parent=win)
                return
            preview = "\n".join(chosen[:10]) + ("\n…" if len(chosen) > 10 else "")
            if not messagebox.askyesno(
                "Confirm Commit & Push",
                f"Commit {len(chosen)} file(s) and Safe Push {rname}? (never --force)\n\n{preview}\n\nMessage: {msg}",
                parent=win,
            ):
                return
            rpath = _cur_repo()
            _set_busy(True, f"Committing & pushing {rname}…")

            def _worker() -> None:
                ok_c, out_c = git_commit_selected(rpath, chosen, msg)
                if not ok_c:
                    def _fail_c() -> None:
                        _set_busy(False)
                        _log(f"{rname} commit failed: {out_c}", "fail")
                        status_var.set(out_c)
                        messagebox.showerror("Commit Failed", out_c, parent=win)
                        refresh_repo()
                    _safe_after(_fail_c)
                    return
                ok_p, out_p = git_safe_push(rpath)

                def _done() -> None:
                    _set_busy(False)
                    msg_var.set("")
                    _log(f"{rname}: {out_c}", "ok")
                    _log(f"{rname}: {out_p}", "ok" if ok_p else "fail")
                    status_var.set(out_p if ok_p else f"Committed, push blocked: {out_p}")
                    if not ok_p:
                        messagebox.showwarning("Committed — Push Blocked / Failed", f"Commit succeeded:\n{out_c}\n\nPush failed:\n{out_p}", parent=win)
                    _reload_repo_list_async(keep_name=rname)

                _safe_after(_done)

            threading.Thread(target=_worker, daemon=True).start()

        def do_batch_gitignore() -> None:
            if busy["flag"]:
                return
            _set_busy(True, "Scanning for .gitignore-only repos…")

            def _scan_worker() -> None:
                gi_repos = find_gitignore_only_repos(ws_path)

                def _confirm() -> None:
                    if not gi_repos:
                        _set_busy(False)
                        messagebox.showinfo("Commit .gitignore", "No repos found where .gitignore is the ONLY changed file.", parent=win)
                        refresh_repo()
                        return
                    lines = [f"Commit ONLY .gitignore in {len(gi_repos)} repo(s) with message:\n  \"chore: update .gitignore\"\n"]
                    for r in gi_repos[:15]:
                        lines.append(f"  • {r['name']} ([{r['code']}] {r['rel']})")
                    if len(gi_repos) > 15:
                        lines.append(f"  … and {len(gi_repos) - 15} more")
                    if not messagebox.askyesno("Confirm Batch .gitignore Commit", "\n".join(lines), parent=win):
                        _set_busy(False)
                        refresh_repo()
                        return
                    _set_busy(True, f"Committing .gitignore in {len(gi_repos)} repo(s)…")

                    def _apply_worker() -> None:
                        results = batch_commit_gitignore(
                            gi_repos,
                            emit=lambda text, tag="info": msg_queue.put((tag, f"[gitignore-batch] {text}")),
                        )

                        def _finish() -> None:
                            _set_busy(False)
                            ok_n = sum(1 for _, ok, _ in results if ok)
                            fail_n = len(results) - ok_n
                            summary = [f"Committed .gitignore in {ok_n}/{len(results)} repo(s)."]
                            if fail_n:
                                summary.append("\nFailed:")
                                for name, ok, m in results:
                                    if not ok:
                                        summary.append(f"  • {name}: {m}")
                            else:
                                summary.append("\nThey are now clean & ready for 'Push All Ready'.")
                            messagebox.showinfo("Batch .gitignore Complete", "\n".join(summary), parent=win)
                            _reload_repo_list_async(keep_name=_cur_repo_name())

                        _safe_after(_finish)

                    threading.Thread(target=_apply_worker, daemon=True).start()

                _safe_after(_confirm)

            threading.Thread(target=_scan_worker, daemon=True).start()

        def _reload_repo_list_async(keep_name: str | None = None) -> None:
            if busy["flag"]:
                return
            _set_busy(True, "Scanning workspace repositories (newest first)…")

            def _worker() -> None:
                entries = list_git_repos_chronological(ws_path)

                def _done() -> None:
                    _apply_repo_list(entries, keep_name=keep_name)
                    if entries:
                        refresh_repo()

                _safe_after(_done)

            threading.Thread(target=_worker, daemon=True).start()

        def do_pull() -> None:
            if busy["flag"]:
                return
            rname = _cur_repo_name()
            if not rname:
                return
            rpath = _cur_repo()
            if not messagebox.askyesno("Confirm Safe Pull", f"Run `git pull --ff-only` on {rname}? (refuses to overwrite conflicting local work)", parent=win):
                return
            _set_busy(True, f"Pulling {rname}…")

            def _worker() -> None:
                ok, out = git_safe_pull(rpath)

                def _done() -> None:
                    _set_busy(False)
                    _log(f"{rname} pull: {out}", "ok" if ok else "fail")
                    status_var.set(out)
                    if not ok:
                        messagebox.showwarning("Pull Stopped / Failed", out, parent=win)
                    _reload_repo_list_async(keep_name=rname)

                _safe_after(_done)

            threading.Thread(target=_worker, daemon=True).start()

        def do_push() -> None:
            if busy["flag"]:
                return
            rname = _cur_repo_name()
            if not rname:
                return
            rpath = _cur_repo()
            if not messagebox.askyesno("Confirm Safe Push", f"Run pre-push secret/filename check and push current branch of {rname}? (never --force)", parent=win):
                return
            _set_busy(True, f"Pushing {rname}…")

            def _worker() -> None:
                ok, out = git_safe_push(rpath)

                def _done() -> None:
                    _set_busy(False)
                    _log(f"{rname}: {out}", "ok" if ok else "fail")
                    status_var.set(out)
                    if not ok:
                        messagebox.showwarning("Push Blocked / Failed", out, parent=win)
                    _reload_repo_list_async(keep_name=rname)

                _safe_after(_done)

            threading.Thread(target=_worker, daemon=True).start()

        def do_push_all() -> None:
            if busy["flag"]:
                return
            _set_busy(True, "Scanning workspace repos for ready pushes…")

            def _scan_worker() -> None:
                entries = list_git_repos_chronological(ws_path)
                ready = [e for e in entries if e["safe_to_push"]]
                held = [e for e in entries if e["ahead"] > 0 and not e["safe_to_push"]]

                def _confirm_and_push() -> None:
                    _apply_repo_list(entries, keep_name=_cur_repo_name())
                    if not ready:
                        lines = ["No clean [ahead] repos are ready to push."]
                        if held:
                            lines.append("\nHeld back (commit or resolve manually first):")
                            for h in held[:12]:
                                lines.append(f"  • {h['name']} (↑{h['ahead']}): {h['hold_reason']}")
                        messagebox.showinfo("Push All Ready", "\n".join(lines), parent=win)
                        refresh_repo()
                        return
                    lines = [f"Push {len(ready)} clean repo(s) in chronological order (newest first)?\n"]
                    for r in ready:
                        lines.append(f"  • {r['name']} ({r['branch']} ↑{r['ahead']}, {r['last_label']})")
                    if held:
                        lines.append(f"\nHeld back ({len(held)}):")
                        for h in held[:8]:
                            lines.append(f"  • {h['name']} (↑{h['ahead']}): {h['hold_reason']}")
                    if not messagebox.askyesno("Confirm Push All Ready", "\n".join(lines), parent=win):
                        refresh_repo()
                        return

                    _set_busy(True, f"Pushing {len(ready)} repo(s) (newest first)…")

                    def _push_worker() -> None:
                        results = git_push_all_ready(
                            ws_path,
                            emit=lambda text, tag="info": msg_queue.put((tag, f"[push-all] {text}")),
                            ready_repos=ready,
                        )

                        def _finish() -> None:
                            _set_busy(False)
                            ok_n = sum(1 for _, ok, _ in results if ok)
                            fail_n = len(results) - ok_n
                            summary = [f"Pushed {ok_n}/{len(results)} repo(s) successfully."]
                            if fail_n:
                                summary.append(f"\nFailed / blocked ({fail_n}):")
                                for name, ok, msg in results:
                                    if not ok:
                                        summary.append(f"  • {name}: {msg}")
                            status_var.set(f"Push All done: {ok_n} ok, {fail_n} failed.")
                            messagebox.showinfo("Push All Complete", "\n".join(summary), parent=win)
                            _reload_repo_list_async(keep_name=_cur_repo_name())

                        _safe_after(_finish)

                    threading.Thread(target=_push_worker, daemon=True).start()

                _safe_after(_confirm_and_push)

            threading.Thread(target=_scan_worker, daemon=True).start()

        commit_btn = tk.Button(msg_row, text="Commit Selected", command=do_commit, bg="#0284c7", fg="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=4, state="disabled")
        commit_btn.pack(side="left", padx=(0, 6))
        commit_push_btn = tk.Button(msg_row, text="Commit & Push", command=do_commit_and_push, bg="#0369a1", fg="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=4, state="disabled")
        commit_push_btn.pack(side="left", padx=(0, 6))
        pull_btn = tk.Button(msg_row, text="⬇ Pull", command=do_pull, bg="#334155", fg="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=4, state="disabled")
        pull_btn.pack(side="left", padx=(0, 6))
        push_btn = tk.Button(msg_row, text="⬆ Safe Push", command=do_push, bg="#0f766e", fg="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=4, state="disabled")
        push_btn.pack(side="left")

        def refresh_repo(*_args: object) -> None:
            rname = _cur_repo_name()
            if not rname:
                return
            rpath = ws_path / rname
            refresh_seq["n"] += 1
            seq = refresh_seq["n"]
            info_var.set(f"Loading {rname}…")

            def _worker() -> None:
                details = get_repo_git_details(rpath)

                def _render() -> None:
                    if seq != refresh_seq["n"]:
                        return
                    for w in f_inner.winfo_children():
                        w.destroy()
                    file_vars.clear()
                    if details["error"]:
                        info_var.set(f"Error: {details['error']}")
                        return
                    br = details["branch"]
                    branches = details["branches"]
                    branch_cb["values"] = branches
                    merge_cb["values"] = [b for b in branches if b != br]
                    if br in branches:
                        branch_var.set(br)
                    if merge_branch_var.get() == br:
                        merge_branch_var.set("")
                    sync = f"↑{details['ahead']} ↓{details['behind']}"
                    info_var.set(f"Branch: {br}   |   {sync}   |   {len(details['files'])} changed file(s)")
                    _set_diff_text("", "DIFF PREVIEW (click 'Diff' on any file above)")
                    if not details["files"]:
                        text, color = (details["not_unpacked"], AMBER) if details["not_unpacked"] else ("Working tree clean.", GREEN)
                        tk.Label(f_inner, text=text, bg=BG, fg=color, font=("Consolas", 9)).pack(anchor="w", padx=8, pady=8)
                        return
                    for code, rel in details["files"]:
                        var = tk.BooleanVar(value=False)
                        file_vars.append((var, rel))
                        row = tk.Frame(f_inner, bg=BG)
                        row.pack(fill="x", padx=6, pady=1)
                        tk.Checkbutton(
                            row, text=f"[{code}] {rel}", variable=var,
                            bg=BG, fg=FG, selectcolor=CARD, activebackground=BG, activeforeground=CYAN,
                            font=("Consolas", 9), anchor="w",
                        ).pack(side="left", fill="x", expand=True)
                        tk.Button(
                            row, text="Diff", command=lambda r=rel, c=code: show_file_diff(r, c),
                            bg=PANEL, fg=DIM, activebackground=BORDER, activeforeground=FG,
                            relief="flat", font=("Segoe UI", 7), padx=6, pady=0, cursor="hand2",
                        ).pack(side="right", padx=(6, 2))

                _safe_after(_render)

            threading.Thread(target=_worker, daemon=True).start()

        refresh_btn = tk.Button(hdr, text="⟳ Refresh", command=lambda: _reload_repo_list_async(keep_name=_cur_repo_name()), bg=CARD, fg=FG, relief="flat", padx=8, pady=4, state="disabled")
        refresh_btn.pack(side="left", padx=(0, 6))
        gi_batch_btn = tk.Button(hdr, text="Commit .gitignore", command=do_batch_gitignore, bg="#334155", fg=FG, relief="flat", font=("Segoe UI", 8, "bold"), padx=8, pady=4, cursor="hand2", state="disabled")
        gi_batch_btn.pack(side="left", padx=(0, 6))
        push_all_btn = tk.Button(hdr, text="⬆ Push All Ready", command=do_push_all, bg="#0f766e", fg="white", relief="flat", font=("Segoe UI", 8, "bold"), padx=8, pady=4, cursor="hand2", state="disabled")
        push_all_btn.pack(side="left")
        filter_cb.bind("<<ComboboxSelected>>", _on_filter_changed)
        repo_cb.bind("<<ComboboxSelected>>", refresh_repo)
        _reload_repo_list_async()

    tk.Button(top, text="▶ Run All Audits", command=_run_all_clicked, bg="#0f766e", fg="white", activebackground="#115e59", activeforeground="white", relief="flat", font=("Segoe UI", 8, "bold"), padx=10, pady=4, cursor="hand2").pack(side="right", padx=(0, 10))
    tk.Button(top, text="Git Actions…", command=_open_git_actions, bg="#1d4ed8", fg="white", activebackground="#1e40af", activeforeground="white", relief="flat", font=("Segoe UI", 8, "bold"), padx=10, pady=4, cursor="hand2").pack(side="right", padx=(0, 8))
    tk.Button(top, text="Allowlist…", command=_open_allowlist, bg=CARD, fg=FG, activebackground=BORDER, activeforeground=FG, relief="flat", font=("Segoe UI", 8), padx=8, pady=4, cursor="hand2").pack(side="right", padx=(0, 8))
    tk.Label(top, text="READ-ONLY + CONFIRM FIXES", bg="#113128", fg=GREEN, font=("Segoe UI", 8, "bold"), padx=8, pady=4).pack(side="right", padx=(12, 8))

    main = tk.Frame(root, bg=BG)
    main.pack(fill="both", expand=True, padx=12, pady=(0, 8))

    # Left: filter + scrollable script cards
    left = tk.Frame(main, bg=CARD, width=320, highlightthickness=1, highlightbackground=BORDER)
    left.pack(side="left", fill="y", padx=(0, 10))
    left.pack_propagate(False)

    tk.Label(left, text="SCRIPTS", bg=CARD, fg=DIM, font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=12, pady=(10, 4))
    tk.Entry(left, textvariable=filter_var, bg=BG, fg=FG, insertbackground=FG, relief="flat", font=("Segoe UI", 9)).pack(fill="x", padx=10, pady=(0, 6), ipady=3)

    list_canvas = tk.Canvas(left, bg=CARD, highlightthickness=0)
    list_scroll = ttk.Scrollbar(left, orient="vertical", command=list_canvas.yview)
    list_inner = tk.Frame(list_canvas, bg=CARD)
    list_inner.bind("<Configure>", lambda _e: list_canvas.configure(scrollregion=list_canvas.bbox("all")))
    list_win = list_canvas.create_window((0, 0), window=list_inner, anchor="nw")
    list_canvas.bind("<Configure>", lambda e: list_canvas.itemconfigure(list_win, width=e.width))
    list_canvas.configure(yscrollcommand=list_scroll.set)
    list_canvas.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=(0, 6))
    list_scroll.pack(side="right", fill="y", pady=(0, 6))

    def _on_mousewheel(event: object) -> None:
        delta = int(getattr(event, "delta", 0))
        if delta:
            list_canvas.yview_scroll(-1 if delta > 0 else 1, "units")

    list_canvas.bind("<Enter>", lambda _e: list_canvas.bind_all("<MouseWheel>", _on_mousewheel))
    list_canvas.bind("<Leave>", lambda _e: list_canvas.unbind_all("<MouseWheel>"))

    btn_widgets: dict[str, tk.Frame] = {}

    def _update_cli_label() -> None:
        s = SCRIPT_MAP[selected_id.get()]
        flag = " --dry-run" if s.safety == "CONFIRM" else ""
        cli_lbl.config(text=f'CLI: python -m sol_control_hud.workspace_hygiene --run {s.id}{flag} --workspace "{ws_var.get()}"')

    def select_script(script_id: str) -> None:
        selected_id.set(script_id)
        s = SCRIPT_MAP[script_id]
        title_lbl.config(text=s.name)
        meta_lbl.config(text=f"Category: {s.category}   •   Safety: {s.safety}")
        meta_lbl.config(fg=AMBER if s.safety == "CONFIRM" else CYAN)
        desc_lbl.config(text=s.details)
        _update_cli_label()
        apply_btn.config(state="normal" if s.safety == "CONFIRM" else "disabled")
        for sid, frame in btn_widgets.items():
            active = sid == script_id
            frame.config(bg="#1d2d42" if active else CARD, highlightbackground=CYAN if active else BORDER)
            for child in frame.winfo_children():
                child.config(bg="#1d2d42" if active else CARD)

    def render_cards(*_args: object) -> None:
        q = filter_var.get().strip().lower()
        for w in list_inner.winfo_children():
            w.destroy()
        btn_widgets.clear()
        for s in SCRIPTS:
            hay = f"{s.name} {s.category} {s.summary} {s.safety}".lower()
            if q and q not in hay:
                continue
            card = tk.Frame(list_inner, bg=CARD, highlightthickness=1, highlightbackground=BORDER, cursor="hand2")
            card.pack(fill="x", padx=6, pady=3)
            badge_col = AMBER if s.safety == "CONFIRM" else GREEN
            hdr = tk.Label(card, text=f"{s.name}", bg=CARD, fg=FG, font=("Segoe UI", 9, "bold"), anchor="w")
            hdr.pack(fill="x", padx=8, pady=(6, 0))
            sub = tk.Label(card, text=f"[{s.category} · {s.safety}] {s.summary}", bg=CARD, fg=badge_col if s.safety == "CONFIRM" else DIM, font=("Segoe UI", 8), anchor="w", justify="left", wraplength=270)
            sub.pack(fill="x", padx=8, pady=(2, 6))
            for w in (card, hdr, sub):
                w.bind("<Button-1>", lambda _e, sid=s.id: select_script(sid))
            btn_widgets[s.id] = card
        if selected_id.get() in btn_widgets:
            select_script(selected_id.get())

    # Right: description card + live output console
    right = tk.Frame(main, bg=BG)
    right.pack(side="left", fill="both", expand=True)

    info_card = tk.Frame(right, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
    info_card.pack(fill="x", pady=(0, 8))

    title_lbl = tk.Label(info_card, text="", bg=CARD, fg=FG, font=("Segoe UI", 13, "bold"), anchor="w")
    title_lbl.pack(fill="x", padx=14, pady=(10, 2))
    meta_lbl = tk.Label(info_card, text="", bg=CARD, fg=CYAN, font=("Segoe UI", 9), anchor="w")
    meta_lbl.pack(fill="x", padx=14)
    desc_lbl = tk.Label(info_card, text="", bg=CARD, fg=DIM, font=("Segoe UI", 9), anchor="w", justify="left", wraplength=700)
    desc_lbl.pack(fill="x", padx=14, pady=(6, 6))
    cli_lbl = tk.Label(info_card, text="", bg=PANEL, fg=GREEN, font=("Consolas", 8), anchor="w", padx=8, pady=4)
    cli_lbl.pack(fill="x", padx=14, pady=(0, 10))

    actions = tk.Frame(info_card, bg=CARD)
    actions.pack(fill="x", padx=14, pady=(0, 10))

    def append_line(text: str, tag: str = "info") -> None:
        console.configure(state="normal")
        console.insert("end", text + "\n", tag)
        console.see("end")
        console.configure(state="disabled")

    def copy_cli() -> None:
        s = SCRIPT_MAP[selected_id.get()]
        cmd = f'python -m sol_control_hud.workspace_hygiene --run {s.id} --workspace "{ws_var.get()}"'
        root.clipboard_clear()
        root.clipboard_append(cmd)
        status_var.set("Copied CLI command to clipboard.")

    def clear_log() -> None:
        console.configure(state="normal")
        console.delete("1.0", "end")
        console.configure(state="disabled")
        status_var.set("Log cleared.")

    def save_log() -> None:
        content = console.get("1.0", "end").strip()
        if not content:
            status_var.set("Nothing to save yet.")
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = filedialog.asksaveasfilename(
            defaultextension=".txt",
            initialfile=f"workspace-hygiene-{selected_id.get()}-{stamp}.txt",
            filetypes=[("Markdown", "*.md"), ("Text files", "*.txt"), ("All files", "*.*")],
        )
        if path:
            Path(path).write_text(content + "\n", encoding="utf-8")
            status_var.set(f"Saved log to {path}")

    def stop_run() -> None:
        stop_event.set()
        status_var.set("Stopping current run…")

    def start_run(do_apply: bool = False) -> None:
        t = worker_ref["thread"]
        if t and t.is_alive():
            status_var.set("A script is already running — wait or press Stop.")
            return
        script = SCRIPT_MAP[selected_id.get()]
        target_ws = Path(ws_var.get().strip() or str(DEFAULT_WORKSPACE))
        if do_apply:
            ok = messagebox.askyesno(
                "Confirm Apply",
                f"Run '{script.name}' with APPLY enabled on:\n{target_ws}\n\n"
                "Tip: Run the preview button first if you haven't reviewed the changes.",
            )
            if not ok:
                status_var.set("Cancelled — no changes made.")
                return
        stop_event.clear()
        run_started["at"] = time.monotonic()
        run_btn.config(state="disabled")
        apply_btn.config(state="disabled")
        stop_btn.config(state="normal")
        mode_tag = " [APPLY]" if do_apply else ""
        status_var.set(f"Running: {script.name}{mode_tag}…")
        append_line(f"\n[{datetime.now().strftime('%H:%M:%S')}] Starting {script.name}{mode_tag}...", "header")

        def worker() -> None:
            def q_emit(text: str, tag: str = "info") -> None:
                msg_queue.put((tag, text))

            try:
                rc = _run_script(script, target_ws, q_emit, stop_event, do_apply)
            except Exception as exc:
                q_emit(f"[FAIL] Unexpected error: {exc}", "fail")
                rc = 1
            elapsed = time.monotonic() - run_started["at"]
            msg_queue.put(("__DONE__", f"{rc}|{elapsed:.1f}|{script.name}"))

        th = threading.Thread(target=worker, daemon=True)
        worker_ref["thread"] = th
        th.start()

    run_btn = tk.Button(actions, text="▶ Run / Preview", command=lambda: start_run(False), bg="#0284c7", fg="white", activebackground="#0369a1", activeforeground="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=14, pady=6, cursor="hand2")
    run_btn.pack(side="left", padx=(0, 8))
    apply_btn = tk.Button(actions, text="✓ Apply Fix…", command=lambda: start_run(True), bg="#92400e", fg="#fef3c7", activebackground="#b45309", activeforeground="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=12, pady=6, state="disabled", cursor="hand2")
    apply_btn.pack(side="left", padx=(0, 8))
    stop_btn = tk.Button(actions, text="■ Stop", command=stop_run, bg=CARD, fg=RED, activebackground=BORDER, activeforeground=RED, relief="flat", font=("Segoe UI", 9), padx=12, pady=6, state="disabled", cursor="hand2")
    stop_btn.pack(side="left", padx=(0, 8))
    tk.Button(actions, text="Copy CLI", command=copy_cli, bg=CARD, fg=FG, activebackground=BORDER, activeforeground=FG, relief="flat", font=("Segoe UI", 9), padx=10, pady=6).pack(side="left", padx=(0, 8))
    tk.Button(actions, text="Clear Log", command=clear_log, bg=CARD, fg=DIM, activebackground=BORDER, activeforeground=FG, relief="flat", font=("Segoe UI", 9), padx=10, pady=6).pack(side="left", padx=(0, 8))
    tk.Button(actions, text="Save Log…", command=save_log, bg=CARD, fg=DIM, activebackground=BORDER, activeforeground=FG, relief="flat", font=("Segoe UI", 9), padx=10, pady=6).pack(side="right")

    feed_card = tk.Frame(right, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
    feed_card.pack(fill="both", expand=True)
    tk.Label(feed_card, text="LIVE OUTPUT FEED", bg=PANEL, fg=DIM, font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=12, pady=(8, 4))

    console = scrolledtext.ScrolledText(
        feed_card, bg="#0a0f14", fg=FG, insertbackground=FG,
        font=("Consolas", 9), relief="flat", wrap="word", state="disabled", padx=10, pady=8,
    )
    console.pack(fill="both", expand=True, padx=8, pady=(0, 8))
    console.tag_config("header", foreground=CYAN, font=("Consolas", 9, "bold"))
    console.tag_config("ok", foreground=GREEN)
    console.tag_config("warn", foreground=AMBER)
    console.tag_config("fail", foreground=RED)
    console.tag_config("info", foreground=FG)

    tk.Label(root, textvariable=status_var, bg=PANEL, fg=DIM, font=("Segoe UI", 8), anchor="w", padx=12, pady=6).pack(fill="x", side="bottom")

    ttk.Style().theme_use("clam")
    filter_var.trace_add("write", render_cards)
    ws_var.trace_add("write", lambda *_a: _update_cli_label())
    render_cards()
    select_script(SCRIPTS[0].id)
    append_line("Ready. Run any check on the left to stream output here. CONFIRM fixes always preview before applying.", "info")
    latest = load_latest_snapshot()
    if latest:
        append_line("", "info")
        append_line(f"=== Last Scheduled Scan ({latest.get('generated_at', '?')}) ===", "header")
        sc = int(latest.get("score", 0))
        append_line(f"Score: {sc}/100 ({latest.get('grade', '?')})  |  Ahead: {len(latest.get('ahead') or [])}  |  Missing .gitignore: {len(latest.get('missing_gitignore') or [])}  |  Risky files: {len(latest.get('risky_tracked_files') or [])}", "ok" if sc >= 85 else "warn")
        for item in (latest.get("ahead") or [])[:10]:
            append_line(f"  - Ahead: {item.get('repo')} (↑{item.get('count')}) — open Git Actions… to Safe Push", "warn")
        for name in (latest.get("missing_gitignore") or [])[:10]:
            append_line(f"  - Missing .gitignore: {name}", "warn")

    def poll_queue() -> None:
        batch: list[tuple[str, str]] = []
        done_msgs: list[str] = []
        try:
            while len(batch) < 200:
                tag, text = msg_queue.get_nowait()
                if tag == "__DONE__":
                    done_msgs.append(text)
                else:
                    batch.append((tag, text))
        except queue.Empty:
            pass
        if batch:
            console.configure(state="normal")
            for tag, text in batch:
                console.insert("end", text + "\n", tag)
            console.see("end")
            console.configure(state="disabled")
        for text in done_msgs:
            rc_str, elapsed, sname = text.split("|", 2)
            rc = int(rc_str)
            run_btn.config(state="normal")
            apply_btn.config(state="normal" if SCRIPT_MAP[selected_id.get()].safety == "CONFIRM" else "disabled")
            stop_btn.config(state="disabled")
            status_var.set(f"Finished {sname} in {elapsed}s (exit {rc}).")
            append_line(f"--- Finished in {elapsed}s (exit {rc}) ---", "ok" if rc == 0 else "warn")
        root.after(60, poll_queue)

    poll_queue()
    root.mainloop()
    return 0

"""Form Helper: a desktop app that suggests answers to a Google Form with Claude.

Run with:  python app.py

It never submits or fills in the form. You read the suggestions and enter
the answers yourself.
"""

from __future__ import annotations

import json
import os
import queue
import stat
import sys
import threading
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import answerer
import audio
import form_parser
import textbook
from form_parser import Question

APP_NAME = "Form Helper"
CONFIG_DIR = Path.home() / ".form_helper"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
WHISPER_MODELS = ["tiny", "base", "small", "medium", "large-v3"]
PARALLEL_REQUESTS = 3

LOW_BG = "#fff1cc"
ERROR_BG = "#fde2e2"
CARD_BG = "#ffffff"


# ------------------------------------------------------------------ settings


@dataclass
class Settings:
    model: str = answerer.DEFAULT_MODEL
    whisper_model: str = "base"
    whisper_language: str = ""  # empty = auto-detect
    api_key: str = ""
    max_textbook_tokens: int = 150_000
    chunks_per_question: int = 6
    # Per textbook file name: PDF page number minus printed page number.
    page_offsets: dict = field(default_factory=dict)

    @classmethod
    def load(cls) -> "Settings":
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        try:
            return cls(**known)
        except TypeError:
            return cls()

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        try:  # the file may hold the API key: keep it private to this user
            os.chmod(SETTINGS_FILE, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass


# ------------------------------------------------------------------ helpers


class ScrollableFrame(ttk.Frame):
    def __init__(self, parent, **kw):
        super().__init__(parent, **kw)
        self.canvas = tk.Canvas(self, highlightthickness=0, background="#f4f4f6")
        self.vbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.inner = tk.Frame(self.canvas, background="#f4f4f6")
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self._win, width=e.width))
        self.canvas.configure(yscrollcommand=self.vbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.vbar.pack(side="right", fill="y")
        self.canvas.bind("<Enter>", lambda e: self._bind_wheel(True))
        self.canvas.bind("<Leave>", lambda e: self._bind_wheel(False))

    def _bind_wheel(self, on: bool):
        if on:
            self.canvas.bind_all("<MouseWheel>", self._on_wheel)
            self.canvas.bind_all("<Button-4>", lambda e: self.canvas.yview_scroll(-3, "units"))
            self.canvas.bind_all("<Button-5>", lambda e: self.canvas.yview_scroll(3, "units"))
        else:
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                self.canvas.unbind_all(seq)

    def _on_wheel(self, event):
        delta = event.delta if sys.platform == "darwin" else event.delta // 120
        self.canvas.yview_scroll(-delta, "units")


class SettingsDialog(tk.Toplevel):
    def __init__(self, app: "App"):
        super().__init__(app.root)
        self.app = app
        self.title("Settings")
        self.transient(app.root)
        self.resizable(False, False)
        s = app.settings
        frm = ttk.Frame(self, padding=14)
        frm.pack(fill="both", expand=True)

        self.model = tk.StringVar(value=s.model)
        self.whisper = tk.StringVar(value=s.whisper_model)
        self.lang = tk.StringVar(value=s.whisper_language)
        self.key = tk.StringVar(value=s.api_key)
        self.max_tokens = tk.StringVar(value=str(s.max_textbook_tokens))
        self.top_k = tk.StringVar(value=str(s.chunks_per_question))

        rows = [
            ("Claude model", ttk.Entry(frm, textvariable=self.model, width=36)),
            ("Whisper model", ttk.Combobox(frm, textvariable=self.whisper, values=WHISPER_MODELS, width=33)),
            ("Audio language (e.g. en; blank = auto)", ttk.Entry(frm, textvariable=self.lang, width=36)),
            ("Anthropic API key", ttk.Entry(frm, textvariable=self.key, width=36, show="•")),
            ("Send whole textbook up to (tokens)", ttk.Entry(frm, textvariable=self.max_tokens, width=36)),
            ("Excerpts per question (long books)", ttk.Entry(frm, textvariable=self.top_k, width=36)),
        ]
        for r, (label, widget) in enumerate(rows):
            ttk.Label(frm, text=label).grid(row=r, column=0, sticky="w", pady=4, padx=(0, 10))
            widget.grid(row=r, column=1, sticky="ew", pady=4)

        env = "set" if os.environ.get("ANTHROPIC_API_KEY") else "not set"
        ttk.Label(
            frm,
            text=f"ANTHROPIC_API_KEY environment variable: {env} (it takes priority).\n"
            f"Settings are saved in {SETTINGS_FILE}",
            foreground="#666",
        ).grid(row=len(rows), column=0, columnspan=2, sticky="w", pady=(8, 8))

        btns = ttk.Frame(frm)
        btns.grid(row=len(rows) + 1, column=0, columnspan=2, sticky="e")
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="right", padx=4)
        ttk.Button(btns, text="Save", command=self.save).pack(side="right")
        self.grab_set()

    def save(self):
        try:
            max_tokens = int(self.max_tokens.get().replace(",", "").strip())
            top_k = int(self.top_k.get().strip())
            if max_tokens < 1000 or top_k < 1:
                raise ValueError
        except ValueError:
            messagebox.showerror("Settings", "Token limit must be ≥ 1000 and excerpts ≥ 1.", parent=self)
            return
        s = self.app.settings
        s.model = self.model.get().strip() or answerer.DEFAULT_MODEL
        s.whisper_model = self.whisper.get().strip() or "base"
        s.whisper_language = self.lang.get().strip()
        s.api_key = self.key.get().strip()
        s.max_textbook_tokens = max_tokens
        s.chunks_per_question = top_k
        try:
            s.save()
        except OSError as exc:
            messagebox.showerror("Settings", f"Couldn't save settings: {exc}", parent=self)
            return
        self.app.on_settings_changed()
        self.destroy()


class ManualEntryDialog(tk.Toplevel):
    def __init__(self, app: "App", initial: str = ""):
        super().__init__(app.root)
        self.app = app
        self.title("Paste questions")
        self.transient(app.root)
        self.geometry("720x620")
        frm = ttk.Frame(self, padding=10)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text=form_parser.MANUAL_HELP, justify="left", foreground="#444").pack(anchor="w")
        self.text = tk.Text(frm, wrap="word", height=16, undo=True)
        self.text.pack(fill="both", expand=True, pady=8)
        self.text.insert("1.0", initial)
        btns = ttk.Frame(frm)
        btns.pack(fill="x")
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="right", padx=4)
        ttk.Button(btns, text="Use these questions", command=self.ok).pack(side="right")
        self.text.focus_set()
        self.grab_set()

    def ok(self):
        try:
            questions = form_parser.parse_manual_questions(self.text.get("1.0", "end"))
        except form_parser.FormParseError as exc:
            messagebox.showerror("Paste questions", str(exc), parent=self)
            return
        self.app.set_questions(questions, "Questions entered by hand")
        self.destroy()


# ---------------------------------------------------------------------- app


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.settings = Settings.load()
        self.questions: list[Question] = []
        self.form_title = ""
        self.book: textbook.Textbook | None = None
        self.book_ctx: textbook.TextbookContext | None = None
        self.answers: dict[str, answerer.Answer] = {}
        self.recorder = audio.Recorder()
        self.transcriber = audio.Transcriber(self.settings.whisper_model, self.settings.whisper_language)
        self._ui_queue: queue.Queue = queue.Queue()
        self._busy_answering = False

        root.title(APP_NAME)
        root.geometry("1100x760")
        root.minsize(860, 560)
        self._build_ui()
        root.after(100, self._drain_ui_queue)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------------------------------------------------------- threading

    def run_bg(self, work, on_done=None, on_error=None):
        """Run work() in a thread; call on_done(result) / on_error(exc) on the UI thread."""

        def runner():
            try:
                result = work()
            except Exception as exc:  # reported in the UI
                if on_error:
                    self.ui(on_error, exc)
                return
            if on_done:
                self.ui(on_done, result)

        threading.Thread(target=runner, daemon=True).start()

    def ui(self, fn, *args):
        """Schedule fn(*args) on the Tk thread (safe from any thread)."""
        self._ui_queue.put((fn, args))

    def _drain_ui_queue(self):
        try:
            while True:
                fn, args = self._ui_queue.get_nowait()
                try:
                    fn(*args)
                except Exception as exc:
                    self.set_status(f"Error: {exc}")
        except queue.Empty:
            pass
        self.root.after(100, self._drain_ui_queue)

    def set_status(self, text: str):
        self.status.set(text)

    def error(self, title: str, message: str):
        self.set_status(f"{title}: {message}")
        messagebox.showerror(title, message, parent=self.root)

    # -------------------------------------------------------------- layout

    def _build_ui(self):
        style = ttk.Style()
        if "clam" in style.theme_names() and sys.platform.startswith("linux"):
            style.theme_use("clam")
        style.configure("Accent.TButton", font=("TkDefaultFont", 10, "bold"))

        top = ttk.Frame(self.root, padding=(10, 10, 10, 4))
        top.pack(fill="x")
        ttk.Label(top, text="Google Form URL:").pack(side="left")
        self.url_var = tk.StringVar()
        url_entry = ttk.Entry(top, textvariable=self.url_var)
        url_entry.pack(side="left", fill="x", expand=True, padx=6)
        url_entry.bind("<Return>", lambda e: self.load_form())
        self.load_btn = ttk.Button(top, text="Load form", command=self.load_form, style="Accent.TButton")
        self.load_btn.pack(side="left")
        ttk.Button(top, text="Open saved page…", command=self.open_saved_page).pack(side="left", padx=(6, 0))
        ttk.Button(top, text="Paste questions…", command=self.open_manual).pack(side="left", padx=6)
        ttk.Button(top, text="Settings", command=lambda: SettingsDialog(self)).pack(side="left")

        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=10, pady=4)
        self._build_questions_tab()
        self._build_textbook_tab()
        self._build_listening_tab()
        self._build_answers_tab()

        self.status = tk.StringVar(value="Paste a form URL and click Load form.")
        ttk.Label(self.root, textvariable=self.status, anchor="w", padding=(10, 4), relief="sunken").pack(
            fill="x", side="bottom"
        )

    def _build_questions_tab(self):
        tab = ttk.Frame(self.nb, padding=8)
        self.nb.add(tab, text="1. Questions")
        self.form_label = ttk.Label(tab, text="No form loaded.", font=("TkDefaultFont", 11, "bold"))
        self.form_label.pack(anchor="w")

        pane = ttk.PanedWindow(tab, orient="vertical")
        pane.pack(fill="both", expand=True, pady=6)

        tree_frame = ttk.Frame(pane)
        cols = ("n", "listening", "skip", "type", "title")
        self.tree = ttk.Treeview(tree_frame, columns=cols, show="headings", selectmode="extended")
        for col, text, width, stretch in (
            ("n", "#", 40, False),
            ("listening", "Listening", 80, False),
            ("skip", "Skip", 70, False),
            ("type", "Type", 120, False),
            ("title", "Question", 600, True),
        ):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, stretch=stretch, anchor="w" if col == "title" else "center")
        vbar = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vbar.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vbar.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._show_question_detail())
        self.tree.bind("<Double-1>", lambda e: self.toggle_listening())
        self.tree.bind("<space>", lambda e: self.toggle_listening())
        pane.add(tree_frame, weight=3)

        self.detail = tk.Text(pane, height=7, wrap="word", state="disabled", background="#fafafa")
        pane.add(self.detail, weight=1)

        btns = ttk.Frame(tab)
        btns.pack(fill="x")
        ttk.Button(btns, text="Toggle listening (double-click)", command=self.toggle_listening).pack(side="left")
        ttk.Button(btns, text="Toggle skip", command=self.toggle_skip).pack(side="left", padx=6)
        ttk.Button(btns, text="Edit as text…", command=self.edit_questions_as_text).pack(side="left")
        self.answer_all_btn = ttk.Button(btns, text="Answer all", command=self.answer_all, style="Accent.TButton")
        self.answer_all_btn.pack(side="right")
        self.answer_sel_btn = ttk.Button(btns, text="Answer selected", command=self.answer_selected)
        self.answer_sel_btn.pack(side="right", padx=6)

    def _build_textbook_tab(self):
        tab = ttk.Frame(self.nb, padding=8)
        self.nb.add(tab, text="2. Textbook")
        row = ttk.Frame(tab)
        row.pack(fill="x")
        ttk.Button(row, text="Choose textbook (PDF, DOCX, TXT)…", command=self.choose_textbook).pack(side="left")
        ttk.Button(row, text="Remove", command=self.clear_textbook).pack(side="left", padx=6)
        self.book_label = ttk.Label(tab, text="No textbook loaded. Answers will rely on general knowledge.", wraplength=900)
        self.book_label.pack(anchor="w", pady=8)

        offset_row = ttk.Frame(tab)
        offset_row.pack(fill="x", pady=(0, 8))
        ttk.Label(offset_row, text="Page numbers: printed page").pack(side="left")
        self.printed_var = tk.StringVar()
        ttk.Entry(offset_row, textvariable=self.printed_var, width=6).pack(side="left", padx=4)
        ttk.Label(offset_row, text="is PDF page").pack(side="left")
        self.pdfpage_var = tk.StringVar()
        ttk.Entry(offset_row, textvariable=self.pdfpage_var, width=6).pack(side="left", padx=4)
        ttk.Button(offset_row, text="Apply", command=self.apply_page_offset).pack(side="left", padx=4)
        ttk.Label(
            offset_row,
            text="Open the PDF, find any page with a printed number, and enter both numbers, "
            "so 'p.74' in the form finds the right page.",
            foreground="#666",
            wraplength=520,
        ).pack(side="left", padx=8)
        ttk.Label(tab, text="Preview:").pack(anchor="w")
        self.book_preview = tk.Text(tab, wrap="word", state="disabled", background="#fafafa")
        self.book_preview.pack(fill="both", expand=True)

    def _build_listening_tab(self):
        tab = ttk.Frame(self.nb, padding=8)
        self.nb.add(tab, text="3. Listening")
        ttk.Label(
            tab,
            text="Click Start, play the video out loud near your microphone, then click Stop. "
            "The audio is transcribed on this computer with Whisper. Fix any mistakes in the box below; "
            "questions marked 'Listening' will use it.",
            wraplength=900,
            justify="left",
        ).pack(anchor="w")
        row = ttk.Frame(tab)
        row.pack(fill="x", pady=8)
        self.start_btn = ttk.Button(row, text="● Start listening", command=self.start_listening, style="Accent.TButton")
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(row, text="■ Stop", command=self.stop_listening, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        ttk.Button(row, text="Clear transcript", command=lambda: self.transcript.delete("1.0", "end")).pack(side="left")
        self.rec_label = ttk.Label(row, text="")
        self.rec_label.pack(side="left", padx=12)
        self.transcript = tk.Text(tab, wrap="word", undo=True)
        self.transcript.pack(fill="both", expand=True)

    def _build_answers_tab(self):
        tab = ttk.Frame(self.nb, padding=8)
        self.nb.add(tab, text="4. Answers")
        row = ttk.Frame(tab)
        row.pack(fill="x", pady=(0, 6))
        self.answers_label = ttk.Label(row, text="No answers yet.")
        self.answers_label.pack(side="left")
        ttk.Button(row, text="Export all…", command=self.export_all).pack(side="right")
        ttk.Label(
            tab,
            text="Suggestions only: check each one before entering it in the form yourself. "
            "Low-confidence answers are highlighted in yellow.",
            foreground="#666",
        ).pack(anchor="w")
        self.cards = ScrollableFrame(tab)
        self.cards.pack(fill="both", expand=True, pady=4)

    # ------------------------------------------------------------- questions

    def load_form(self):
        url = self.url_var.get()
        try:
            form_parser.normalize_form_url(url)
        except form_parser.FormParseError as exc:
            self.error("Bad URL", str(exc))
            return
        self.load_btn.configure(state="disabled")
        self.set_status("Loading form…")

        def done(form: form_parser.Form):
            self.load_btn.configure(state="normal")
            self.set_questions(form.questions, form.title)

        def failed(exc):
            self.load_btn.configure(state="normal")
            msg = str(exc) if isinstance(exc, form_parser.FormParseError) else f"{type(exc).__name__}: {exc}"
            if msg == form_parser.SIGN_IN_HELP:
                if messagebox.askyesno("Sign-in required", f"{msg}\n\nOpen a saved page now?", parent=self.root):
                    self.open_saved_page()
                self.set_status("Form needs sign-in: use Open saved page….")
                return
            if messagebox.askyesno(
                "Couldn't load the form",
                f"{msg}\n\nDo you want to paste the questions in by hand instead?",
                parent=self.root,
            ):
                self.open_manual()
            self.set_status("Form not loaded.")

        self.run_bg(lambda: form_parser.load_form(url), done, failed)

    def open_saved_page(self):
        path = filedialog.askopenfilename(
            parent=self.root,
            title="Open the form page you saved from your browser",
            filetypes=[("Web page", "*.html *.htm *.mhtml"), ("All files", "*.*")],
        )
        if not path:
            return
        self.set_status("Reading saved page…")

        def failed(exc):
            msg = str(exc) if isinstance(exc, form_parser.FormParseError) else f"{type(exc).__name__}: {exc}"
            self.error("Saved page", msg)

        self.run_bg(
            lambda: form_parser.load_form_file(path),
            lambda form: self.set_questions(form.questions, form.title),
            failed,
        )

    def open_manual(self):
        ManualEntryDialog(self)

    def edit_questions_as_text(self):
        lines = []
        for q in self.questions:
            tags = []
            if q.qtype == form_parser.CHECKBOXES:
                tags.append("[checkboxes]")
            elif q.qtype == form_parser.DROPDOWN:
                tags.append("[dropdown]")
            elif q.qtype == form_parser.SHORT_ANSWER:
                tags.append("[short]")
            if q.listening:
                tags.append("[listening]")
            if q.personal:
                tags.append("[skip]")
            block = [f"{q.title} {' '.join(tags)}".strip()]
            block += [f"- {o}" for o in q.options]
            lines.append("\n".join(block))
        ManualEntryDialog(self, "\n\n".join(lines))

    def set_questions(self, questions: list[Question], title: str):
        self.questions = questions
        self.form_title = title
        self.answers.clear()
        self._refresh_tree()
        self._render_answers()
        n_listen = sum(q.listening for q in questions)
        n_skip = sum(q.personal for q in questions)
        self.form_label.configure(text=f"{title} — {len(questions)} questions ({n_listen} marked listening)")
        msg = f"Loaded {len(questions)} questions. Check which ones are listening questions."
        if n_skip:
            msg += f" {n_skip} ask for your own info (name, ID…) and will be skipped."
        self.set_status(msg)
        self.nb.select(0)

    def _refresh_tree(self):
        selected = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        for i, q in enumerate(self.questions):
            ans = self.answers.get(q.id)
            tag = ()
            if q.personal:
                tag = ("skipped",)
            elif ans is not None:
                tag = ("error",) if ans.error else (("low",) if ans.is_low_confidence else ("done",))
            self.tree.insert(
                "", "end", iid=q.id, tags=tag,
                values=(i + 1, "✓" if q.listening else "", "personal" if q.personal else "", q.type_label, q.title),
            )
        self.tree.tag_configure("low", background=LOW_BG)
        self.tree.tag_configure("error", background=ERROR_BG)
        self.tree.tag_configure("done", background="#e8f5e9")
        self.tree.tag_configure("skipped", foreground="#888")
        keep = [iid for iid in selected if self.tree.exists(iid)]
        if keep:
            self.tree.selection_set(keep)

    def _show_question_detail(self):
        sel = self.tree.selection()
        q = self._question(sel[0]) if sel else None
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        if q:
            text = q.title
            if q.description:
                text += f"\n{q.description}"
            if q.section:
                text += f"\nSection: {q.section}"
            if q.options:
                text += "\n\nOptions:\n" + "\n".join(f"  • {o}" for o in q.options)
            self.detail.insert("1.0", text)
        self.detail.configure(state="disabled")

    def _question(self, qid: str) -> Question | None:
        return next((q for q in self.questions if q.id == qid), None)

    def toggle_listening(self):
        sel = self.tree.selection()
        if not sel:
            self.set_status("Select one or more questions first.")
            return
        qs = [self._question(i) for i in sel]
        new_value = not all(q.listening for q in qs if q)
        for q in qs:
            if q:
                q.listening = new_value
        self._refresh_tree()
        n_listen = sum(q.listening for q in self.questions)
        self.form_label.configure(
            text=f"{self.form_title} — {len(self.questions)} questions ({n_listen} marked listening)"
        )

    def toggle_skip(self):
        sel = self.tree.selection()
        if not sel:
            self.set_status("Select one or more questions first.")
            return
        qs = [q for q in (self._question(i) for i in sel) if q]
        new_value = not all(q.personal for q in qs)
        for q in qs:
            q.personal = new_value
            self.answers.pop(q.id, None)
        self._refresh_tree()
        self._render_answers()

    # -------------------------------------------------------------- textbook

    def choose_textbook(self):
        path = filedialog.askopenfilename(
            parent=self.root,
            title="Choose textbook",
            filetypes=[("Documents", "*.pdf *.docx *.txt *.md"), ("All files", "*.*")],
        )
        if not path:
            return
        self.book_label.configure(text=f"Reading {Path(path).name}…")
        self.set_status("Extracting text from the textbook…")
        max_tokens, top_k = self.settings.max_textbook_tokens, self.settings.chunks_per_question
        offset = self.settings.page_offsets.get(Path(path).name)

        def work():
            book = textbook.load_textbook(path)
            return book, textbook.TextbookContext(book, max_tokens=max_tokens, top_k=top_k, page_offset=offset)

        def done(result):
            self.book, self.book_ctx = result
            self._show_textbook()
            self.set_status(f"Textbook loaded: {self.book.name}")

        def failed(exc):
            self.book_label.configure(text="No textbook loaded.")
            self.error("Textbook", str(exc))

        self.run_bg(work, done, failed)

    def _show_textbook(self):
        if not self.book or not self.book_ctx:
            self.book_label.configure(text="No textbook loaded. Answers will rely on general knowledge.")
            preview = ""
        else:
            self.book_label.configure(
                text=f"{self.book.name}: {len(self.book.pages)} pages/sections, "
                f"{self.book.char_count:,} characters. {self.book_ctx.mode_description}"
            )
            offset = self.book_ctx.page_offset
            if offset is not None and not self.pdfpage_var.get():
                self.printed_var.set("1")
                self.pdfpage_var.set(str(1 + offset))
            if self.book.scanned:
                preview = (
                    "This PDF is a scan, so there is no text to preview. That's fine: when a question "
                    "(or its form section) mentions a page such as p.74, that page and the next one "
                    "are sent to Claude as images.\n\nSet the page numbers above first, or p.74 will "
                    "be read as the 74th page of the file."
                )
            else:
                preview = self.book_ctx.full_text[:20_000]
            if len(self.book_ctx.full_text) > 20_000:
                preview += "\n\n[… preview truncated; the full text is used for answering …]"
        self.book_preview.configure(state="normal")
        self.book_preview.delete("1.0", "end")
        self.book_preview.insert("1.0", preview)
        self.book_preview.configure(state="disabled")

    def _rebuild_book_ctx(self):
        if self.book:
            self.book_ctx = textbook.TextbookContext(
                self.book,
                max_tokens=self.settings.max_textbook_tokens,
                top_k=self.settings.chunks_per_question,
                page_offset=self.settings.page_offsets.get(self.book.name),
            )
            self._show_textbook()

    def apply_page_offset(self):
        if not self.book:
            self.error("Page numbers", "Load a textbook first.")
            return
        try:
            printed = int(self.printed_var.get().strip())
            pdf_page = int(self.pdfpage_var.get().strip())
        except ValueError:
            self.error("Page numbers", "Enter two whole numbers, e.g. printed page 65 is PDF page 75.")
            return
        if not 1 <= pdf_page <= len(self.book.pages):
            self.error("Page numbers", f"The PDF has {len(self.book.pages)} pages.")
            return
        self.settings.page_offsets[self.book.name] = pdf_page - printed
        try:
            self.settings.save()
        except OSError:
            pass
        self._rebuild_book_ctx()
        self.set_status(f"Printed page N is now PDF page N{pdf_page - printed:+d}.")

    def clear_textbook(self):
        self.book = self.book_ctx = None
        self._show_textbook()

    # ------------------------------------------------------------- listening

    def start_listening(self):
        try:
            self.recorder.start()
        except audio.AudioError as exc:
            self.error("Microphone", str(exc))
            return
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.set_status("Recording… play the audio out loud now.")
        self._tick_recording()

    def _tick_recording(self):
        if self.recorder.is_recording:
            secs = int(self.recorder.elapsed)
            self.rec_label.configure(text=f"Recording {secs // 60}:{secs % 60:02d}", foreground="#c62828")
            self.root.after(500, self._tick_recording)

    def stop_listening(self):
        try:
            samples = self.recorder.stop()
        except Exception as exc:
            self.start_btn.configure(state="normal")
            self.stop_btn.configure(state="disabled")
            self.error("Microphone", f"Couldn't stop recording: {exc}")
            return
        self.stop_btn.configure(state="disabled")
        seconds = len(samples) / audio.SAMPLE_RATE
        self.rec_label.configure(
            text=f"Transcribing {seconds:.0f}s with Whisper '{self.settings.whisper_model}'… "
            "(the first run downloads the model)",
            foreground="#444",
        )
        self.set_status("Transcribing…")
        self.transcriber.model_size = self.settings.whisper_model
        self.transcriber.language = self.settings.whisper_language or None

        def progress(t):
            self.ui(lambda: self.rec_label.configure(text=f"Transcribing… {t:.0f}s / {seconds:.0f}s"))

        def done(text: str):
            self.start_btn.configure(state="normal")
            existing = self.transcript.get("1.0", "end").strip()
            self.transcript.insert("end", ("\n\n" if existing else "") + text)
            self.rec_label.configure(text=f"Done: {seconds:.0f}s transcribed. Edit the text if needed.")
            self.set_status("Transcript ready.")

        def failed(exc):
            self.start_btn.configure(state="normal")
            self.rec_label.configure(text="")
            self.error("Transcription", str(exc))

        self.run_bg(lambda: self.transcriber.transcribe(samples, progress), done, failed)

    # --------------------------------------------------------------- answering

    def on_settings_changed(self):
        self.set_status("Settings saved.")
        self._rebuild_book_ctx()

    def answer_selected(self):
        ids = set(self.tree.selection())
        qs = [q for q in self.questions if q.id in ids]
        if not qs:
            self.set_status("Select questions first, or click Answer all.")
            return
        self._answer(qs)

    def answer_all(self):
        if not self.questions:
            self.error("No questions", "Load a form or paste questions first.")
            return
        self._answer(list(self.questions))

    def _answer(self, qs: list[Question]):
        if self._busy_answering:
            self.set_status("Already answering; please wait.")
            return
        try:
            client = answerer.create_client(answerer.resolve_api_key(self.settings.api_key))
        except answerer.AnswerError as exc:
            self.error("API key", str(exc))
            return

        transcript = self.transcript.get("1.0", "end").strip()
        if any(q.listening and not q.personal for q in qs) and not transcript:
            if not messagebox.askyesno(
                "No transcript",
                "Some questions are marked as listening questions, but the transcript is empty.\n\n"
                "Answer anyway? (Those answers will be low confidence.)",
                parent=self.root,
            ):
                return

        bot = answerer.Answerer(client, model=self.settings.model, textbook=self.book_ctx)
        self._busy_answering = True
        self.answer_all_btn.configure(state="disabled")
        self.answer_sel_btn.configure(state="disabled")
        total = len(qs)
        counter = {"done": 0}
        self.set_status(f"Asking Claude ({bot.model})… 0/{total}")
        self.nb.select(3)

        def one(q):
            result = bot.answer(q, transcript if q.listening else "")
            self.ui(got, result)

        def got(result: answerer.Answer):
            counter["done"] += 1
            self.answers[result.question.id] = result
            self._render_answers()
            self._refresh_tree()
            self.set_status(f"Asking Claude ({bot.model})… {counter['done']}/{total}")

        def work():
            with ThreadPoolExecutor(max_workers=PARALLEL_REQUESTS) as pool:
                list(pool.map(one, qs))

        def finished(_=None):
            self._busy_answering = False
            self.answer_all_btn.configure(state="normal")
            self.answer_sel_btn.configure(state="normal")
            done = [self.answers[q.id] for q in qs if q.id in self.answers]
            errors = [a for a in done if a.error]
            skipped = [a for a in done if a.skipped]
            low = [a for a in done if a.is_low_confidence]
            msg = f"Answered {len(done) - len(errors) - len(skipped)}/{total}."
            if skipped:
                msg += f" {len(skipped)} personal question(s) skipped."
            if low:
                msg += f" {len(low)} low confidence."
            if errors:
                msg += f" {len(errors)} failed: {errors[0].error}"
            self.set_status(msg)

        def crashed(exc):
            finished()
            self.error("Answering", f"{type(exc).__name__}: {exc}")

        self.run_bg(work, finished, crashed)

    # ----------------------------------------------------------------- results

    def _ordered_answers(self) -> list[answerer.Answer]:
        return [self.answers[q.id] for q in self.questions if q.id in self.answers]

    def _render_answers(self):
        for child in self.cards.inner.winfo_children():
            child.destroy()
        answers = self._ordered_answers()
        if not answers:
            self.answers_label.configure(text="No answers yet.")
            return
        low = sum(a.is_low_confidence for a in answers)
        errs = sum(bool(a.error) for a in answers)
        self.answers_label.configure(
            text=f"{len(answers)} answers · {low} low confidence · {errs} errors"
        )
        index = {q.id: i + 1 for i, q in enumerate(self.questions)}
        for a in answers:
            self._card(a, index.get(a.question.id, 0))

    def _card(self, a: answerer.Answer, number: int):
        bg = ERROR_BG if a.error else (LOW_BG if a.is_low_confidence else ("#eeeeee" if a.skipped else CARD_BG))
        card = tk.Frame(self.cards.inner, background=bg, highlightbackground="#d0d0d8", highlightthickness=1)
        card.pack(fill="x", padx=6, pady=5)
        wrap = 900

        head = tk.Frame(card, background=bg)
        head.pack(fill="x", padx=10, pady=(8, 2))
        listen = " · listening" if a.question.listening else ""
        tk.Label(
            head, text=f"{number}. {a.question.title}", background=bg, anchor="w", justify="left",
            font=("TkDefaultFont", 10, "bold"), wraplength=wrap - 120,
        ).pack(side="left", fill="x", expand=True)
        if not a.error and not a.skipped:
            ttk.Button(head, text="Copy", command=lambda: self.copy(a.answer_text)).pack(side="right")

        def line(label, value, **kw):
            row = tk.Frame(card, background=bg)
            row.pack(fill="x", padx=10, pady=1)
            tk.Label(row, text=label, width=12, anchor="nw", background=bg, foreground="#555").pack(side="left", anchor="n")
            tk.Label(row, text=value, anchor="w", justify="left", background=bg, wraplength=wrap - 140, **kw).pack(
                side="left", fill="x", expand=True
            )

        line("Type", f"{a.question.type_label}{listen}", foreground="#555")
        if a.error:
            line("Error", a.error, foreground="#b71c1c")
        elif a.skipped:
            line("Skipped", "This asks for your own information. Fill it in yourself.", foreground="#555")
        else:
            line("Answer", a.answer_text, font=("TkDefaultFont", 11, "bold"))
            line("Explanation", a.explanation)
            line("Source", a.source, foreground="#333")
            colors = {"high": "#2e7d32", "medium": "#ef6c00", "low": "#c62828"}
            line("Confidence", a.confidence.upper(), foreground=colors.get(a.confidence, "#333"),
                 font=("TkDefaultFont", 10, "bold"))
            for note in a.notes:
                line("Note", note, foreground="#8d6e00")
        tk.Frame(card, height=6, background=bg).pack()

    def copy(self, text: str):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.set_status("Copied to clipboard.")

    def export_all(self):
        answers = self._ordered_answers()
        if not answers:
            self.error("Export", "There are no answers to export yet.")
            return
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title="Export answers",
            defaultextension=".md",
            filetypes=[("Markdown", "*.md"), ("Text", "*.txt")],
            initialfile="answers.md",
        )
        if not path:
            return
        title = f"Suggested answers: {self.form_title}" if self.form_title else "Suggested answers"
        if path.lower().endswith(".txt"):
            content = answerer.export_text(answers, title)
        else:
            content = answerer.export_markdown(answers, title)
        try:
            Path(path).write_text(content, encoding="utf-8")
        except OSError as exc:
            self.error("Export", f"Couldn't write the file: {exc}")
            return
        self.set_status(f"Exported {len(answers)} answers to {path}")

    def on_close(self):
        if self.recorder.is_recording:
            try:
                self.recorder.stop()
            except Exception:
                pass
        self.root.destroy()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()

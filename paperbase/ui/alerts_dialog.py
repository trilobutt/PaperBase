"""The Citation alerts window: check Gmail, then import the papers the alerts listed.

Amber, like the rest of the import family. Three islands over a control strip: the mailbox
(a run reads the alerts label, records each citing paper and bins the email), the import
queue (days of work, paced by Unpaywall's daily limit), and the activity log. Non-modal
and hidden on close, so a run carries on behind the main window.
"""

from collections.abc import Callable
from pathlib import Path

from PyQt6.QtCore import QObject, Qt, QThread, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QShowEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from paperbase.core.alert_harvest import AlertHarvestWorker
from paperbase.core.alert_import import AlertImportController
from paperbase.core.alert_ledger import AlertLedger, FailedItem, QueueCounts
from paperbase.core.alert_mail import GmailAlerts, read_app_password
from paperbase.core.categoriser import EmbeddingCategoriser
from paperbase.core.db import Database
from paperbase.core.import_gate import ImportGate
from paperbase.core.indexer import Indexer
from paperbase.core.vectors import VectorStore
from paperbase.ui import theme
from paperbase.ui.glass import CanvasBackdrop, EmptyState, GlassPanel, StackFader, accent_glow
from paperbase.ui.settings_dialog import Settings

MAX_LOG_LINES = 40
RECENT_FAILURES = 500

# The import worker's reason codes, said the way a reader would say them.
REASON_TEXT = {
    "no_oa_pdf": "No free copy found",
    "http_error": "Download refused or failed",
    "not_pdf": "Link did not lead to a PDF",
    "no_doi_no_pdf": "Page had neither a DOI nor a PDF",
}


UNEXPECTED = "Unexpected error"


def reason_text(code: str) -> str:
    """A reason code as a reader would say it. Anything else is a raw exception message,
    which all reads as one reason here; the saved list keeps the message itself."""
    return REASON_TEXT.get(code, UNEXPECTED)


def fold_reasons(summary: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """(reason text, count), commonest first, with every unexpected error counted as one."""
    folded: dict[str, int] = {}
    for code, n in summary:
        text = reason_text(code)
        folded[text] = folded.get(text, 0) + n
    return sorted(folded.items(), key=lambda pair: -pair[1])


class LedgerRead(QThread):
    """One read of alerts.db on its own connection, off the UI thread.

    Over half a million queue rows a count or a failure listing takes up to a second, and
    the first open after an upgrade builds the ledger's indexes, which takes several.
    """

    loaded = pyqtSignal(object)

    def __init__(
        self, path: Path, read: Callable[[AlertLedger], object], parent: QObject | None = None
    ) -> None:
        super().__init__(parent)
        self._path = path
        self._read = read

    def run(self) -> None:
        # A sqlite3.DatabaseError leaves run() for DatabaseFault, which ends the application.
        ledger = AlertLedger(self._path)
        ledger.open()
        try:
            result = self._read(ledger)
        finally:
            ledger.close()
        self.loaded.emit(result)


def _amber_bar() -> QProgressBar:
    bar = QProgressBar()
    bar.setProperty("accent", "amber")
    bar.setTextVisible(False)
    bar.setRange(0, 1)
    bar.setValue(0)
    return bar


def _count_row(*labels: QLabel) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(theme.SPACE * 2)
    for label in labels:
        row.addWidget(label)
    row.addStretch()
    return row


class AlertsDialog(QDialog):
    import_finished = pyqtSignal()
    batch_settled = pyqtSignal()
    database_failed = pyqtSignal(str)   # from an import batch; MainWindow ends the app

    def __init__(
        self,
        db: Database,
        indexer: Indexer,
        settings: Settings,
        data_dir: Path,
        gate: ImportGate,
        categoriser: EmbeddingCategoriser | None = None,
        vector_store: VectorStore | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Citation alerts")
        self.setMinimumSize(720, 680)
        self.setWindowFlag(Qt.WindowType.Window)  # non-modal independent window

        self._settings = settings
        self._ledger_path = data_dir / "alerts.db"
        self._library_db = data_dir / "paperbase.db"
        self._harvest: AlertHarvestWorker | None = None
        self._stop_requested = False
        self._build_ui()

        self._controller = AlertImportController(
            self._ledger_path, db, indexer, settings, gate,
            categoriser=categoriser, vector_store=vector_store, parent=self,
        )
        self._controller.counts_changed.connect(self._show_counts)
        self._controller.batch_progress.connect(self._on_batch_progress)
        self._controller.state_changed.connect(self._import_state.setText)
        self._controller.log_message.connect(self._log)
        self._controller.counts_changed.connect(lambda _c: self.batch_settled.emit())
        self._controller.finished.connect(self._on_import_finished)
        self._controller.database_failed.connect(self.database_failed)

        self._import_state.setText("Counting the queue…")
        self._counts_read: LedgerRead | None = LedgerRead(
            self._ledger_path, lambda ledger: ledger.counts(), self
        )
        self._counts_read.loaded.connect(self._on_first_counts)
        self._counts_read.start()

    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        backdrop = CanvasBackdrop(self)
        root.addWidget(backdrop)

        layout = QVBoxLayout(backdrop)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(20)
        layout.addWidget(self._build_mail_panel())
        layout.addWidget(self._build_import_panel())
        layout.addWidget(self._build_log_panel(), 1)
        layout.addWidget(self._build_control_bar())

    def _build_mail_panel(self) -> GlassPanel:
        panel = GlassPanel("Gmail", accent=theme.ACCENT_AMBER)

        self._mail_source = QLabel()
        self._mail_source.setObjectName("FieldNote")
        self._mail_source.setWordWrap(True)
        panel.content_layout.addWidget(self._mail_source)

        # The bar and counts appear with the first mail check: before one, a row of zeros
        # says nothing the source line has not already said.
        self._mail_bar = _amber_bar()
        self._mail_bar.hide()
        panel.content_layout.addWidget(self._mail_bar)

        self._lbl_read = QLabel()
        self._lbl_found = QLabel()
        self._lbl_binned = QLabel()
        counts_row = _count_row(self._lbl_read, self._lbl_found, self._lbl_binned)
        counts_row.setContentsMargins(0, 0, 0, 0)
        self._mail_counts = QWidget()
        self._mail_counts.setLayout(counts_row)
        self._mail_counts.hide()
        panel.content_layout.addWidget(self._mail_counts)

        # Shown only when the mailbox could not be read: the import still runs on what
        # the ledger already holds, so this says why no new mail was checked.
        self._mail_error = QLabel()
        self._mail_error.setWordWrap(True)
        self._mail_error.setStyleSheet(f"color: {theme.ACCENT_RED};")
        self._mail_error.hide()
        panel.content_layout.addWidget(self._mail_error)
        return panel

    def _build_import_panel(self) -> GlassPanel:
        panel = GlassPanel("Import", accent=theme.ACCENT_AMBER)

        self._failures_btn = QPushButton("Failed papers…")
        self._failures_btn.clicked.connect(self._open_failures)
        panel.add_header_widget(self._failures_btn)

        self._import_bar = _amber_bar()
        # Lit only while a batch is actually moving, the same rule as the Import window.
        self._bar_glow = accent_glow(self._import_bar, theme.ACCENT_AMBER)
        self._bar_glow.setEnabled(False)
        panel.content_layout.addWidget(self._import_bar)

        self._lbl_done = QLabel("Added or already held 0")
        self._lbl_failed = QLabel("Failed 0")
        self._lbl_left = QLabel("Left 0")
        panel.content_layout.addLayout(
            _count_row(self._lbl_done, self._lbl_failed, self._lbl_left)
        )

        self._import_state = QLabel("Ready")
        self._import_state.setWordWrap(True)
        self._lbl_batch = QLabel("")
        self._lbl_batch.setObjectName("FieldNote")
        state_row = QHBoxLayout()
        state_row.setSpacing(theme.SPACE * 2)
        state_row.addWidget(self._import_state, 1)
        state_row.addWidget(self._lbl_batch)
        panel.content_layout.addLayout(state_row)
        return panel

    def _build_log_panel(self) -> GlassPanel:
        panel = GlassPanel("Activity", accent=theme.ACCENT_AMBER)
        self._log_view = QListWidget()
        self._log_view.setObjectName("LogView")
        self._log_view.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        # Errors carry paths and addresses: wrap them rather than hide their tails.
        self._log_view.setWordWrap(True)
        self._log_view.setResizeMode(QListWidget.ResizeMode.Adjust)
        self._log_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._log_stack = QStackedWidget()
        StackFader(self._log_stack)
        self._log_stack.addWidget(EmptyState(
            "Nothing has run yet",
            "Each mail check and import batch adds a line here as it goes.",
        ))
        self._log_stack.addWidget(self._log_view)
        panel.content_layout.addWidget(self._log_stack, 1)
        return panel

    def _build_control_bar(self) -> GlassPanel:
        bar = GlassPanel(chrome=True)
        bar.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(theme.SPACE)

        self._start_btn = QPushButton("Check mail and import")
        self._start_btn.setObjectName("primary")
        self._start_btn.clicked.connect(self._start)
        self._pause_btn = QPushButton("Pause")
        self._pause_btn.setEnabled(False)
        self._pause_btn.clicked.connect(self._toggle_pause)
        self._stop_btn = QPushButton("Stop")
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._stop)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)

        row.addWidget(self._start_btn)
        row.addWidget(self._pause_btn)
        row.addWidget(self._stop_btn)
        row.addStretch()
        row.addWidget(close_btn)
        bar.content_layout.addLayout(row)
        return bar

    # ------------------------------------------------------------------

    def showEvent(self, event: QShowEvent | None) -> None:
        account = self._settings.alerts_account or self._settings.user_email
        self._mail_source.setText(
            f"Label “{self._settings.alerts_label}” on {account or 'no account set'}. "
            "Each alert is moved to the Bin once its papers are recorded."
        )
        super().showEvent(event)
        if not self.is_busy():
            self._start_btn.setFocus()

    def _on_first_counts(self, counts: QueueCounts) -> None:
        self._counts_read = None
        # A run started meanwhile has already shown fresher numbers and its own state.
        if self._harvest is None and not self._controller.is_running():
            self._show_counts(counts)
            self._import_state.setText("Ready")

    def _start(self) -> None:
        self._stop_requested = False
        self._mail_error.hide()
        self._start_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._pause_btn.setEnabled(False)
        self._import_state.setText("Waiting for the mail check")
        self._mail_bar.setRange(0, 0)   # busy until Gmail reports the label's size
        self._mail_bar.show()
        self._mail_counts.hide()

        account = self._settings.alerts_account or self._settings.user_email
        label = self._settings.alerts_label

        def mailbox() -> GmailAlerts:
            return GmailAlerts(account, read_app_password(), label)

        self._harvest = AlertHarvestWorker(self._ledger_path, self._library_db, mailbox)
        self._harvest.progress.connect(self._on_mail_progress)
        self._harvest.log_message.connect(self._log)
        self._harvest.failed.connect(self._on_mail_failed)
        self._harvest.finished.connect(self._on_harvest_finished)
        self._log("Checking Gmail…")
        self._harvest.start()

    def _on_mail_progress(self, read: int, total: int, papers: int, binned: int) -> None:
        self._mail_bar.setRange(0, max(total, 1))
        self._mail_bar.setValue(read)
        self._mail_counts.show()
        self._lbl_read.setText(f"Read {read:,} of {total:,}")
        self._lbl_found.setText(f"Papers found {papers:,}")
        self._lbl_binned.setText(f"Binned {binned:,}")

    def _on_mail_failed(self, reason: str) -> None:
        self._mail_error.setText(reason)
        self._mail_error.show()
        self._log(reason)

    def _on_harvest_finished(self) -> None:
        if self._mail_bar.maximum() == 0:   # the mailbox never opened
            self._mail_bar.hide()
        if self._harvest is not None:
            self._harvest.deleteLater()
            self._harvest = None
        if self._stop_requested:
            self._on_import_finished()
            self._import_state.setText("Stopped")
            return
        self._pause_btn.setEnabled(True)
        self._bar_glow.setEnabled(True)
        self._controller.start()

    def _toggle_pause(self) -> None:
        if self._pause_btn.text() == "Pause":
            self._controller.pause()
            self._pause_btn.setText("Resume")
            self._bar_glow.setEnabled(False)
        else:
            self._controller.resume()
            self._pause_btn.setText("Pause")
            self._bar_glow.setEnabled(True)

    def _stop(self) -> None:
        self._stop_requested = True
        self._stop_btn.setEnabled(False)
        if self._harvest is not None:
            self._harvest.request_stop()
        else:
            self._controller.stop()

    def _on_batch_progress(self, done: int, total: int) -> None:
        self._lbl_batch.setText(f"Batch {done:,} of {total:,}")

    def _show_counts(self, counts: QueueCounts) -> None:
        self._import_bar.setRange(0, max(counts.total, 1))
        self._import_bar.setValue(counts.done + counts.failed)
        self._lbl_done.setText(f"Added or already held {counts.done:,}")
        self._lbl_failed.setText(f"Failed {counts.failed:,}")
        self._lbl_left.setText(f"Left {counts.pending:,}")

    def _on_import_finished(self) -> None:
        self._start_btn.setEnabled(True)
        self._pause_btn.setEnabled(False)
        self._pause_btn.setText("Pause")
        self._stop_btn.setEnabled(False)
        self._bar_glow.setEnabled(False)
        self._lbl_batch.setText("")
        self.import_finished.emit()

    def _log(self, text: str) -> None:
        self._log_stack.setCurrentWidget(self._log_view)
        self._log_view.addItem(text)
        if self._log_view.count() > MAX_LOG_LINES:
            self._log_view.takeItem(0)
        self._log_view.scrollToBottom()

    def _open_failures(self) -> None:
        AlertFailuresDialog(self._ledger_path, self).exec()

    def is_busy(self) -> bool:
        return self._harvest is not None or self._controller.is_running()

    def shutdown(self) -> None:
        """For application exit: stop both stages and wait for them to put work down."""
        if self._counts_read is not None:
            self._counts_read.wait()
        if self._harvest is not None:
            self._harvest.request_stop()
            self._harvest.wait(90_000)
        self._controller.shutdown()

    def closeEvent(self, event: QCloseEvent | None) -> None:
        # Non-modal: hide, never destroy. A run carries on behind the main window.
        if event is not None:
            event.ignore()
        self.hide()


class AlertFailuresDialog(QDialog):
    """What failed and why: totals by reason, the latest failures, and the full list on disk.

    The ledger is read on a LedgerRead thread; the dialog opens at once on a loading page.
    """

    _PAGE_LOADING = 0
    _PAGE_EMPTY = 1
    _PAGE_LIST = 2

    def __init__(self, ledger_path: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Failed papers")
        self.setMinimumSize(760, 600)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._ledger_path = ledger_path
        self._saving: LedgerRead | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        backdrop = CanvasBackdrop(self)
        root.addWidget(backdrop)
        layout = QVBoxLayout(backdrop)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(20)

        self._stack = QStackedWidget()
        StackFader(self._stack)
        self._stack.addWidget(self._state_page(
            "Reading the failures",
            "Every failed paper is counted by reason before the list appears.",
        ))
        self._stack.addWidget(self._state_page(
            "No failed papers",
            "Every paper the alerts listed has been imported or is still waiting its turn.",
        ))
        self._stack.addWidget(QWidget())  # the list, built once the read returns
        self._stack.setCurrentIndex(self._PAGE_LOADING)
        layout.addWidget(self._stack, 1)

        bar = GlassPanel(chrome=True)
        bar.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(theme.SPACE)
        self._save_btn = QPushButton("Save full list…")
        self._save_btn.setToolTip("Every failure, with the full error text, as a TSV file")
        self._save_btn.setEnabled(False)
        self._save_btn.clicked.connect(self._save)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        row.addWidget(self._save_btn)
        row.addStretch()
        row.addWidget(close_btn)
        bar.content_layout.addLayout(row)
        layout.addWidget(bar)

        self._read: LedgerRead | None = LedgerRead(
            ledger_path,
            lambda ledger: (ledger.failure_summary(), ledger.recent_failures(RECENT_FAILURES)),
            self,
        )
        self._read.loaded.connect(self._on_loaded)
        self._read.start()

    @staticmethod
    def _state_page(heading: str, body: str) -> GlassPanel:
        panel = GlassPanel("Failed papers", accent=theme.ACCENT_AMBER)
        panel.content_layout.addWidget(EmptyState(heading, body), 1)
        return panel

    def is_loaded(self) -> bool:
        return self._read is None

    def _on_loaded(self, result: tuple[list[tuple[str, int]], list[FailedItem]]) -> None:
        self._read = None
        summary, recent = result
        if not summary:
            self._stack.setCurrentIndex(self._PAGE_EMPTY)
            return

        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(20)

        by_reason = GlassPanel("By reason", accent=theme.ACCENT_AMBER)
        note = QLabel(
            "Each failed paper is tried again on runs at least 90 days later, up to four "
            "times in all, since many papers become free after an embargo."
        )
        note.setObjectName("FieldNote")
        note.setWordWrap(True)
        by_reason.content_layout.addWidget(note)
        by_reason.content_layout.addWidget(self._table(
            ["Reason", "Papers"],
            [(text, f"{n:,}") for text, n in fold_reasons(summary)],
        ))
        layout.addWidget(by_reason, 1)

        latest = GlassPanel(f"Latest {min(len(recent), RECENT_FAILURES):,}",
                            accent=theme.ACCENT_AMBER)
        table = self._table(
            ["Paper", "Reason", "Last tried (UTC)", "Tries"],
            [(f.item, reason_text(f.reason), f.at[:16].replace("T", " "), str(f.attempts))
             for f in recent],
        )
        # The raw error behind an "Unexpected error" row, for anyone who hovers.
        for r, f in enumerate(recent):
            if f.reason not in REASON_TEXT and f.reason:
                item = table.item(r, 1)
                if item is not None:
                    item.setToolTip(f.reason)
        latest.content_layout.addWidget(table)
        layout.addWidget(latest, 3)

        old = self._stack.widget(self._PAGE_LIST)
        if old is not None:
            self._stack.removeWidget(old)
            old.deleteLater()
        self._stack.insertWidget(self._PAGE_LIST, page)
        self._stack.setCurrentIndex(self._PAGE_LIST)
        self._save_btn.setEnabled(True)

    def done(self, result: int) -> None:
        # The dialog deletes itself on close; its read thread must not outlive it.
        for thread in (self._read, self._saving):
            if thread is not None:
                thread.wait()
        super().done(result)

    @staticmethod
    def _table(headers: list[str], rows: list[tuple[str, ...]]) -> QTableWidget:
        table = QTableWidget(len(rows), len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        for r, values in enumerate(rows):
            for c, value in enumerate(values):
                table.setItem(r, c, QTableWidgetItem(value))
        header = table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for c in range(1, len(headers)):
            header.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        return table

    def _save(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "Save failed papers", str(Path.home() / "failed_papers.tsv"),
            "Tab-separated (*.tsv)",
        )
        if not path:
            return
        self._save_btn.setEnabled(False)
        self._save_btn.setText("Saving…")
        target = Path(path)
        self._saving = LedgerRead(
            self._ledger_path, lambda ledger: ledger.write_failures(target), self
        )
        self._saving.loaded.connect(self._on_saved)
        self._saving.start()

    def _on_saved(self, _rows: int) -> None:
        self._saving = None
        self._save_btn.setText("Save full list…")
        self._save_btn.setEnabled(True)

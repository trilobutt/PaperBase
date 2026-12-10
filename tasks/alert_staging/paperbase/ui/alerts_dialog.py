"""The Citation alerts window: check Gmail, then import the papers the alerts listed.

Amber, like the rest of the import family. Three islands over a control strip: the mailbox
(a run reads the alerts label, records each citing paper and bins the email), the import
queue (days of work, paced by Unpaywall's daily limit), and the activity log. Non-modal
and hidden on close, so a run carries on behind the main window.
"""

from pathlib import Path

from PyQt6.QtCore import Qt, pyqtSignal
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
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from paperbase.core.alert_harvest import AlertHarvestWorker
from paperbase.core.alert_import import AlertImportController
from paperbase.core.alert_ledger import AlertLedger, QueueCounts
from paperbase.core.alert_mail import GmailAlerts, read_app_password
from paperbase.core.categoriser import EmbeddingCategoriser
from paperbase.core.db import Database
from paperbase.core.import_gate import ImportGate
from paperbase.core.indexer import Indexer
from paperbase.core.vectors import VectorStore
from paperbase.ui import theme
from paperbase.ui.glass import CanvasBackdrop, GlassPanel, accent_glow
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


def reason_text(code: str) -> str:
    if code in REASON_TEXT:
        return REASON_TEXT[code]
    return f"Unexpected error: {code}" if code else "Unexpected error"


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
        self._show_counts(self._read_counts())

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

        self._mail_bar = _amber_bar()
        panel.content_layout.addWidget(self._mail_bar)

        self._lbl_read = QLabel("Read 0 of 0")
        self._lbl_found = QLabel("Papers found 0")
        self._lbl_binned = QLabel("Binned 0")
        panel.content_layout.addLayout(
            _count_row(self._lbl_read, self._lbl_found, self._lbl_binned)
        )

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

        self._import_state = QLabel("Idle")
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
        panel.set_content(self._log_view)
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

    def showEvent(self, event) -> None:
        account = self._settings.alerts_account or self._settings.user_email
        self._mail_source.setText(
            f"Label “{self._settings.alerts_label}” on {account or 'no account set'}. "
            "Each alert is moved to the Bin once its papers are recorded."
        )
        super().showEvent(event)

    def _read_counts(self) -> QueueCounts:
        ledger = AlertLedger(self._ledger_path)
        ledger.open()
        try:
            return ledger.counts()
        finally:
            ledger.close()

    def _start(self) -> None:
        self._stop_requested = False
        self._mail_error.hide()
        self._start_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._pause_btn.setEnabled(False)
        self._import_state.setText("Waiting for the mail check")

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
        self._lbl_read.setText(f"Read {read:,} of {total:,}")
        self._lbl_found.setText(f"Papers found {papers:,}")
        self._lbl_binned.setText(f"Binned {binned:,}")

    def _on_mail_failed(self, reason: str) -> None:
        self._mail_error.setText(reason)
        self._mail_error.show()
        self._log(reason)

    def _on_harvest_finished(self) -> None:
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
        if self._harvest is not None:
            self._harvest.request_stop()
            self._harvest.wait(90_000)
        self._controller.shutdown()

    def closeEvent(self, event) -> None:
        # Non-modal: hide, never destroy. A run carries on behind the main window.
        event.ignore()
        self.hide()


class AlertFailuresDialog(QDialog):
    """What failed and why: totals by reason, the latest failures, and the full list on disk."""

    def __init__(self, ledger_path: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Failed papers")
        self.setMinimumSize(760, 600)
        self._ledger_path = ledger_path

        ledger = AlertLedger(ledger_path)
        ledger.open()
        try:
            summary = ledger.failure_summary()
            recent = ledger.recent_failures(RECENT_FAILURES)
        finally:
            ledger.close()

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        backdrop = CanvasBackdrop(self)
        root.addWidget(backdrop)
        layout = QVBoxLayout(backdrop)
        layout.setContentsMargins(20, 20, 20, 20)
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
            [(reason_text(code), f"{n:,}") for code, n in summary],
        ))
        layout.addWidget(by_reason, 1)

        latest = GlassPanel(f"Latest {RECENT_FAILURES}", accent=theme.ACCENT_AMBER)
        latest.content_layout.addWidget(self._table(
            ["Paper", "Reason", "Last tried (UTC)", "Tries"],
            [(f.item, reason_text(f.reason), f.at[:16].replace("T", " "), str(f.attempts))
             for f in recent],
        ))
        layout.addWidget(latest, 3)

        bar = GlassPanel(chrome=True)
        bar.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(theme.SPACE)
        save_btn = QPushButton("Save full list…")
        save_btn.clicked.connect(self._save)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        row.addWidget(save_btn)
        row.addStretch()
        row.addWidget(close_btn)
        bar.content_layout.addLayout(row)
        layout.addWidget(bar)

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
        ledger = AlertLedger(self._ledger_path)
        ledger.open()
        try:
            ledger.write_failures(Path(path))
        finally:
            ledger.close()

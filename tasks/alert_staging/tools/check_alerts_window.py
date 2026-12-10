"""Drive the Citation alerts window offscreen through one run with no Gmail password.

Builds a throwaway library, opens the window from MainWindow, starts a run whose mail
check fails for want of a credential, and checks that the failure is shown, the queue still
runs to its end, the gate is free afterwards, the failures dialog lists the stored failure,
and the Import window still opens beside it.

    py -3.12 tools/check_alerts_window.py
"""

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PyQt6.QtWidgets import QApplication, QTableWidget

import paperbase  # noqa: F401  (pins the C++ runtime before PyQt6 loads)
from paperbase.core.alert_ledger import AlertLedger
from paperbase.core.alert_mail import AlertMailError
from paperbase.core.db import Database
from paperbase.core.indexer import Indexer
from paperbase.core.vectors import VectorStore
from paperbase.ui import alerts_dialog, theme
from paperbase.ui.main_window import MainWindow
from paperbase.ui.settings_dialog import Settings


def _no_password() -> str:
    raise AlertMailError("No GMAIL_APP_PASSWORD in the test credentials file.")


def main() -> int:
    alerts_dialog.read_app_password = _no_password  # never reach the real credentials file
    app = QApplication([])
    theme.apply_theme(app)
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp)
        os.environ["PAPERBASE_DATA_DIR"] = str(data)
        (data / "lib").mkdir()
        settings = Settings()
        settings.library_root = str(data / "lib")
        settings.user_email = "me@example.com"
        settings.save(data / "settings.json")
        db = Database(data / "paperbase.db")
        db.open()
        indexer = Indexer(data / "index")
        indexer.open()
        store = VectorStore(data / "paper_vectors.f32", model_name="check")
        store.open()
        ledger = AlertLedger(data / "alerts.db")
        ledger.open()
        ledger.conn.execute(
            "INSERT INTO queue (item, mode, status, reason, at, attempts) VALUES "
            "('10.1/x', 'dois', 'failed', 'no_oa_pdf', '2026-12-05T09:00:00+00:00', 1)"
        )
        ledger.conn.commit()
        ledger.close()
        try:
            window = MainWindow(db, indexer, settings, data / "settings.json", store)
            window.show()
            window._open_alerts()
            dialog = window._alerts_dialog
            assert dialog is not None
            dialog._start()
            deadline = time.monotonic() + 30
            while dialog.is_busy() and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            assert not dialog.is_busy(), "the run did not finish"
            assert dialog._mail_error.text().startswith("No GMAIL_APP_PASSWORD"), (
                dialog._mail_error.text())
            assert dialog._import_state.text() == "Finished: nothing left to import"
            assert dialog._lbl_failed.text() == "Failed 1", dialog._lbl_failed.text()
            assert window._import_gate.holder is None
            failures = alerts_dialog.AlertFailuresDialog(data / "alerts.db", dialog)
            tables = failures.findChildren(QTableWidget)
            assert tables[0].item(0, 0).text() == "No free copy found"
            assert tables[1].item(0, 0).text() == "10.1/x"
            window._open_import()
            assert window._import_dialog is not None
            window.close()
        finally:
            store.close()
            indexer.close()
            db.close()
    print("alerts window OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())

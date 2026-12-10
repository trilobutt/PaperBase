# Citation alerts window

PaperBase gains a `Citation alerts` window, opened from the command bar after `Import`. One
click checks a Gmail label over IMAP, records every paper the alert emails list, moves each
email to the Bin once its papers are recorded, then imports the papers by DOI or URL in the
background, paced by Unpaywall's daily limit, for as many days as the queue needs. Failures
are retried on runs at least 90 days later and are listed by reason in a `Failed papers…`
view. It replaces the command-line harvest (`tools/harvest_alerts.py`, `tools/import_alerts.py`,
`tools/watch_import.py`), whose ledgers are migrated into the new `alerts.db`.

Every new file was built and tested in the planning session and is staged, final and verbatim,
under `tasks/alert_staging/` (same relative paths as their destinations). A copy phase copies
the staged file byte for byte; never retype or "tidy" one. Edits to existing files are quoted
in full below.

Run every command from the repo root `C:\OtherSoftware\PaperBase` in Git Bash. Python is
`py -3.12`. The lint command used throughout, abbreviated `RUFF <files>`, is:

```
uvx ruff check -q --select E,F,W,I,B,UP,SIM,PTH,RUF --line-length 100 --target-version py312 <files>
```

It prints nothing when clean. Apply it to new files only; the existing UI files carry older
findings this plan does not touch.

The working tree already holds uncommitted work this plan depends on and must keep: changes to
`.gitignore`, `paperbase/core/downloader.py`, `importer.py`, `metadata.py`, `organiser.py`,
and the new `tests/test_organiser.py`. Do not revert or reformat them.

## done-when

- `py -3.12 -m pytest tests | tail -1` prints `142 passed` (with a timing suffix).
- Each of the eleven `py -3.12 tools/check_*.py` prints its one `OK` line, including
  `alerts window OK` from `tools/check_alerts_window.py`.
- Driving step D1 has run: `%LOCALAPPDATA%\PaperBase\PaperBase\alerts.db` holds 527,699
  papers and a queue equal to `alert_harvest/import.db`'s item count, and `enqueue_new` adds 0.
- `grep -rn "harvest_alerts\|import_alerts\|watch_import" --include=*.py --include=*.md . | grep -v "^./tasks/"` prints nothing.
- `tasks/alert_staging/` no longer exists.

## Dependencies

- `python-dotenv 1.2.4` (accepted by the user; zero transitive dependencies; already installed
  in the user's Python 3.12). Used only by `read_app_password` in `core/alert_mail.py` to read
  `GMAIL_APP_PASSWORD` from `%USERPROFILE%\.abl\credentials.env` without printing it.
- `IMAPClient`: declined. The user chose stdlib `imaplib`, which supports `UID MOVE` here
  (`imaplib.Commands['MOVE'] == ('SELECTED',)`).
- Gmail API with OAuth (`google-api-python-client`, `google-auth-oauthlib`): declined; an app
  password over IMAP needs no Cloud project and no consent screen.

## References

- `graydon/scholar-digest` `harvest.py` (Scholar alert parsing). Its `gse_alrt_title` handling is
  equivalent to `core/alert_parse.py`'s, which was written from the existing
  `tools/harvest_alerts.py`; nothing was borrowed.

## Driving-session rules for this plan

- A headless import (`tools/import_alerts.py`) is running detached against the real library,
  with a PowerShell window titled "PaperBase alert import" showing its progress. Phases 1 to 10
  never touch `alert_harvest/`, the real data dir, or that process. Step D1 stops it.
- PaperBase itself must be closed during D1.
- Nothing in this plan opens the alerts window against the real Gmail account or clicks
  `Check mail and import`: that bins mail, and the user starts it.

---

## Phase 1: declare python-dotenv

- **Anchor**: `pyproject.toml:21`, `[project] dependencies`.
- **Current state**:
  ```
      "yake>=0.7",
  ]
  ```
- **Change**:
  ```
      "yake>=0.7",
      "python-dotenv>=1.2.4",
  ]
  ```
- **Intent**: `core/alert_mail.py` imports `dotenv`; the package is installed but undeclared.
- **skill**: none
- **model**: sonnet
- **done-when**: `py -3.12 -c "import importlib.metadata as m; print(m.version('python-dotenv'))"` prints `1.2.4`, and `grep -c 'python-dotenv>=1.2.4' pyproject.toml` prints `1`.

## Phase 2: alert parsing module

- **Anchor**: new files `paperbase/core/alert_parse.py`, `tests/test_alert_parse.py`.
- **Current state**: absent.
- **Change**: `cp tasks/alert_staging/paperbase/core/alert_parse.py paperbase/core/alert_parse.py` and `cp tasks/alert_staging/tests/test_alert_parse.py tests/test_alert_parse.py`.
  The module is `tools/harvest_alerts.py`'s parsers moved into the package: `Hit`, `parse_message`, `sent_date`, `norm`, `clean_url`, `sender_address`, `is_alert_sender`.
- **Intent**: the window and the ledger need the parsers inside `paperbase`; `tools/` is not importable from the app.
- **skill**: coding-standards:python
- **model**: sonnet
- **done-when**: `py -3.12 -m pytest tests/test_alert_parse.py | tail -1` prints `23 passed`; `RUFF paperbase/core/alert_parse.py tests/test_alert_parse.py` prints nothing; `diff -q tasks/alert_staging/paperbase/core/alert_parse.py paperbase/core/alert_parse.py` prints nothing.

## Phase 3: the ledger

- **Anchor**: new files `paperbase/core/alert_ledger.py`, `tests/test_alert_ledger.py`.
- **Current state**: absent.
- **Change**: copy both from `tasks/alert_staging/` to the same relative paths.
  `AlertLedger(path)` owns `alerts.db`: tables `papers`, `queue` (status `pending`/`done`/`failed`, `reason`, `at`, `attempts`), `budget`, `meta`. Methods: `record`, `resolve_redirects`, `enqueue_new`, `harvested_through`/`set_harvested_through`, `retry_due`, `next_chunk`, `calls_left`, `settle`, `spend_day`, `counts`, `failure_summary`, `recent_failures`, `write_failures`.
- **Intent**: one durable record of what was harvested and imported, so a run survives restarts and spans days.
- **skill**: coding-standards:python, coding-standards:sql
- **model**: sonnet
- **done-when**: `py -3.12 -m pytest tests/test_alert_ledger.py | tail -1` prints `7 passed`; `RUFF paperbase/core/alert_ledger.py tests/test_alert_ledger.py` prints nothing; `diff -q` against both staged files prints nothing.
- Depends on Phase 2.

## Phase 4: the Gmail client

- **Anchor**: new files `paperbase/core/alert_mail.py`, `tests/test_alert_mail.py`.
- **Current state**: absent.
- **Change**: copy both from `tasks/alert_staging/`.
  `GmailAlerts(account, password, label)` over `imaplib.IMAP4_SSL`: `open()` logs in, finds the Bin through `LIST` `\Trash`, selects the label and returns its message count; `uid_batches(size)` searches in UID windows of 20,000 (imaplib's 1,000,000-byte line limit); `envelopes`, `messages`, `bin` (`UID MOVE`); property `trash`. `read_app_password()` reads `GMAIL_APP_PASSWORD` via `dotenv_values` and raises `AlertMailError` naming the key when absent.
- **Intent**: stdlib IMAP, chosen by the user over the Gmail API.
- **skill**: coding-standards:python
- **model**: sonnet
- **done-when**: `py -3.12 -m pytest tests/test_alert_mail.py | tail -1` prints `5 passed`; `RUFF paperbase/core/alert_mail.py tests/test_alert_mail.py` prints nothing; `diff -q` against both staged files prints nothing.
- Depends on Phases 1 and 2.

## Phase 5: the harvest worker

- **Anchor**: new files `paperbase/core/alert_harvest.py`, `tests/test_alert_harvest.py`.
- **Current state**: absent.
- **Change**: copy both from `tasks/alert_staging/`.
  `AlertHarvestWorker(ledger_path, library_db, mailbox_factory)`, a `QThread` with signals `progress(int, int, int, int)` (read, total, papers, binned), `log_message(str)`, `failed(str)`. Headers in batches of 500, bodies in batches of 50; mail before `harvested_through` is binned unread; records are committed before their mail is binned. Mail failures are caught and reported, and `resolve_redirects` plus `enqueue_new` always run afterwards.
- **Intent**: the mail stage runs off the UI thread and never loses a paper whose email it binned.
- **skill**: coding-standards:python
- **model**: sonnet
- **done-when**: `py -3.12 -m pytest tests/test_alert_harvest.py | tail -1` prints `2 passed`; `RUFF paperbase/core/alert_harvest.py tests/test_alert_harvest.py` prints nothing; `diff -q` against both staged files prints nothing.
- Depends on Phases 2 to 4.

## Phase 6: the import gate and the import controller

- **Anchor**: new files `paperbase/core/import_gate.py`, `paperbase/core/alert_import.py`, `tests/test_alert_import.py`.
- **Current state**: absent.
- **Change**: copy all three from `tasks/alert_staging/`.
  `ImportGate(QObject)`: `holder`, `try_acquire(owner)`, `release(owner)`, `request_yield()`, signals `released`, `yield_requested`. `AlertImportController`: chunks of 500, at most 90,000 Unpaywall calls per UTC day, sleeps to 00:05 UTC when spent, retries failures 90 days on up to 4 attempts, yields the gate to the Import window, `shutdown(timeout_ms=90000)`.
- **Intent**: the Tantivy writer is not safe across two threads, so one `ImportWorker` runs at a time and a manual import always wins.
- **skill**: coding-standards:python
- **model**: sonnet
- **done-when**: `py -3.12 -m pytest tests/test_alert_import.py | tail -1` prints `5 passed`; `py -3.12 -m pytest tests | tail -1` prints `165 passed`; `RUFF paperbase/core/import_gate.py paperbase/core/alert_import.py tests/test_alert_import.py` prints nothing; `diff -q` against all three staged files prints nothing.
- Depends on Phase 3.

## Phase 7: settings fields and the Citation alerts settings group

File `paperbase/ui/settings_dialog.py`. Five edits, applied bottom-up so each anchor's line number holds.

7a. **Anchor**: `settings_dialog.py:575`, `SettingsDialog._accept`.
- **Current state**:
  ```
          self._settings.secondary_dest = self._secondary_dest_edit.text().strip()
          self._settings.auto_categorise = self._auto_cat_check.isChecked()
  ```
- **Change**:
  ```
          self._settings.secondary_dest = self._secondary_dest_edit.text().strip()
          self._settings.alerts_label = self._alerts_label_edit.text().strip() or "Alerts"
          self._settings.alerts_account = self._alerts_account_edit.text().strip()
          self._settings.auto_categorise = self._auto_cat_check.isChecked()
  ```

7b. **Anchor**: `settings_dialog.py:183`, `SettingsDialog._build_ui`, after the General group.
- **Current state**:
  ```
          layout.addWidget(general_box)

          # ---- Auto-categorisation settings ----
  ```
- **Change** (the note's backslashes are doubled in source, so the screen shows `%USERPROFILE%\.abl\credentials.env`):
  ```
          layout.addWidget(general_box)

          # ---- Citation alerts ----
          # Amber, because the alerts window belongs to the import family, which owns amber.
          alerts_box = QGroupBox("Citation alerts")
          alerts_box.setProperty("accent", "amber")
          alerts_form = QFormLayout(alerts_box)
          alerts_form.setVerticalSpacing(theme.SPACE)
          alerts_form.setHorizontalSpacing(theme.SPACE * 2)

          self._alerts_label_edit = QLineEdit(self._settings.alerts_label)
          self._alerts_label_edit.setPlaceholderText("Alerts")
          alerts_form.addRow("Gmail label:", self._alerts_label_edit)

          self._alerts_account_edit = QLineEdit(self._settings.alerts_account)
          self._alerts_account_edit.setPlaceholderText("Same as the email above")
          alerts_form.addRow("Gmail account:", self._alerts_account_edit)

          alerts_note = QLabel(
              "Signs in with a Gmail app password stored as GMAIL_APP_PASSWORD in "
              "%USERPROFILE%\\.abl\\credentials.env. PaperBase never shows or saves it."
          )
          alerts_note.setObjectName("FieldNote")
          alerts_note.setWordWrap(True)
          alerts_form.addRow("", alerts_note)

          layout.addWidget(alerts_box)

          # ---- Auto-categorisation settings ----
  ```

7c. **Anchor**: `settings_dialog.py:81`, `Settings.load`.
- **Current state**:
  ```
                  s.secondary_dest = data.get("secondary_dest", "")
  ```
- **Change**:
  ```
                  s.secondary_dest = data.get("secondary_dest", "")
                  s.alerts_label = data.get("alerts_label", s.alerts_label)
                  s.alerts_account = data.get("alerts_account", "")
  ```

7d. **Anchor**: `settings_dialog.py:61`, `Settings.save`.
- **Current state**:
  ```
              "secondary_dest": self.secondary_dest,
  ```
- **Change**:
  ```
              "secondary_dest": self.secondary_dest,
              "alerts_label": self.alerts_label,
              "alerts_account": self.alerts_account,
  ```

7e. **Anchor**: `settings_dialog.py:28`, `Settings.__init__`.
- **Current state**:
  ```
          self.secondary_dest: str = ""
  ```
- **Change**:
  ```
          self.secondary_dest: str = ""
          # Citation alerts: the Gmail label they collect in, and the account (blank means
          # user_email). The app password lives in the credentials file, never here.
          self.alerts_label: str = "Alerts"
          self.alerts_account: str = ""
  ```

- **Intent**: the label and account are user settings; the password never enters `settings.json`.
- **skill**: coding-standards:python, coding-standards:aesthetic
- **model**: opus
- **done-when**: this prints `Alerts|x@y.z`:
  ```
  py -3.12 -c "import tempfile; from pathlib import Path; from paperbase.ui.settings_dialog import Settings; p = Path(tempfile.mkdtemp()) / 's.json'; s = Settings(); s.alerts_account = 'x@y.z'; s.save(p); t = Settings.load(p); print(t.alerts_label + '|' + t.alerts_account)"
  ```
  and `py -3.12 -m pytest tests | tail -1` prints `165 passed`.

## Phase 8: the alerts window

- **Anchor**: new file `paperbase/ui/alerts_dialog.py`.
- **Current state**: absent.
- **Change**: `cp tasks/alert_staging/paperbase/ui/alerts_dialog.py paperbase/ui/alerts_dialog.py`.
  `AlertsDialog(db, indexer, settings, data_dir, gate, categoriser=None, vector_store=None, parent=None)`, signals `import_finished`, `batch_settled`; methods `is_busy()`, `shutdown()`; `closeEvent` hides. Amber panels `Gmail` (source line, bar, `Read X of Y` / `Papers found N` / `Binned N`, red error line), `Import` (header button `Failed papers…`, glowing bar, `Added or already held N` / `Failed N` / `Left N`, state line, `Batch X of Y`), `Activity` (`LogView`, 40 lines), and a chrome bar with `Check mail and import` (primary), `Pause`/`Resume`, `Stop`, `Close`. `AlertFailuresDialog` shows counts by reason and the latest 500 failures, and `Save full list…` writes TSV.
- **Intent**: the user's chosen surface, a window of its own that keeps running in the background.
- **skill**: coding-standards:python, coding-standards:aesthetic
- **model**: opus
- **done-when**: `py -3.12 -c "from paperbase.ui.alerts_dialog import AlertsDialog, AlertFailuresDialog; print('OK')"` prints `OK`; `RUFF paperbase/ui/alerts_dialog.py` prints nothing; `diff -q tasks/alert_staging/paperbase/ui/alerts_dialog.py paperbase/ui/alerts_dialog.py` prints nothing.
- Depends on Phases 5 to 7.

## Phase 9: gate wiring in the Import window and the main window

The two files change together because Phase 9a makes `gate` a required keyword of `ImportDialog`, which only Phase 9b's `MainWindow` supplies. Edits within each file run bottom-up.

### 9a. `paperbase/ui/import_dialog.py`

9a-1. **Anchor**: `import_dialog.py:290`, `ImportDialog._on_finished`.
- **Current state**:
  ```
      def _on_finished(self) -> None:
          self._start_btn.setEnabled(True)
  ```
- **Change**:
  ```
      def _on_finished(self) -> None:
          self._gate.release(GATE_OWNER)
          self._start_btn.setEnabled(True)
  ```

9a-2. **Anchor**: `import_dialog.py:235`, `ImportDialog._start_import`.
- **Current state**:
  ```
          if not items:
              return

          self._progress_bar.setMaximum(len(items))
  ```
- **Change**:
  ```
          if not items:
              return

          if not self._gate.try_acquire(GATE_OWNER):
              # The citation-alert import holds the gate: ask it to stop its batch early and
              # start this run the moment it lets go.
              if not self._waiting_for_gate:
                  self._waiting_for_gate = True
                  self._start_btn.setEnabled(False)
                  self._on_log("Waiting for the citation-alert import to set down its "
                               "current papers…")
                  self._gate.released.connect(self._retry_start)
                  self._gate.request_yield()
              return

          self._progress_bar.setMaximum(len(items))
  ```

9a-3. **Anchor**: `import_dialog.py:223`, immediately above `def _start_import`.
- **Current state**:
  ```
      def _start_import(self) -> None:
  ```
- **Change**:
  ```
      def _retry_start(self) -> None:
          self._gate.released.disconnect(self._retry_start)
          self._waiting_for_gate = False
          self._start_btn.setEnabled(True)
          self._start_import()

      def _start_import(self) -> None:
  ```

9a-4. **Anchor**: `import_dialog.py:52`, `ImportDialog.__init__` body.
- **Current state**:
  ```
          self._worker: Optional[ImportWorker] = None
          self._build_ui()
  ```
- **Change**:
  ```
          self._gate = gate
          self._waiting_for_gate = False
          self._worker: Optional[ImportWorker] = None
          self._build_ui()
  ```

9a-5. **Anchor**: `import_dialog.py:36`, `ImportDialog.__init__` signature.
- **Current state**:
  ```
          vector_store: Optional[VectorStore] = None,
          parent: Optional[QWidget] = None,
  ```
- **Change**:
  ```
          vector_store: Optional[VectorStore] = None,
          *,
          gate: ImportGate,
          parent: Optional[QWidget] = None,
  ```

9a-6. **Anchor**: `import_dialog.py:20`, module constants.
- **Current state**:
  ```
  MAX_LOG_LINES = 20
  ```
- **Change**:
  ```
  MAX_LOG_LINES = 20
  GATE_OWNER = "manual"
  ```

9a-7. **Anchor**: `import_dialog.py:12`, imports.
- **Current state**:
  ```
  from paperbase.core.db import Database
  from paperbase.core.importer import ImportWorker
  ```
- **Change**:
  ```
  from paperbase.core.db import Database
  from paperbase.core.import_gate import ImportGate
  from paperbase.core.importer import ImportWorker
  ```

### 9b. `paperbase/ui/main_window.py`

9b-1. **Anchor**: `main_window.py:353`, end of file after `refresh_all`.
- **Current state**:
  ```
      @pyqtSlot()
      def refresh_all(self) -> None:
          """Called after bulk import completes to refresh UI."""
          self._search_panel.run_search(self._search_bar.text())
          self._search_panel.refresh_tags()
          self._collection_tree.refresh()
          self._refresh_status()
  ```
- **Change**: keep those lines and append:
  ```

      def closeEvent(self, event: QCloseEvent) -> None:
          # The alerts import runs for days and must set its batch down before main()
          # closes the database and index under it.
          if self._alerts_dialog is not None:
              self._alerts_dialog.shutdown()
          super().closeEvent(event)
  ```

9b-2. **Anchor**: `main_window.py:271`, end of `_open_import`.
- **Current state**:
  ```
          self._import_dialog.show()
          self._import_dialog.raise_()
  ```
- **Change**: keep those lines and append, before the blank line that precedes `def _open_categorise`:
  ```

      def _open_alerts(self) -> None:
          if not self._settings.is_configured():
              self._open_settings()
              if not self._settings.is_configured():
                  return

          # Built once and never reset: it owns a run that may last days, and it reads the
          # shared Settings and categoriser at the start of each batch.
          if self._alerts_dialog is None:
              self._alerts_dialog = AlertsDialog(
                  db=self._db,
                  indexer=self._indexer,
                  settings=self._settings,
                  data_dir=self._settings_path.parent,
                  gate=self._import_gate,
                  categoriser=self._categoriser,
                  vector_store=self._vector_store,
                  parent=self,
              )
              self._alerts_dialog.import_finished.connect(self.refresh_all)
              self._alerts_dialog.batch_settled.connect(self._refresh_status)
          self._alerts_dialog.show()
          self._alerts_dialog.raise_()
  ```

9b-3. **Anchor**: `main_window.py:264`, `ImportDialog(...)` call in `_open_import`.
- **Current state**:
  ```
                  vector_store=self._vector_store,
                  parent=self,
              )
              self._import_dialog.import_finished.connect(self.refresh_all)
  ```
- **Change**:
  ```
                  vector_store=self._vector_store,
                  gate=self._import_gate,
                  parent=self,
              )
              self._import_dialog.import_finished.connect(self.refresh_all)
  ```

9b-4. **Anchor**: `main_window.py:137`, command bar in `_build_ui`.
- **Current state**:
  ```
          commands.addWidget(import_btn)

          categorise_btn = QPushButton("Categorise")
  ```
- **Change**:
  ```
          commands.addWidget(import_btn)

          alerts_btn = QPushButton("Citation alerts")
          alerts_btn.setToolTip("Check Gmail for citation alerts and import the papers they list")
          alerts_btn.clicked.connect(self._open_alerts)
          commands.addWidget(alerts_btn)

          categorise_btn = QPushButton("Categorise")
  ```

9b-5. **Anchor**: `main_window.py:50`, `MainWindow.__init__`.
- **Current state**:
  ```
          self._backfill_dialog: Optional[BackfillDialog] = None
  ```
- **Change**:
  ```
          self._backfill_dialog: Optional[BackfillDialog] = None
          self._alerts_dialog: Optional[AlertsDialog] = None
          # One ImportWorker at a time across the Import and Citation alerts windows.
          self._import_gate = ImportGate(self)
  ```

9b-6. **Anchor**: `main_window.py:19`, imports.
- **Current state**:
  ```
  from paperbase.ui import theme
  from paperbase.ui.backfill_dialog import BackfillDialog
  ```
- **Change**:
  ```
  from paperbase.ui import theme
  from paperbase.ui.alerts_dialog import AlertsDialog
  from paperbase.ui.backfill_dialog import BackfillDialog
  ```

9b-7. **Anchor**: `main_window.py:13`, imports.
- **Current state**:
  ```
  from paperbase.core.db import Database
  from paperbase.core.indexer import Indexer
  ```
- **Change**:
  ```
  from paperbase.core.db import Database
  from paperbase.core.import_gate import ImportGate
  from paperbase.core.indexer import Indexer
  ```

9b-8. **Anchor**: `main_window.py:6`, imports.
- **Current state**:
  ```
  from PyQt6.QtCore import Qt, QTimer, pyqtSlot
  ```
- **Change**:
  ```
  from PyQt6.QtCore import Qt, QTimer, pyqtSlot
  from PyQt6.QtGui import QCloseEvent
  ```

- **Intent**: one gate shared by both windows, the alerts window reachable from the command bar, and a clean stop on exit.
- **skill**: coding-standards:python, coding-standards:aesthetic
- **model**: opus
- **done-when**: `py -3.12 -c "import paperbase.ui.main_window; print('OK')"` prints `OK`; `grep -c "_import_gate" paperbase/ui/main_window.py` prints `3`; `py -3.12 tools/check_import_flush.py | tail -1` prints `flush OK`; `py -3.12 -m pytest tests | tail -1` prints `165 passed`.
- Depends on Phases 6 to 8.

## Phase 10: window check, migration tool, Gmail probe

- **Anchor**: new files `tools/check_alerts_window.py`, `tools/migrate_alert_ledger.py`, `tests/test_migrate_alert_ledger.py`, `tools/probe_gmail_alerts.py`.
- **Current state**: absent.
- **Change**: copy all four from `tasks/alert_staging/`.
  - `check_alerts_window.py`: offscreen run with the password lookup replaced by one that raises, against a throwaway data dir; asserts the error line, the finished state, `Failed 1`, a free gate, the failures dialog rows, and that the Import window still opens.
  - `migrate_alert_ledger.py --harvest <dir> [--cutoff ISO]`: copies `harvest.db` papers and `import.db` items and budget into `alerts.db`, `attempts` 1 for settled items, nulls dead click links, sets `harvested_through` (default `2026-12-04T00:00:00+00:00`), refuses a non-empty queue, prints one summary line.
  - `probe_gmail_alerts.py [--account] [--label]`: read-only sign-in, label count, Bin name, sender classes of the first 200 messages.
- **Intent**: a behavioural check for the window, a one-off move of the existing ledgers, and a safe live test of the Gmail side.
- **skill**: coding-standards:python
- **model**: sonnet
- **done-when**: `py -3.12 tools/check_alerts_window.py 2>&1 | grep -v propagateSizeHints | tail -1` prints `alerts window OK`; `py -3.12 -m pytest tests/test_migrate_alert_ledger.py | tail -1` prints `1 passed`; `py -3.12 tools/probe_gmail_alerts.py --help >/dev/null && echo ok` prints `ok`; `RUFF tools/check_alerts_window.py tools/migrate_alert_ledger.py tools/probe_gmail_alerts.py tests/test_migrate_alert_ledger.py` prints nothing; `diff -q` against all four staged files prints nothing; `py -3.12 -m pytest tests | tail -1` prints `166 passed`.
- Depends on Phase 9.

## D1 (driving session, not a subagent): stop the headless import and migrate

1. Ask the user to close PaperBase if it is open, and wait for their yes.
2. `touch alert_harvest/STOP`. The runner finishes its current batch (about 3 minutes) and exits. Wait until this prints nothing (poll with the Monitor tool, not a sleep loop; give up after 10 minutes and report):
   `pwsh -NoProfile -c "Get-CimInstance Win32_Process | Where-Object CommandLine -like '*import_alerts.py*' | Select-Object -ExpandProperty ProcessId"`
3. `tail -3 alert_harvest/import.log` and confirm the last line records the stop.
4. `py -3.12 -c "import sqlite3; print(sqlite3.connect('alert_harvest/import.db').execute('SELECT count(*) FROM items').fetchone()[0])"` and note the number N (508,154 when planned).
5. `py -3.12 tools/migrate_alert_ledger.py --harvest alert_harvest` must print `papers 527699; queue N (done D, failed F, pending P); harvested through 2026-12-04T00:00:00+00:00` with `D + F + P == N`. If it prints `alerts.db already holds a queue`, stop and report; do not delete `alerts.db`.
6. `py -3.12 -c "from paperbase.main import _data_dir; from paperbase.core.alert_ledger import AlertLedger; l = AlertLedger(_data_dir() / 'alerts.db'); l.open(); print(l.enqueue_new(_data_dir() / 'paperbase.db')); l.close()"` prints `0`.
7. Remove `alert_harvest/STOP`. Tell the user the PowerShell progress window ("PaperBase alert import") can be closed; it reads the old ledger and no longer changes. Leave `alert_harvest/` itself in place: deleting it is the user's decision.

## Phase 11: retire the command-line harvest

- **Anchor**: `tools/harvest_alerts.py`, `tools/import_alerts.py`, `tools/watch_import.py`, `tests/test_harvest_alerts.py`, `tests/test_import_alerts.py` (all untracked); new `tests/test_downloader.py`.
- **Current state**: `tests/test_import_alerts.py` lines 44 to 93 hold the three downloader tests (`_client`, `test_unpaywall_refusal_is_reported_as_rate_limited`, `test_unpaywall_landing_page_is_searched_for_its_pdf`, `test_concurrent_downloads_without_doi_get_their_own_files`); lines 1 to 43 are the ledger tests of the retired tool.
- **Change**: `cp tasks/alert_staging/tests/test_downloader.py tests/test_downloader.py` (those three tests with their imports), then `rm tools/harvest_alerts.py tools/import_alerts.py tools/watch_import.py tests/test_harvest_alerts.py tests/test_import_alerts.py`, then `rm -r tasks/alert_staging`.
- **Intent**: the window supersedes the tools; the downloader tests cover `core/downloader.py` and stay.
- **skill**: coding-standards:python
- **model**: sonnet
- **done-when**: `py -3.12 -m pytest tests/test_downloader.py | tail -1` prints `3 passed`; `py -3.12 -m pytest tests | tail -1` prints `142 passed`; `ls tasks/alert_staging 2>/dev/null | wc -l` prints `0`; `grep -rln "harvest_alerts\|import_alerts\|watch_import" --include=*.py paperbase tools tests` prints nothing.
- Must run after D1 (the running import executes `tools/import_alerts.py`).

## Phase 12: documentation

### 12a. `CLAUDE.md` (edits bottom-up)

12a-1. **Anchor**: `CLAUDE.md:712`, Dependencies prose. Replace `line and exits 0. Run all ten, and the pytest suite` with `line and exits 0. Run all eleven, and the pytest suite`.

12a-2. **Anchor**: `CLAUDE.md:691`, Dependencies toml block. After the line `    "yake>=0.7",` insert `    "python-dotenv>=1.2.4",`. Then after the paragraph ending `all with prebuilt cp312 Windows wheels.` (line 722) append a new paragraph:
  ```

  `python-dotenv` has no dependencies of its own. Only `core/alert_mail.py` uses it, to read
  `GMAIL_APP_PASSWORD` from `%USERPROFILE%\.abl\credentials.env`; never log or display that value.
  ```

12a-3. **Anchor**: `CLAUDE.md:582`, Code Style. Replace `- All SQL as parameterised strings in \`core/db.py\`.` with:
  ```
  - All SQL as parameterised strings in `core/db.py`, except `alerts.db`'s, which
    `core/alert_ledger.py` owns (a separate database the library never reads).
  ```

12a-4. **Anchor**: `CLAUDE.md:534`, end of UI Layout, after the bullet ending `the missing fingerprints cost the user something.`. Insert:
  ```
  - `AlertsDialog` (`ui/alerts_dialog.py`, command-bar `Citation alerts`) is amber like the
    rest of the import family: `Gmail`, `Import` and `Activity` panels over a chrome bar, built
    once by `MainWindow` and hidden on close so a run continues. `Failed papers…` opens
    `AlertFailuresDialog`: counts by reason, the latest 500, and a TSV export.
  ```

12a-5. **Anchor**: `CLAUDE.md:331`, between the Unpaywall Downloader section's closing `---` and `## File Organisation`. Insert this section followed by its own `---` line:
  ```
  ## Citation Alerts (`core/alert_*.py`, `core/import_gate.py`, `ui/alerts_dialog.py`)

  One click runs two stages in order.

  - **Harvest** (`AlertHarvestWorker(QThread)`): `GmailAlerts` (stdlib `imaplib`) signs in with
    the app password `read_app_password()` loads, opens `Settings.alerts_label` on
    `alerts_account` (blank means `user_email`), and walks it in UID windows of 20,000, because
    imaplib refuses response lines over 1 MB. Mail from senders `is_alert_sender` rejects stays
    untouched. Each alert is parsed (`core/alert_parse.py`), its papers recorded and committed,
    and only then `UID MOVE`d to the Bin. Mail received before the ledger's
    `harvested_through` is binned from headers alone, which keeps a backlog inside Gmail's
    ~2.5 GB/day IMAP download limit. After the mail, click-tracking links are followed once
    (`resolve_redirects`; dead ones become NULL) and every paper the library lacks is queued
    (`enqueue_new`, matched on DOI or on a normalised title of 30+ characters).
  - **Import** (`AlertImportController(QObject)`): feeds the queue to `ImportWorker` in chunks
    of 500 of one mode, with one shared `RateLimiter` whose `unpaywall_calls` is the spend.
    At most 90,000 Unpaywall calls per UTC day; a `rate_limited` result marks the day spent,
    and the controller sleeps to 00:05 UTC. Failures return to the queue on runs at least 90
    days after their last try, up to 4 attempts, since embargoes lapse.

  `ImportGate` (owned by `MainWindow`) admits one `ImportWorker` at a time, since the Tantivy
  writer is not safe across threads. The Import window wins: finding the gate held, it calls
  `request_yield`, the controller stops its batch, settles what finished and releases, and the
  Import window starts on `released`. `MainWindow.closeEvent` calls `AlertsDialog.shutdown()`,
  which stops both stages and waits for them before `main()` closes the database and index.

  `alerts.db` holds `papers` (every hit, keyed `doi:`, `title:` or `url:`), `queue` (`pending`,
  `done` or `failed`, with `reason` and `attempts`), `budget` (UTC day to calls) and `meta`
  (`harvested_through`). The window imports only what the user's own alert mail lists; it
  builds no citation graph. `tools/probe_gmail_alerts.py` tests the Gmail side read-only.
  ```

12a-6. **Anchor**: `CLAUDE.md:329`, Unpaywall Downloader body. Replace the line beginning `GET \`https://api.unpaywall.org/v2/{doi}?email={user_email}\`. Uses \`best_oa_location.url_for_pdf\`` (through `strip illegal chars).`) with:
  ```
  GET `https://api.unpaywall.org/v2/{doi}?email={user_email}`. A 429 returns `reason="rate_limited"`
  and a 5xx `http_error`, since neither says anything about the paper; any other non-200, or no
  `best_oa_location`, is `no_oa_pdf`; do NOT add to library. It then tries the `url_for_pdf` of up
  to three open locations, best first, and after them up to three landing pages, downloading the
  PDF each one serves or names (`scrape_landing_page`). Saves to
  `{library_root}/tmp/{doi_sanitised}_{12 hex chars}.pdf`; the suffix is unique per download
  because concurrent downloads without a DOI all carry the label `unknown`.
  ```

12a-7. **Anchor**: `CLAUDE.md:104` and `:120`, Directory Structure.
  After `│   └── backfill_dialog.py        # Fingerprint scan progress + duplicate report` change that line's `└──` to `├──` and add:
  ```
  │   └── alerts_dialog.py          # Citation alerts window + failed-papers view
  ```
  After the `│   ├── dedupe.py      # ...` line (line 120) insert:
  ```
  │   ├── alert_parse.py   # Parse Scholar, publisher and HighWire alert emails into hits
  │   ├── alert_ledger.py  # AlertLedger: alerts.db (harvested papers, import queue, budget)
  │   ├── alert_mail.py    # GmailAlerts: IMAP label walk, header/body fetch, UID MOVE to Bin
  │   ├── alert_harvest.py # AlertHarvestWorker(QThread): mail to ledger, then bin
  │   ├── alert_import.py  # AlertImportController: paced, resumable ImportWorker batches
  │   ├── import_gate.py   # ImportGate: one ImportWorker at a time across windows
  ```

12a-8. **Anchor**: `CLAUDE.md:69`, Runtime data dir. Replace `\`paperbase.db\`, \`index/\`, \`settings.json\`,` with `\`paperbase.db\`, \`index/\`, \`settings.json\`, \`alerts.db\` (see Citation Alerts),`.

12a-9. **Anchor**: `CLAUDE.md:53`, Commands. After the `check_taxa_chips.py` line insert:
  ```
  py -3.12 tools/check_alerts_window.py    # Citation alerts window offscreen: failed mail check, queue, gate

  # Citation alerts: read-only Gmail check (needs GMAIL_APP_PASSWORD in credentials.env)
  py -3.12 tools/probe_gmail_alerts.py
  ```

### 12b. `README.md` (edits bottom-up)

12b-1. **Anchor**: `README.md:96`, between the Importing section's last line `The import dialog is non-modal. Close it and the import continues in the status bar.` and `## First-run import of an existing library`. Insert:
  ```

  ## Citation alerts

  **Citation alerts** on the toolbar reads a Gmail label (default `Alerts`) for Google Scholar, journal and publisher alert emails, records every paper they list, moves each email to the Bin once its papers are recorded, and imports the papers in the background. Mail from any other sender is left in place.

  Setup:

  1. Turn on 2-Step Verification for the Google account and create an app password at https://myaccount.google.com/apppasswords
  2. Add a line `GMAIL_APP_PASSWORD=<app password>` to `%USERPROFILE%\.abl\credentials.env`
  3. In **Settings → Citation alerts**, set the label, and the Gmail account if it differs from the email PaperBase uses for Crossref

  Unpaywall is used for at most 90,000 lookups a day, so a large backlog takes several days: leave PaperBase open, and when the day's allowance is spent the window waits until just after midnight UTC. Closing PaperBase stops after the papers in hand, and **Check mail and import** resumes. A manual import always takes priority. Papers with no free copy are tried again on runs at least 90 days later, up to four tries; **Failed papers…** lists them by reason and saves the full list.
  ```

12b-2. **Anchor**: `README.md:64`, Application data table. After `| \`settings.json\` | Library root, email, folder naming pattern |` insert `| \`alerts.db\` | Citation alerts: harvested papers, import queue, daily Unpaywall use |`.

12b-3. **Anchor**: `README.md:20`, Features. After `- Non-modal import: the application is fully usable during background import` insert `- **Citation alerts**: clears a Gmail alerts label into the library, binning each email once its papers are queued`.

- **Intent**: the project file must describe the current design for the next session; the README tells the user how to set up the password.
- **skill**: none
- **model**: sonnet
- **done-when**: each of these prints `1`: `grep -c "## Citation Alerts" CLAUDE.md`, `grep -c "Run all eleven" CLAUDE.md`, `grep -c "check_alerts_window.py" CLAUDE.md`, `grep -c "## Citation alerts" README.md`, `grep -c "alerts.db. | Citation alerts" README.md`; and `grep -c "doi_sanitised}.pdf" CLAUDE.md` prints `0`.

## D2 (driving session): live Gmail probe

1. `py -3.12 -c "from pathlib import Path; from dotenv import dotenv_values; print('GMAIL_APP_PASSWORD' in dotenv_values(Path.home() / '.abl' / 'credentials.env'))"` (prints only `True` or `False`; never print the file or the value).
2. If `False`: tell the user to create an app password (README step 1) and add `GMAIL_APP_PASSWORD=...` to `credentials.env` themselves, then stop. Never ask for or type the password.
3. If `True`: `py -3.12 tools/probe_gmail_alerts.py` should end `probe OK` and show the label's message count and the Bin's name. Report those lines. On `FAILED: ...`, report the message as is.

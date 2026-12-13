import imaplib
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from paperbase.core import alert_mail as am


class FakeIMAP:
    """Answers the commands GmailAlerts sends with what imaplib returns from Gmail."""

    def __init__(self, uids: list[int], login_ok: bool = True) -> None:
        self.uids = uids
        self.login_ok = login_ok
        self.calls: list[tuple] = []

    def login(self, user: str, password: str) -> tuple:
        if not self.login_ok:
            raise imaplib.IMAP4.error(b"[AUTHENTICATIONFAILED] Invalid credentials (Failure)")
        return "OK", [b"user authenticated"]

    def list(self) -> tuple:
        return "OK", [
            b'(\\HasNoChildren) "/" "Alerts"',
            b'(\\HasChildren \\Noselect) "/" "[Gmail]"',
            b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Bin"',
        ]

    def status(self, mailbox: str, items: str) -> tuple:
        return "OK", [f'"Alerts" (MESSAGES {len(self.uids)} UIDNEXT 45001)'.encode()]

    def select(self, mailbox: str) -> tuple:
        return "OK", [str(len(self.uids)).encode()]

    def logout(self) -> tuple:
        return "BYE", [b"LOGOUT Requested"]

    def uid(self, command: str, *args: str) -> tuple:
        self.calls.append((command, *args))
        if command == "SEARCH":
            lo, hi = map(int, args[1].split(":"))
            return "OK", [" ".join(str(u) for u in self.uids if lo <= u <= hi).encode()]
        if command == "FETCH":
            data: list = []
            for n, uid in enumerate(int(u) for u in args[0].split(",")):
                if "HEADER.FIELDS" in args[1]:
                    data.append((
                        f'{n + 1} (UID {uid} INTERNALDATE " 4-Dec-2026 01:10:55 +0200" '
                        "BODY[HEADER.FIELDS (FROM)] {62}".encode(),
                        b"From: Scholar <scholaralerts-noreply@google.com>\r\n\r\n",
                    ))
                    data.append(b")")
                else:  # the UID after the literal, as servers may send it
                    data.append((f"{n + 1} (BODY[] {{20}}".encode(), b"Subject: hi\r\n\r\nbody"))
                    data.append(f" UID {uid})".encode())
            return "OK", data
        return "OK", [None]


def _session(fake: FakeIMAP) -> am.GmailAlerts:
    # FakeIMAP answers only the IMAP4 methods GmailAlerts calls.
    return am.GmailAlerts(
        "me@gmail.com", "pw", "Alerts", connect=lambda: cast(imaplib.IMAP4, fake)
    )


def test_open_finds_the_bin_and_counts_the_label() -> None:
    fake = FakeIMAP([3, 7])
    session = _session(fake)
    assert session.open() == 2
    session.bin([3, 7])
    assert fake.calls[-1] == ("MOVE", "3,7", '"[Gmail]/Bin"')


def test_refused_sign_in_is_worded_for_the_user() -> None:
    with pytest.raises(am.AlertMailError, match="refused the sign-in"):
        _session(FakeIMAP([], login_ok=False)).open()


def test_uid_batches_walk_windows_below_the_line_limit() -> None:
    uids = [5, 19_999, 20_000, 20_001, 45_000]
    fake = FakeIMAP(uids)
    session = _session(fake)
    session.open()
    assert [u for batch in session.uid_batches(2) for u in batch] == uids
    windows = [c[2] for c in fake.calls if c[0] == "SEARCH"]
    assert windows == ["1:20000", "20001:40000", "40001:45000"]


def test_envelopes_and_messages_read_uid_from_either_half() -> None:
    session = _session(FakeIMAP([3, 7]))
    session.open()
    (first, _) = session.envelopes([3, 7])
    assert first == am.Envelope(3, "scholaralerts-noreply@google.com",
                                datetime(2026, 12, 3, 23, 10, 55, tzinfo=UTC))
    assert [(uid, msg["subject"]) for uid, msg in session.messages([3, 7])] == [
        (3, "hi"), (7, "hi")]


def test_app_password_comes_from_the_credentials_file(tmp_path: Path) -> None:
    creds = tmp_path / "credentials.env"
    creds.write_text('OTHER=1\nGMAIL_APP_PASSWORD="abcd efgh ijkl mnop"\n', encoding="utf-8")
    assert am.read_app_password(creds) == "abcdefghijklmnop"
    with pytest.raises(am.AlertMailError, match="GMAIL_APP_PASSWORD"):
        am.read_app_password(tmp_path / "missing.env")

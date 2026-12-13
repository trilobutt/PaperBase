"""GmailAlerts: one IMAP session on the Gmail label that collects citation alerts.

Standard-library `imaplib` against imap.gmail.com, signed in with a Gmail app password
read from the user's credentials file (never logged, never shown). Messages are addressed
by UID, which stays fixed while others are moved out of the label, and moved to the Bin
with `UID MOVE`; Gmail keeps binned mail for 30 days.
"""

import contextlib
import email
import email.message
import imaplib
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from dotenv import dotenv_values

from paperbase.core.alert_parse import sender_address

GMAIL_HOST = "imap.gmail.com"
GMAIL_PORT = 993
SOCKET_TIMEOUT = 60                      # seconds; bounds how long a stop request waits
CREDENTIALS_FILE = Path.home() / ".abl" / "credentials.env"
PASSWORD_KEY = "GMAIL_APP_PASSWORD"
# imaplib refuses a response line over 1,000,000 bytes, and one UID SEARCH over a label of
# 650,000 messages answers with about 4.5 MB. Searching windows of this many UIDs keeps
# every answer far below the limit.
UID_WINDOW = 20_000

_MONTHS = {m: i for i, m in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
    start=1,
)}
_INTERNALDATE_RE = re.compile(
    r'INTERNALDATE "\s?(\d{1,2})-(\w{3})-(\d{4}) (\d\d):(\d\d):(\d\d) ([+-])(\d\d)(\d\d)"'
)
_UID_RE = re.compile(r"\bUID (\d+)")
_LIST_RE = re.compile(r'^\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$')


class AlertMailError(Exception):
    """A failure the user can act on, worded for them."""


@dataclass(slots=True, frozen=True)
class Envelope:
    uid: int
    sender: str          # bare, lower-cased address
    received: datetime   # Gmail's INTERNALDATE, aware


class AlertMailbox(Protocol):
    """What the harvest needs from a mailbox; GmailAlerts is the real one."""

    def open(self) -> int: ...
    def close(self) -> None: ...
    def uid_batches(self, size: int) -> Iterator[list[int]]: ...
    def envelopes(self, uids: list[int]) -> list[Envelope]: ...
    def messages(self, uids: list[int]) -> list[tuple[int, email.message.Message]]: ...
    def bin(self, uids: list[int]) -> None: ...


def read_app_password(path: Path = CREDENTIALS_FILE) -> str:
    """The Gmail app password from the credentials file. Raises AlertMailError if absent."""
    values = dotenv_values(path) if path.is_file() else {}
    password = (values.get(PASSWORD_KEY) or "").replace(" ", "")
    if not password:
        raise AlertMailError(
            f"No {PASSWORD_KEY} in {path}. Create a Gmail app password and add it there."
        )
    return password


def quote_mailbox(name: str) -> str:
    """An IMAP quoted string, for mailbox names with spaces or brackets."""
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def parse_internaldate(text: str) -> datetime | None:
    """The INTERNALDATE in a FETCH response line, as an aware datetime."""
    match = _INTERNALDATE_RE.search(text)
    if not match:
        return None
    day, mon, year, hh, mm, ss, sign, oh, om = match.groups()
    if mon not in _MONTHS:
        return None
    offset = timedelta(hours=int(oh), minutes=int(om)) * (-1 if sign == "-" else 1)
    return datetime(int(year), _MONTHS[mon], int(day), int(hh), int(mm), int(ss),
                    tzinfo=UTC) - offset


def fetch_parts(data: list) -> list[tuple[str, bytes]]:
    """Pair each FETCH literal with the full text of its response line.

    imaplib returns a message's response as a (line-up-to-the-literal, literal) tuple
    followed by the rest of the line as bytes, and a server may put UID or INTERNALDATE in
    either half, so the two halves are joined before anything is looked for.
    """
    parts: list[tuple[str, bytes]] = []
    for entry in data:
        if isinstance(entry, tuple):
            parts.append((entry[0].decode("ascii", "replace"), entry[1]))
        elif isinstance(entry, bytes) and parts and entry.strip() != b")":
            meta, literal = parts[-1]
            parts[-1] = (meta + " " + entry.decode("ascii", "replace"), literal)
    return parts


def trash_name(list_lines: list[bytes]) -> str | None:
    r"""The mailbox carrying the \Trash attribute: "[Gmail]/Bin" or "[Gmail]/Trash"."""
    for raw in list_lines:
        match = _LIST_RE.match(raw.decode("utf-8", "replace"))
        if match and "\\trash" in match.group("flags").lower():
            name = match.group("name").strip()
            if name.startswith('"') and name.endswith('"'):
                name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            return name
    return None


class GmailAlerts:
    """An IMAP session on one Gmail label. Not thread-safe; one per worker."""

    def __init__(
        self,
        account: str,
        password: str,
        label: str,
        connect: Callable[[], imaplib.IMAP4] | None = None,
    ) -> None:
        self._account = account
        self._password = password
        self._label = label
        self._connect = connect or (
            lambda: imaplib.IMAP4_SSL(GMAIL_HOST, GMAIL_PORT, timeout=SOCKET_TIMEOUT)
        )
        self._conn: imaplib.IMAP4 | None = None
        self._trash = ""
        self._uidnext = 0

    @property
    def trash(self) -> str:
        """The Bin's IMAP name, known once open() has run."""
        return self._trash

    def open(self) -> int:
        """Sign in, find the Bin, select the label. Returns the label's message count."""
        conn = self._connect()
        self._conn = conn
        try:
            conn.login(self._account, self._password)
        except imaplib.IMAP4.error as e:
            raise AlertMailError(
                f"Gmail refused the sign-in for {self._account}. Check the app password "
                "and that the account has 2-Step Verification."
            ) from e
        typ, lines = conn.list()
        trash = trash_name([line for line in lines if isinstance(line, bytes)])
        if typ != "OK" or trash is None:
            raise AlertMailError("Gmail did not report a Bin folder over IMAP.")
        self._trash = trash
        typ, data = conn.status(quote_mailbox(self._label), "(MESSAGES UIDNEXT)")
        if typ != "OK":
            raise AlertMailError(f"Gmail has no label called {self._label!r}.")
        status = data[0].decode("ascii", "replace") if isinstance(data[0], bytes) else ""
        messages = re.search(r"MESSAGES (\d+)", status)
        uidnext = re.search(r"UIDNEXT (\d+)", status)
        if not messages or not uidnext:
            raise AlertMailError(f"Gmail gave no message count for {self._label!r}.")
        self._uidnext = int(uidnext.group(1))
        typ, _ = conn.select(quote_mailbox(self._label))
        if typ != "OK":
            raise AlertMailError(f"Gmail would not open the label {self._label!r}.")
        return int(messages.group(1))

    def close(self) -> None:
        if self._conn is None:
            return
        with contextlib.suppress(imaplib.IMAP4.error, OSError):
            self._conn.logout()
        self._conn = None

    def _uid(self, command: str, *args: str) -> list:
        assert self._conn is not None, "GmailAlerts not open"
        typ, data = self._conn.uid(command, *args)
        if typ != "OK":
            raise AlertMailError(f"Gmail answered {typ} to UID {command}.")
        return data

    def uid_batches(self, size: int) -> Iterator[list[int]]:
        """Every UID in the label, ascending, in lists of at most `size`."""
        for start in range(1, self._uidnext, UID_WINDOW):
            end = min(start + UID_WINDOW - 1, self._uidnext - 1)
            data = self._uid("SEARCH", "UID", f"{start}:{end}")
            found = sorted(
                uid for uid in (int(t) for t in b" ".join(data).split() if t.isdigit())
                if start <= uid <= end
            )
            for i in range(0, len(found), size):
                yield found[i : i + size]

    def envelopes(self, uids: list[int]) -> list[Envelope]:
        """Sender and received time of each message, from its headers alone."""
        data = self._uid(
            "FETCH", ",".join(map(str, uids)),
            "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM)])",
        )
        found: list[Envelope] = []
        for meta, literal in fetch_parts(data):
            uid = _UID_RE.search(meta)
            received = parse_internaldate(meta)
            if uid and received:
                header = email.message_from_bytes(literal)
                found.append(Envelope(int(uid.group(1)),
                                      sender_address(str(header.get("from", ""))), received))
        return found

    def messages(self, uids: list[int]) -> list[tuple[int, email.message.Message]]:
        """Whole messages, without marking them read."""
        data = self._uid("FETCH", ",".join(map(str, uids)), "(UID BODY.PEEK[])")
        found: list[tuple[int, email.message.Message]] = []
        for meta, literal in fetch_parts(data):
            if uid := _UID_RE.search(meta):
                found.append((int(uid.group(1)), email.message_from_bytes(literal)))
        return found

    def bin(self, uids: list[int]) -> None:
        """Move messages to the Bin, which takes them out of every label."""
        self._uid("MOVE", ",".join(map(str, uids)), quote_mailbox(self._trash))

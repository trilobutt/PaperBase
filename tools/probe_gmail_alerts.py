"""Read-only check of the Gmail side of the Citation alerts window.

Signs in with GMAIL_APP_PASSWORD from the credentials file, finds the Bin, counts the
alerts label, and classifies the senders of its first 200 messages. Moves nothing, marks
nothing read, prints no secret.

    py -3.12 tools/probe_gmail_alerts.py [--account me@gmail.com] [--label Alerts]
"""

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from paperbase.core.alert_mail import AlertMailError, GmailAlerts, read_app_password
from paperbase.core.alert_parse import is_alert_sender
from paperbase.main import _data_dir
from paperbase.ui.settings_dialog import Settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only check of Gmail alert access.")
    parser.add_argument("--account", help="default: the Settings alerts account or email")
    parser.add_argument("--label", help="default: the Settings alerts label")
    args = parser.parse_args(argv)
    # Settings are read only once the arguments parse, so --help touches no data directory.
    if args.account is None or args.label is None:
        settings = Settings.load(_data_dir() / "settings.json")
        args.account = args.account or settings.alerts_account or settings.user_email
        args.label = args.label or settings.alerts_label
    try:
        session = GmailAlerts(args.account, read_app_password(), args.label)
        total = session.open()
    except AlertMailError as e:
        print(f"FAILED: {e}")
        return 1
    try:
        print(f"label {args.label!r}: {total:,} messages; bin {session.trash!r}")
        first = next(session.uid_batches(200), [])
        envelopes = session.envelopes(first) if first else []
        kinds = Counter("alert" if is_alert_sender(e.sender) else "other" for e in envelopes)
        if envelopes:
            print(f"first {len(envelopes)}: {dict(kinds)}; received "
                  f"{min(e.received for e in envelopes):%Y-%m-%d} to "
                  f"{max(e.received for e in envelopes):%Y-%m-%d}")
        print("probe OK")
    finally:
        session.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

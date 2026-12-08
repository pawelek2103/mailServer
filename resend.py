#!/usr/bin/env python3
"""Find stored messages and re-send their Gmail copies (or export them).

Every received message is kept in the SQLite DB even when forwarding to
Gmail failed, so this tool can recover the missed copies later.

By default it only LISTS matching messages; nothing is sent or written
unless you pass --send or --export.

Examples (on the VPS, as root or with sudo):
    python3 resend.py --subject "confirmation"
    python3 resend.py --from noreply@shop.com --since 2026-12-01
    python3 resend.py --subject "confirmation" --send
    python3 resend.py --id 12 --id 15 --send
    python3 resend.py --subject "confirmation" --export ./recovered

Environment (FORWARD_TO, FORWARD_SMTP_*, DB_PATH) is read from
/etc/mailreceiver.env automatically, or from --env-file.
"""

from __future__ import annotations

import argparse
import json
import os
import smtplib
import sqlite3
import sys
import time
from pathlib import Path

DEFAULT_ENV_FILE = "/etc/mailreceiver.env"


def load_env_file(path: str) -> None:
    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def find_messages(args) -> list[sqlite3.Row]:
    db_path = args.db or os.environ.get("DB_PATH", "mail.db")
    if not Path(db_path).is_file():
        raise SystemExit(f"Database not found: {db_path} (use --db or set DB_PATH)")

    where = []
    params: list = []
    if args.id:
        where.append(f"id IN ({','.join('?' * len(args.id))})")
        params.extend(args.id)
    if args.sender:
        where.append("LOWER(mail_from) LIKE ?")
        params.append(f"%{args.sender.lower()}%")
    if args.recipient:
        where.append("LOWER(rcpt_tos) LIKE ?")
        params.append(f"%{args.recipient.lower()}%")
    if args.subject:
        where.append("LOWER(subject) LIKE ?")
        params.append(f"%{args.subject.lower()}%")
    if args.since:
        where.append("received_at >= ?")
        params.append(args.since)
    if args.until:
        where.append("received_at <= ?")
        params.append(args.until + ("z" if len(args.until) == 10 else ""))

    sql = "SELECT id, received_at, mail_from, rcpt_tos, subject, raw FROM messages"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id LIMIT ?"
    params.append(args.limit)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def describe(row: sqlite3.Row) -> str:
    rcpts = ", ".join(json.loads(row["rcpt_tos"]))
    return f"id={row['id']:<5} {row['received_at'][:19]}  from={row['mail_from']}  to={rcpts}  subject={row['subject']!r}"


def send_copies(rows: list[sqlite3.Row], delay: float) -> None:
    host = os.environ.get("FORWARD_SMTP_HOST", "")
    port = int(os.environ.get("FORWARD_SMTP_PORT", "587"))
    user = os.environ.get("FORWARD_SMTP_USER", "")
    password = os.environ.get("FORWARD_SMTP_PASS", "")
    forward_to = os.environ.get("FORWARD_TO", "")
    if not all([host, user, password, forward_to]):
        raise SystemExit("FORWARD_TO and FORWARD_SMTP_HOST/USER/PASS must be set (check --env-file)")

    if len(rows) > 400:
        print(f"WARNING: {len(rows)} messages selected. Free Gmail allows roughly 500")
        print("SMTP sends/day; sending more will make Gmail reject the rest.")
        if input("Continue anyway? [y/N] ").strip().lower() != "y":
            return

    sent, failed = 0, 0
    with smtplib.SMTP(host, port, timeout=30) as s:
        s.starttls()
        s.login(user, password)
        for row in rows:
            try:
                s.sendmail(user, [forward_to], row["raw"])
                sent += 1
                print(f"sent   id={row['id']}")
            except Exception as exc:
                failed += 1
                print(f"FAILED id={row['id']}: {exc}")
            time.sleep(delay)
    print(f"\nDone: {sent} sent, {failed} failed. Failed messages stay in the DB; just re-run.")


def export_messages(rows: list[sqlite3.Row], folder: str) -> None:
    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    for row in rows:
        path = out / f"message-{row['id']}.eml"
        path.write_bytes(row["raw"])
        print(f"wrote {path}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env-file", default=DEFAULT_ENV_FILE, help=f"env file to load (default: {DEFAULT_ENV_FILE})")
    ap.add_argument("--db", help="SQLite DB path (default: $DB_PATH or mail.db)")
    ap.add_argument("--id", type=int, action="append", help="match a specific message id (repeatable)")
    ap.add_argument("--from", dest="sender", help="match sender address substring")
    ap.add_argument("--to", dest="recipient", help="match recipient address substring")
    ap.add_argument("--subject", help="match subject substring (case-insensitive)")
    ap.add_argument("--since", help="received on/after this date, e.g. 2026-12-01")
    ap.add_argument("--until", help="received on/before this date, e.g. 2026-12-08")
    ap.add_argument("--limit", type=int, default=100, help="max messages to match (default: 100)")
    ap.add_argument("--send", action="store_true", help="re-send Gmail copies of the matched messages")
    ap.add_argument("--export", metavar="DIR", help="save matched messages as .eml files into DIR")
    ap.add_argument("--delay", type=float, default=2.0, help="seconds between sends (default: 2)")
    args = ap.parse_args()

    load_env_file(args.env_file)
    rows = find_messages(args)

    if not rows:
        print("No matching messages.")
        return

    print(f"{len(rows)} matching message(s):\n")
    for row in rows:
        print(describe(row))

    if not args.send and not args.export:
        print("\nList only. Re-run with --send to forward Gmail copies, or --export DIR to save .eml files.")
        return
    print()
    if args.export:
        export_messages(rows, args.export)
    if args.send:
        send_copies(rows, args.delay)


if __name__ == "__main__":
    main()

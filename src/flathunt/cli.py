"""Command line: `flathunt <command>`."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path


def _setup(verbose: bool):
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from .config import get_settings
    from .db import connect, init_db, sync_sources

    settings = get_settings()
    conn = connect(settings.db_path)
    init_db(conn)
    sync_sources(conn, settings.sources)
    return settings, conn


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="flathunt", description="London flat sourcing agent")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db", help="create or migrate the database")
    sub.add_parser("serve", help="run the always-on service (scheduler, alerts, Telegram bot)")
    p = sub.add_parser("tick", help="run whatever is due once and exit (for GitHub Actions or cron)")
    p.add_argument("--listen", type=int, default=0, help="seconds to wait for Telegram taps before exiting")
    p = sub.add_parser("run", help="run sources once now")
    p.add_argument("source", nargs="*", help="source ids (default: all enabled)")
    p = sub.add_parser("check-source", help="fetch a source and print what it finds, without saving")
    p.add_argument("source")
    sub.add_parser("score", help="re-score every property")
    p = sub.add_parser("top", help="print the best live flats")
    p.add_argument("-n", type=int, default=15)
    p = sub.add_parser("parse-email", help="parse a saved portal alert (.eml) and print the listings")
    p.add_argument("file")
    sub.add_parser("digest", help="send the Telegram digest now")
    p = sub.add_parser("selection", help="send the flats of 5.5/10 or more from the last 24 hours to Telegram")
    p.add_argument("--hours", type=int, default=24)
    sub.add_parser("test-telegram", help="send a test message to the Telegram chat")
    sub.add_parser("fetch-geodata", help="download Tube tunnel and main road geometry from OpenStreetMap")
    p = sub.add_parser("boundary-map", help="write an HTML map of the search boundary")
    p.add_argument("--out", default="data/boundary_map.html")
    p = sub.add_parser("weights", help="show or reset the learned scoring weights")
    p.add_argument("--reset", action="store_true")
    p = sub.add_parser("backup", help="write a compressed copy of the database")
    p.add_argument("--dir", default="data/backups")
    sub.add_parser("stats", help="database and source health summary")
    p = sub.add_parser("audit", help="how often each rating fact is found, per source")
    p.add_argument("--lookup", default="", help="comma separated portal listing ids to trace")
    args = ap.parse_args(argv)

    if args.cmd == "tick":
        logging.basicConfig(level=os.environ.get("FLATHUNT_LOG_LEVEL", "WARNING"), format="%(levelname)s %(name)s: %(message)s")
        from .app import tick

        print(json.dumps(tick(listen_seconds=args.listen)))
        return 0
    if args.cmd == "serve":
        logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        from .app import serve

        serve()
        return 0

    settings, conn = _setup(args.verbose)

    if args.cmd == "init-db":
        print(f"database ready at {settings.db_path}")
    elif args.cmd == "run":
        from .app import score_and_alert
        from .runner import run_source
        from .telegram import Telegram

        wanted = set(args.source)
        for src in settings.sources:
            if (wanted and src["id"] not in wanted) or (not wanted and not src.get("enabled", True)):
                continue
            rep = run_source(conn, settings, src)
            print(f"{src['id']}: ok={rep.ok} seen={rep.stats.seen} new properties={rep.stats.new_properties} "
                  f"new listings={rep.stats.new_listings} changed={rep.stats.changed} {rep.error or ''}")
            for n in rep.notes:
                if not n.startswith("page_text:"):
                    print("  note:", n)
        tg = Telegram()
        score_and_alert(conn, settings, tg if tg.configured else None)
    elif args.cmd == "check-source":
        from .collectors.base import CollectContext, build
        from .http import PoliteClient

        src = next(s for s in settings.sources if s["id"] == args.source)
        with PoliteClient(settings.user_agent) as client:
            res = build(src).collect(CollectContext(client, lambda *_: None))
        for c in res.candidates:
            print(json.dumps({k: v for k, v in c.to_dict().items() if k not in ("description", "raw", "image_urls")}, default=str))
        print(f"{len(res.candidates)} listings, {len(res.seen_external_ids)} ids seen, complete={res.complete}")
        for n in res.notes:
            print("note:", n[:300])
    elif args.cmd == "score":
        from .app import transport_for
        from .scoring import rescore_changed

        out = rescore_changed(conn, settings.criteria, transport_for(settings), all_props=True)
        print(f"{len(out)} scores changed")
    elif args.cmd == "top":
        from .notify import eligible, property_card
        import re as _re

        for pid, total, conf in eligible(conn)[: args.n]:
            text, _ = property_card(conn, pid)
            print(_re.sub(r"<[^>]+>", "", text), "\n")
    elif args.cmd == "parse-email":
        from .collectors.email_alerts import parse_message

        meta, cands = parse_message(Path(args.file).read_bytes())
        print(json.dumps(meta, default=str))
        for c in cands:
            print(json.dumps({k: v for k, v in c.to_dict().items() if k not in ("description", "raw")}, default=str))
    elif args.cmd == "digest":
        from .notify import send_digest
        from .telegram import Telegram

        print(f"{send_digest(conn, Telegram(), 'Manual')} new flats sent")
    elif args.cmd == "selection":
        from .notify import send_selection
        from .telegram import Telegram

        print(f"{send_selection(conn, Telegram(), args.hours)} flats sent")
    elif args.cmd == "test-telegram":
        from .telegram import Telegram

        tg = Telegram()
        if not tg.configured:
            print("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env")
            return 1
        tg.send("flathunt is connected. Alerts will arrive at 12:00 and 18:00, and instantly for 8.5+.")
        print("sent")
    elif args.cmd == "fetch-geodata":
        from .geodata import fetch_geodata

        for name, n in fetch_geodata(settings.config_dir / "geodata", settings.user_agent).items():
            print(f"{name}: {n} features")
    elif args.cmd == "boundary-map":
        from .geodata import boundary_map

        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(boundary_map(settings.config_dir / "boundary.geojson"))
        print(f"wrote {out}")
    elif args.cmd == "weights":
        from . import learn
        from .scoring import load_weights

        if args.reset:
            learn.reset(conn)
        print(json.dumps(load_weights(conn), indent=1))
    elif args.cmd == "backup":
        import gzip
        import sqlite3
        from datetime import datetime

        d = Path(args.dir)
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "flathunt.tmp.db"
        dst = sqlite3.connect(tmp)
        conn.backup(dst)
        dst.close()
        out = d / f"flathunt-{datetime.now():%Y%m%d-%H%M}.db.gz"
        with open(tmp, "rb") as fi, gzip.open(out, "wb") as fo:
            fo.write(fi.read())
        tmp.unlink()
        for old in sorted(d.glob("flathunt-*.db.gz"))[:-14]:
            old.unlink()
        print(f"wrote {out}")
    elif args.cmd == "audit":
        from .audit import lookup, report

        ids = [x.strip() for x in args.lookup.split(",") if x.strip()]
        print(lookup(conn, ids) if ids else report(conn))
    elif args.cmd == "stats":
        for r in conn.execute("SELECT phase1_verdict, COUNT(*) n FROM properties GROUP BY phase1_verdict"):
            print(f"{r['phase1_verdict']}: {r['n']}")
        for s in conn.execute("SELECT id, enabled, last_success_at, consecutive_errors, last_error FROM sources ORDER BY id"):
            print(f"{s['id']:28s} enabled={s['enabled']} last_ok={s['last_success_at']} errors={s['consecutive_errors']} {s['last_error'] or ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

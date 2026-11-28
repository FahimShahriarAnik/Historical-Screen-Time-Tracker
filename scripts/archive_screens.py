#!/usr/bin/env python3
"""
archive_screens.py — file Screen Time screenshots under meaningful names.

    mobile time tracker/archive/2026-11/2026-11-02_day.png
                                       2026-11-02_most-used.png
                                       2026-11-02_pickups.png
                                       2026-11-02_notifications.png
                                       week-2026-11-02_summary.png   (… _most-used / _pickups / _notifications)
    "Today" / current-week shots get a _partial suffix; repeats get _2, _3.
    Anything unrecognised goes to archive/unsorted/ with its original name.

Usage:
    python3 scripts/archive_screens.py [folder ...] [--dry-run]
    (default folder: the top level of `mobile time tracker/`; sync_all.py runs this after an import)
Only moves files inside `mobile time tracker/`; nothing is deleted.
"""
import argparse
import re
import shutil
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import import_iphone as ip  # noqa: E402

ARCHIVE = ip.DEFAULT_DIR / "archive"
IMG = (".png", ".jpg", ".jpeg")
WEEK_RANGE = re.compile(r"^([A-Za-z]{3,9})\.?\s+(\d{1,2})\s*[-–]\s*\d{1,2},?\s*(\d{4})?$")


def week_start_of(lines, cap):
    """Monday of the week a Week-view screen shows, and whether it's the unfinished current week."""
    texts = [l["text"].strip() for l in lines if l["y"] < 0.45]
    cap_mon = cap.date() - timedelta(days=cap.weekday())
    for t in texts:
        m = ip.WEEK_HDR.match(t) or WEEK_RANGE.match(t)
        if m:
            mo, dd = ip.month_num(m.group(1)), int(m.group(2))
            d = cap.date().replace(month=mo, day=dd)
            if d > cap.date():
                d = d.replace(year=d.year - 1)
            return d - timedelta(days=d.weekday()), False
    if any(t.startswith("Last Week") for t in texts):
        return cap_mon - timedelta(days=7), False
    if any(t in ("This Week", "Daily Average") for t in texts):
        return cap_mon, True
    return None, False


def week_kind(lines):
    txt = " ".join(l["text"] for l in lines)
    if "Total Screen Time" in txt:
        return "summary"
    if "Total Pickups" in txt or "First Used After Pickup" in txt:
        return "pickups"
    if "Most Used" in txt or "Show Categ" in txt:
        return "most-used"
    return "notifications"


def plan(files):
    texts = ip.ocr(files)
    out = []
    for p in files:
        lines, cap = texts.get(str(p), []), ip.capture_time(p)
        rec = ip.parse(p, lines, cap)
        name = None
        if rec["kind"] == "day":
            if None not in rec["chart"]:
                kind = "day"
            else:
                k, _ = ip.parse_extra(lines)
                kind = {"apps": "most-used", "pickups": "pickups", "notifs": "notifications"}.get(k)
            if kind:
                name = f"{rec['date'].isoformat()}_{kind}{'_partial' if rec['today'] else ''}"
                month = rec["date"].strftime("%Y-%m")
        if name is None:
            start, partial = week_start_of(lines, cap)
            if start:
                name = f"week-{start.isoformat()}_{week_kind(lines)}{'_partial' if partial else ''}"
                month = start.strftime("%Y-%m")
        out.append((p, f"{month}/{name}" if name else None))
    return out


def main():
    ap = argparse.ArgumentParser(description="File Screen Time screenshots under meaningful names")
    ap.add_argument("folders", nargs="*", default=[str(ip.DEFAULT_DIR)])
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    files = sorted(p for f in args.folders for p in Path(f).glob("*") if p.suffix.lower() in IMG)
    if not files:
        print("No screenshots to archive.")
        return
    taken, moves = set(), []
    for p, rel in plan(files):
        if rel is None:
            dest = ARCHIVE / "unsorted" / p.name
        else:
            dest, n = ARCHIVE / f"{rel}{p.suffix.lower()}", 2
            while dest in taken or dest.exists():
                dest, n = ARCHIVE / f"{rel}_{n}{p.suffix.lower()}", n + 1
        taken.add(dest)
        moves.append((p, dest))
    for p, dest in moves:
        print(f"{p.parent.name}/{p.name:14} → {dest.relative_to(ip.DEFAULT_DIR)}")
    unsorted = sum(d.parent.name == "unsorted" for _, d in moves)
    print(f"\n{len(moves)} files · {unsorted} unsorted{' · --dry-run: nothing moved' if args.dry_run else ''}")
    if args.dry_run:
        return
    for p, dest in moves:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(p), str(dest))
    for f in args.folders:   # remove folders this emptied (never the inbox itself)
        d = Path(f)
        if d.resolve() != ip.DEFAULT_DIR.resolve() and d.is_dir() and not any(d.iterdir()):
            d.rmdir()


if __name__ == "__main__":
    main()

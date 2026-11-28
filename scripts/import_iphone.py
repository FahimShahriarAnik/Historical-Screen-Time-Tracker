#!/usr/bin/env python3
"""
import_iphone.py — turn iPhone Screen Time screenshots into data rows.

Normally run via scripts/sync_all.py (every 3 weeks). iOS shows only the current
week + the 3 before it, so a longer gap loses days.
  1. iPhone → Settings → Screen Time → See All App & Website Activity.
     Day tab: screenshot every day (tap each bar, swipe back to earlier weeks).
     Week tab: screenshot each full week (used only as a checksum).
  2. Put the screenshots in `mobile time tracker/` (top level only — sync_all.py
     then files them in `mobile time tracker/archive/<month>/` via archive_screens.py).
  3. python3 scripts/import_iphone.py --dry-run   # preview + checks, writes nothing
     python3 scripts/import_iphone.py             # append new days to data/

What it writes (append-only; dates already present are never touched):
  data/screentime.csv         one row per day: total_mins (exact) + cat_social /
                              cat_entertainment / cat_productivity when they're in
                              the day's top 3. Pickups / apps stay blank.
  data/iphone_categories.csv  date, rank, category, mins — the top 3 categories
                              exactly as shown (incl. Travel / Other / etc.)
  data/iphone_hourly.csv      date, hour, metric, value, estimated — minutes per
                              hour MEASURED FROM BAR HEIGHTS (estimated=Y).
                              Accepted only if the bars sum to within 5 min (or 3%,
                              whichever is larger) of the day's exact total.

"Today" screenshots are skipped (the day isn't over). Week views are checked
against the sum of their 7 days. Text is read with Apple's on-device Vision OCR
(scripts/ocr_helper.swift, compiled once into scripts/.bin/).
"""

import argparse
import csv
import json
import re
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DEFAULT_DIR = ROOT / "mobile time tracker"
ST_CSV = DATA / "screentime.csv"
CAT_CSV = DATA / "iphone_categories.csv"
HOURLY_CSV = DATA / "iphone_hourly.csv"
APPS_CSV = DATA / "iphone_apps.csv"
DAILY_CSV = DATA / "iphone_daily.csv"
OCR_SRC = ROOT / "scripts" / "ocr_helper.swift"
OCR_BIN = ROOT / "scripts" / ".bin" / "ocr_helper"

# Fallback only — the real header is read from screentime.csv so rows always line up with log.py.
ST_HEADER_FALLBACK = (
    ["date", "week_start", "total_mins"]
    + [f"pick_{h}" for h in ["12am"] + [f"{i}am" for i in range(1, 12)] + ["12pm"] + [f"{i}pm" for i in range(1, 12)]]
    + [f"app{i}_{k}" for i in range(1, 6) for k in ("name", "mins")]
    + ["cat_social", "cat_entertainment", "cat_productivity", "cat_other", "first_app", "exercise_yn", "notes"]
)
CAT_HEADER = ["date", "rank", "category", "mins"]
HOURLY_HEADER = ["date", "hour", "metric", "value", "estimated"]
APPS_CSV_NAME, DAILY_CSV_NAME = "iphone_apps.csv", "iphone_daily.csv"
APPS_HEADER = ["date", "list", "rank", "app", "value"]   # list: screen_mins | first_used_after_pickup | notifications
DAILY_HEADER = ["date", "pickups", "first_pickup", "notifications"]
ST_CAT_COLS = {"Social": "cat_social", "Entertainment": "cat_entertainment",
               "Productivity & Finance": "cat_productivity", "Productivity": "cat_productivity"}

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], 1)}
DAY_HDR = re.compile(r"^(Today|Yesterday|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s*([A-Za-z]+)\s+(\d{1,2})$")
WEEK_HDR = re.compile(r"^([A-Za-z]{3,9})\.?\s+(\d{1,2})\s*[-–]\s*(?:[A-Za-z]{3,9}\.?\s+)?\d{1,2}\s+Average$")
DUR = re.compile(r"^\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*$")

GREEN, YELLOW, RED, DIM, BOLD, RESET = "\033[92m", "\033[93m", "\033[91m", "\033[2m", "\033[1m", "\033[0m"


def dur(text):
    m = DUR.match(text or "")
    if not m or not (m.group(1) or m.group(2)):
        return None
    return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)


def tol(total):
    """Allowed gap between summed hourly bars and the exact daily total."""
    return max(5, 0.03 * (total or 0))


def month_num(name):
    name = name.lower()
    for full, n in MONTHS.items():
        if full.startswith(name[:3]):
            return n
    return None


# ── OCR ────────────────────────────────────────────────────────────────────────
def ocr_binary():
    if not OCR_BIN.exists() or OCR_BIN.stat().st_mtime < OCR_SRC.stat().st_mtime:
        OCR_BIN.parent.mkdir(exist_ok=True)
        print(f"{DIM}Compiling OCR helper (one-time, ~10s)…{RESET}")
        subprocess.run(["swiftc", "-O", str(OCR_SRC), "-o", str(OCR_BIN)], check=True)
    return OCR_BIN


def ocr(paths):
    if not paths:
        return {}
    out = subprocess.run([str(ocr_binary()), *map(str, paths)], capture_output=True, text=True, check=True)
    res = {}
    for line in out.stdout.splitlines():
        o = json.loads(line)
        res[o["file"]] = sorted(o["lines"], key=lambda l: (l["y"], l["x"]))
    return res


# ── image helpers ─────────────────────────────────────────────────────────────
def capture_time(path):
    try:
        ex = Image.open(path).getexif()
        raw = ex.get_ifd(0x8769).get(36867) or ex.get(306)
        if raw:
            return datetime.strptime(raw, "%Y:%m:%d %H:%M:%S")
    except Exception:
        pass
    return datetime.fromtimestamp(path.stat().st_mtime)


def measure_bars(path, chart_top_y, chart_bottom_y, top_value=60.0):
    """Minutes per hour from the Day view's hourly bar chart.
    chart_top_y / chart_bottom_y: normalized y range that contains the chart (from OCR anchors).
    Handles 23/25-hour DST days by counting hour slots per 6-hour section."""
    im = np.asarray(Image.open(path).convert("RGB")).astype(int)
    H, W, _ = im.shape
    y0, y1 = int(chart_top_y * H), int(chart_bottom_y * H)
    x0, x1 = int(0.05 * W), int(0.86 * W)
    reg = im[y0:y1, x0:x1]
    flat = reg.reshape(-1, 3)
    colors, counts = np.unique(flat, axis=0, return_counts=True)
    bg = colors[counts.argmax()]
    # gridline color = most common non-background color in rows that are mostly non-bg
    nonbg = (np.abs(reg - bg).sum(-1) > 12)
    line_rows = [i for i, f in enumerate(nonbg.mean(1)) if f > 0.85]
    if len(line_rows) < 2:
        raise ValueError("chart gridlines not found")
    grid = np.median(reg[line_rows[-1]], axis=0)
    is_grid = (np.abs(reg - grid) <= 8).all(-1)
    hrows = [y0 + i for i, f in enumerate(is_grid.mean(1)) if f > 0.5]
    groups = []
    for r in hrows:
        if groups and r - groups[-1][-1] <= 1:
            groups[-1].append(r)
        else:
            groups.append([r])
    top, base = groups[0][0], groups[-1][0]
    ppm = (base - top) / top_value
    if ppm < 1:
        raise ValueError("chart scale not found")
    band = is_grid[top - y0 + 3: base - y0 - 2]
    vcols = [x0 + i for i, f in enumerate(band.mean(0)) if f > 0.3]
    vx = []
    for c in vcols:
        if vx and c - vx[-1][-1] <= 1:
            vx[-1].append(c)
        else:
            vx.append([c])
    vx = [sum(v) / len(v) for v in vx]
    if len(vx) == 4:   # right-hand gridline sits on the crop edge in some shots: infer it from the spacing
        vx.append(vx[-1] + float(np.median(np.diff(vx))))
    if len(vx) < 5:
        raise ValueError(f"expected 5 vertical gridlines, found {len(vx)}")
    vx = vx[:5] if len(vx) == 5 else [vx[0]] + vx[-4:]
    sections = [vx[i + 1] - vx[i] for i in range(4)]
    unit = sorted(sections)[1] / 6  # median-ish 6-hour section
    slots_per = [round(s / unit) for s in sections]
    n = sum(slots_per)
    hours = {24: list(range(24)), 25: [0, 1, 1] + list(range(2, 24)), 23: [0, 1] + list(range(3, 24))}.get(n)
    if hours is None:
        raise ValueError(f"unexpected slot count {n}")
    centers = []
    for i, k in enumerate(slots_per):
        w = sections[i] / k
        centers += [vx[i] + (j + 0.5) * w for j in range(k)]
    mins = {h: 0.0 for h in range(24)}
    for h, cx in zip(hours, centers):
        best = 0
        for dx in (-2, 0, 2):
            x, y, run = int(cx) + dx, base - 1, 0
            while y > top - 5 and np.abs(im[y, x] - bg).sum() > 12:
                y -= 1
                run += 1
            best = max(best, run)
        mins[h] += min(best / ppm, top_value * 1.5)
    return mins, n


def crop_total(path, header_y, tmpdir):
    im = Image.open(path).convert("L")
    W, H = im.size
    box = (0, int((header_y + 0.012) * H), int(0.65 * W), int((header_y + 0.07) * H))
    c = ImageOps.invert(im.crop(box)).resize((int(0.65 * W) * 2, int(0.058 * H) * 2))
    out = Path(tmpdir) / f"{path.stem}_total.png"
    c.save(out)
    return out


# ── parsing ───────────────────────────────────────────────────────────────────
def parse(path, lines, cap):
    cands = [l for l in lines if 0.15 < l["y"] < 0.40 and (DAY_HDR.match(l["text"]) or l["text"].endswith("Average"))]
    # the in-page header (lowest), not the sticky copy at the top when the page is scrolled
    hdr = max(cands, key=lambda l: l["y"]) if cands else None
    if not hdr:
        return {"kind": "skip", "why": "not a Screen Time Day/Week view"}
    t = hdr["text"]
    m = DAY_HDR.match(t)
    if m:
        mo, dd = month_num(m.group(2)), int(m.group(3))
        d = date(cap.year, mo, dd)
        if d > cap.date():
            d = date(cap.year - 1, mo, dd)
        rec = {"kind": "day", "date": d, "today": m.group(1) == "Today", "hdr_y": hdr["y"]}
        below = [l for l in lines if hdr["y"] < l["y"] < hdr["y"] + 0.07 and dur(l["text"]) is not None and l["h"] > 0.025]
        rec["total"] = dur(below[0]["text"]) if below else None
        axis = [l for l in lines if re.fullmatch(r"12\s?AM", l["text"].replace(" ", " "))]
        upd = next((l for l in lines if l["text"].startswith("Updated")), None)
        ax_y = axis[-1]["y"] if axis else None
        rec["axis_y"] = ax_y
        lab60 = next((l for l in lines if l["text"] == "60m"), None)
        rec["chart"] = (lab60["y"] - 0.01 if lab60 else None, ax_y)
        cats = []
        if ax_y and upd:
            vals = [l for l in lines if ax_y < l["y"] < upd["y"] and dur(l["text"]) is not None]
            for v in vals:
                lab = [l for l in lines if v["y"] - 0.04 < l["y"] < v["y"] - 0.005 and abs(l["x"] - v["x"]) < 0.03 and dur(l["text"]) is None]
                if lab:
                    cats.append((v["x"], lab[0]["text"], dur(v["text"])))
        rec["cats"] = [(name, mins) for _, name, mins in sorted(cats)]
        return rec
    # week view
    if t == "Daily Average":
        return {"kind": "skip", "why": "current (incomplete) week"}
    if t.startswith("Last Week"):
        cap_mon = cap.date() - timedelta(days=cap.weekday())
        start = cap_mon - timedelta(days=7)
    else:
        w = WEEK_HDR.match(t)
        if not w:
            return {"kind": "skip", "why": f"unrecognized week header {t!r}"}
        mo, dd = month_num(w.group(1)), int(w.group(2))
        start = date(cap.year, mo, dd)
        if start > cap.date():
            start = date(cap.year - 1, mo, dd)
        start -= timedelta(days=start.weekday())
    tst = next((l for l in lines if l["text"] == "Total Screen Time"), None)
    total = None
    if tst:
        same = [l for l in lines if abs(l["y"] - tst["y"]) < 0.01 and dur(l["text"]) is not None]
        total = dur(same[0]["text"]) if same else None
    return {"kind": "week", "start": start, "total": total}


# ── Most Used / Pickups / Notifications screens ───────────────────────────────
NUM = re.compile(r"\d+")
TIME = re.compile(r"(\d{1,2}:\d{2})\s*([AP]M)", re.I)


def clean(t):
    return re.sub(r"^[\s•·\-*'\"]+|[°'\s]+$", "", t or "")


def count(t):
    t = clean(t)
    if not re.fullmatch(r"\d{1,4}", t):
        return None
    if len(t) > 1 and t[0] == "0":        # a bullet often OCRs as a leading 0: "• 8" → "08"
        t = t[1:]
    return int(t)


def list_rows(lines, y_from, value_of):
    """App rows below y_from: name (x≈0.19) with its value on the line just below."""
    names = [l for l in lines if l["y"] > y_from and 0.15 < l["x"] < 0.3 and l["h"] >= 0.013
             and re.search(r"[A-Za-z]{2}", l["text"]) and dur(clean(l["text"])) is None]
    out = []
    for n in sorted(names, key=lambda l: l["y"]):
        vals = [l for l in lines if n["y"] + 0.005 < l["y"] < n["y"] + 0.045 and l is not n and 0.18 < l["x"] < 0.8]
        v = next((value_of(l["text"]) for l in sorted(vals, key=lambda l: l["y"]) if value_of(l["text"]) is not None), None)
        if v is not None:
            out.append((n["text"].strip(), v))
    return out


def monotone(rows):
    """Lists are sorted high → low. A count that breaks the order is usually OCR glue
    ('• 9' → '19', '• 28 >' → '287'): drop its stray first or last digit if that fixes the order, else drop the row."""
    out = []
    for app, v in rows:
        prev = out[-1][1] if out else None
        if prev is not None and v > prev:
            t = str(v)
            fix = next((int(c) for c in (t[1:], t[:-1]) if c and int(c) <= prev), None)
            if fix is None:
                continue
            v = fix
        out.append((app, v))
    return out


def chart_anchors(lines):
    """(top_y, bottom_y, top_value) of a Pickups/Notifications hourly chart, from its axis labels."""
    axis = [l for l in lines if re.fullmatch(r"12\s?AM", l["text"].strip())]
    if not axis:
        return None
    ay = axis[0]["y"]
    labs = [(l["y"], count(l["text"])) for l in lines if l["x"] > 0.8 and ay - 0.11 < l["y"] < ay and count(l["text"])]
    if not labs:
        return None
    ty, tv = min(labs)
    return ty - 0.01, ay, float(tv)


def parse_extra(lines):
    """Classify a scrolled Day screen and pull its numbers. Returns (kind, data) or (None, None)."""
    txt = {l["text"].strip(): l for l in lines}
    if "Total Pickups" in txt:
        tp = txt["Total Pickups"]
        total = next((count(l["text"]) for l in lines if abs(l["x"] - tp["x"]) < 0.05 and tp["y"] < l["y"] < tp["y"] + 0.04), None)
        fp = txt.get("First Pickup")
        first = None
        if fp:
            m = next((TIME.search(l["text"]) for l in lines if fp["y"] < l["y"] < fp["y"] + 0.04 and TIME.search(l["text"])), None)
            first = f"{m.group(1)} {m.group(2).upper()}" if m else None
        hdr = txt.get("First Used After Pickup")
        apps = monotone(list_rows(lines, hdr["y"] + 0.01, count)) if hdr else []
        return "pickups", {"total": total, "first": first, "apps": apps, "chart": chart_anchors(lines)}
    if "Most Used" in txt:
        return "apps", {"apps": list_rows(lines, txt["Most Used"]["y"] + 0.01, lambda t: dur(clean(t)))}
    anchors = chart_anchors(lines)
    big = [l for l in lines if 0.22 < l["y"] < 0.36 and l["x"] < 0.3 and l["h"] > 0.026 and count(l["text"]) is not None]
    if anchors and big:   # Notifications: big total, hourly chart, per-app counts below the axis
        return "notifs", {"total": count(big[0]["text"]), "apps": monotone(list_rows(lines, anchors[1] + 0.01, count)), "chart": anchors}
    return None, None


# ── csv helpers ───────────────────────────────────────────────────────────────
def existing_dates(path):
    if not path.exists():
        return set()
    with open(path, newline="") as f:
        return {r["date"] for r in csv.DictReader(f) if r.get("date")}


def append(path, header, rows):
    if not rows:
        return
    new = not path.exists() or not path.read_text().strip()
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=header)
        if new:
            w.writeheader()
        w.writerows(rows)


def st_header():
    if ST_CSV.exists():
        with open(ST_CSV, newline="") as f:
            h = next(csv.reader(f), None)
            if h:
                return h
    return ST_HEADER_FALLBACK


# ── main ──────────────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description="Import iPhone Screen Time screenshots")
    ap.add_argument("folder", nargs="?", default=str(DEFAULT_DIR))
    ap.add_argument("--dry-run", action="store_true", help="parse and check only; write nothing")
    args = ap.parse_args()

    folder = Path(args.folder)
    files = sorted(p for p in folder.glob("*") if p.suffix.lower() in (".png", ".jpg", ".jpeg"))
    if not files:
        sys.exit(f"No screenshots found in {folder}")
    print(f"{BOLD}Reading {len(files)} screenshots from {folder.name}/{RESET}")

    texts = ocr(files)
    days, weeks, skipped, extras = {}, {}, [], {}
    for p in files:
        cap = capture_time(p)
        rec = parse(p, texts.get(str(p), []), cap)
        rec["file"], rec["cap"] = p, cap
        if rec["kind"] == "day" and None in rec["chart"]:
            kind, data = parse_extra(texts.get(str(p), []))
            if kind and not rec["today"]:
                data["file"], data["cap"] = p, cap
                prev = extras.setdefault(rec["date"], {}).get(kind)
                if not prev or cap > prev["cap"]:
                    extras[rec["date"]][kind] = data
                continue
        if rec["kind"] == "day":
            if rec["today"]:
                skipped.append((p.name, f"{rec['date']} is today at capture time (partial day)"))
                continue
            # several shots of one day (e.g. scrolled down to Pickups): keep the most complete, then the latest
            def rank(r): return (None not in r["chart"], r["total"] is not None, r["cap"])
            prev = days.get(rec["date"])
            if not prev or rank(rec) > rank(prev):
                days[rec["date"]] = rec
        elif rec["kind"] == "week":
            if rec["total"] is not None or rec["start"] not in weeks:   # scrolled week screens have no total
                weeks[rec["start"]] = rec
        else:
            skipped.append((p.name, rec["why"]))

    # hourly bars + total cross-check; re-OCR the big number when it's missing or disagrees
    for d, r in days.items():
        try:
            top, bottom = r["chart"]
            r["hourly"], r["slots"] = measure_bars(r["file"], top, bottom)
            r["bar_sum"] = sum(r["hourly"].values())
        except Exception as e:
            r["hourly"], r["bar_sum"], r["bar_err"] = None, None, str(e)
    retry = [r for r in days.values() if r["total"] is None or (r["bar_sum"] is not None and abs(r["bar_sum"] - r["total"]) > tol(r["total"]))]
    if retry:
        with tempfile.TemporaryDirectory() as td:
            crops = {crop_total(r["file"], r["hdr_y"], td): r for r in retry}
            res = ocr(list(crops))
            for cpath, r in crops.items():
                vals = [dur(l["text"]) for l in res.get(str(cpath), []) if dur(l["text"]) is not None]
                if vals:
                    r["total"] = vals[0]

    # report
    print(f"\n{'date':<12}{'day':<5}{'total':>7}{'bars':>8}  top categories")
    ok_days = []
    for d in sorted(days):
        r = days[d]
        tot, bs = r["total"], r["bar_sum"]
        status = ""
        if tot is None:
            status = f"{RED}✗ total unreadable — check {r['file'].name}{RESET}"
        elif bs is None:
            status = f"{YELLOW}! bars unreadable ({r.get('bar_err')}) — total kept, hourly skipped{RESET}"
        elif abs(bs - tot) > tol(tot):
            status = f"{YELLOW}! bars sum {bs:.0f} ≠ total {tot} — hourly skipped, check {r['file'].name}{RESET}"
            r["hourly"] = None
        elif abs(bs - tot) > 5:
            status = f"{DIM}(bars {bs - tot:+.0f} min vs total — within 3%, kept){RESET}"
        if r.get("slots") in (23, 25):
            status += f" {DIM}({r['slots']}-hour DST day){RESET}"
        if tot is not None:
            ok_days.append(d)
        cats = ", ".join(f"{n} {m}m" for n, m in r["cats"])
        col = GREEN if (tot or 0) < 120 else YELLOW if (tot or 0) <= 240 else RED
        print(f"{d.isoformat():<12}{d.strftime('%a'):<5}{col}{(tot if tot is not None else '?'):>7}{RESET}"
              f"{(f'{bs:.0f}' if bs is not None else '-'):>8}  {cats} {status}")

    if weeks:
        print(f"\n{BOLD}Week checksums{RESET} (sum of 7 days vs Week view total)")
        for start in sorted(weeks):
            w = weeks[start]
            ds = [start + timedelta(days=i) for i in range(7)]
            have = [days[x]["total"] for x in ds if x in days and days[x]["total"] is not None]
            if len(have) < 7 or w["total"] is None:
                print(f"  {start} week: {DIM}incomplete ({len(have)}/7 days) — not checked{RESET}")
                continue
            diff = sum(have) - w["total"]
            mark = f"{GREEN}✓{RESET}" if abs(diff) <= 10 else f"{RED}✗{RESET}"
            print(f"  {start} week: days {sum(have)} vs week {w['total']}  (diff {diff:+d}) {mark}")
    for name, why in skipped:
        print(f"  {DIM}skipped {name}: {why}{RESET}")

    # write (append-only, new dates only)
    have_st, have_cat = existing_dates(ST_CSV), existing_dates(CAT_CSV)
    have_hr = set()   # (date, metric) — pickups/notifications can arrive later than screen minutes
    if HOURLY_CSV.exists():
        with open(HOURLY_CSV, newline="") as f:
            have_hr = {(r["date"], r["metric"]) for r in csv.DictReader(f)}
    header = st_header()
    st_rows, cat_rows, hr_rows = [], [], []
    for d in ok_days:
        r, ds = days[d], d.isoformat()
        if ds not in have_st:
            row = {k: "" for k in header}
            row.update(date=ds, week_start=(d - timedelta(days=d.weekday())).isoformat(),
                       total_mins=r["total"], notes="screenshot import")
            for name, mins in r["cats"]:
                if name in ST_CAT_COLS and ST_CAT_COLS[name] in row:
                    row[ST_CAT_COLS[name]] = mins
            st_rows.append(row)
        if ds not in have_cat:
            cat_rows += [{"date": ds, "rank": i, "category": n, "mins": m} for i, (n, m) in enumerate(r["cats"], 1)]
        if r["hourly"] and (ds, "screen_mins") not in have_hr:
            hr_rows += [{"date": ds, "hour": h, "metric": "screen_mins", "value": round(v, 1), "estimated": "Y"}
                        for h, v in sorted(r["hourly"].items())]

    # ── Most Used / Pickups / Notifications (scrolled Day screens)
    have_daily, have_apps = existing_dates(DAILY_CSV), set()
    if APPS_CSV.exists():
        with open(APPS_CSV, newline="") as f:
            have_apps = {(r["date"], r["list"]) for r in csv.DictReader(f)}
    daily_rows, app_rows = [], []
    if extras:
        print(f"\n{BOLD}Pickups · notifications · most used{RESET}  (hourly bars must add up to the exact total)")
        print(f"{'date':<12}{'pickups':>9}{'bars':>6}{'first':>10}{'notifs':>8}{'bars':>6}{'apps':>6}  top app")
    for d in sorted(extras):
        ex, ds = extras[d], d.isoformat()
        pk, nt, mu = ex.get("pickups"), ex.get("notifs"), ex.get("apps")
        flags, sums = [], {}
        for key, metric in (("pickups", "pickups"), ("notifs", "notifications")):
            e = ex.get(key)
            if not e or not e.get("chart") or e.get("total") is None:
                continue
            try:
                vals, _ = measure_bars(e["file"], *e["chart"])
                vals = {h: round(v) for h, v in vals.items()}
                sums[key] = sum(vals.values())
                if abs(sums[key] - e["total"]) <= max(2, 0.05 * e["total"]):
                    if (ds, metric) not in have_hr:
                        hr_rows += [{"date": ds, "hour": h, "metric": metric, "value": v, "estimated": "Y"} for h, v in sorted(vals.items())]
                else:
                    flags.append(f"{metric} bars {sums[key]} ≠ {e['total']}, hourly skipped")
            except Exception as err:
                flags.append(f"{metric} bars unreadable ({err})")
        if ds not in have_daily and (pk or nt):
            daily_rows.append({"date": ds, "pickups": pk["total"] if pk else "", "first_pickup": (pk or {}).get("first") or "",
                               "notifications": nt["total"] if nt and nt["total"] is not None else ""})
        for lst, e in (("screen_mins", mu), ("first_used_after_pickup", pk), ("notifications", nt)):
            if e and e["apps"] and (ds, lst) not in have_apps:
                app_rows += [{"date": ds, "list": lst, "rank": i, "app": a, "value": v} for i, (a, v) in enumerate(e["apps"], 1)]
            if e and any(b[1] > a[1] for a, b in zip(e["apps"], e["apps"][1:])):
                flags.append(f"{lst} list not in descending order — check {e['file'].name}")
        top = f"{mu['apps'][0][0]} {mu['apps'][0][1]}m" if mu and mu["apps"] else "-"
        print(f"{ds:<12}{(pk or {}).get('total') or '-':>9}{sums.get('pickups', '-'):>6}{(pk or {}).get('first') or '-':>10}"
              f"{(nt or {}).get('total') if nt else '-':>8}{sums.get('notifs', '-'):>6}{len(mu['apps']) if mu else 0:>6}  {top}"
              + (f"  {YELLOW}{'; '.join(flags)}{RESET}" if flags else ""))

    new_days = len(st_rows)
    print(f"\nNew days: {new_days}  (already in screentime.csv: {len(ok_days) - new_days}) · "
          f"new pickup/notification days: {len(daily_rows)} · app rows: {len(app_rows)}")
    if args.dry_run:
        print(f"{DIM}--dry-run: nothing written.{RESET}")
        return
    append(ST_CSV, header, st_rows)
    append(CAT_CSV, CAT_HEADER, cat_rows)
    append(HOURLY_CSV, HOURLY_HEADER, hr_rows)
    append(DAILY_CSV, DAILY_HEADER, daily_rows)
    append(APPS_CSV, APPS_HEADER, app_rows)
    print(f"{GREEN}✓ Wrote {len(st_rows)} days → screentime.csv, {len(cat_rows)} rows → iphone_categories.csv, "
          f"{len(hr_rows)} rows → iphone_hourly.csv, {len(daily_rows)} → iphone_daily.csv, {len(app_rows)} → iphone_apps.csv{RESET}")


if __name__ == "__main__":
    main()

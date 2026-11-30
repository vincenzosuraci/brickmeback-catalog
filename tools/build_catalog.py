#!/usr/bin/env python3
"""Build the BrickMeBack offline catalog from the Rebrickable CSV downloads.

Usage:
    python tools/build_catalog.py --csv-dir ./rebrickable_csv --out catalog.sqlite

Download the CSV files from https://rebrickable.com/downloads/ (the .csv.gz files
are fine as they are) into --csv-dir. Required files:
    colors, parts, sets, themes, inventories, inventory_parts,
    inventory_minifigs, inventory_sets, elements, part_relationships

The output is a SQLite database (plus a gzipped copy, catalog.sqlite.gz) that the
app downloads or imports. It contains official sets only: Rebrickable MOCs are
not in sets.csv and are never included (MOC content needs the designer's permission).

Data source: Rebrickable (https://rebrickable.com) - please keep the attribution.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import io
import shutil
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

REQUIRED = [
    "colors", "parts", "sets", "themes", "inventories", "inventory_parts",
    "inventory_minifigs", "inventory_sets", "elements", "part_relationships",
]

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE colors (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, rgb TEXT NOT NULL, is_trans INTEGER NOT NULL);
CREATE TABLE parts (part_num TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE sets (
    set_num TEXT PRIMARY KEY, name TEXT NOT NULL, year INTEGER, theme TEXT,
    num_parts INTEGER, img_url TEXT);
CREATE TABLE set_parts (
    set_num TEXT NOT NULL, part_num TEXT NOT NULL, color_id INTEGER NOT NULL,
    quantity INTEGER NOT NULL, is_spare INTEGER NOT NULL,
    PRIMARY KEY (set_num, part_num, color_id, is_spare)) WITHOUT ROWID;
CREATE TABLE elements (element_id TEXT PRIMARY KEY, part_num TEXT NOT NULL, color_id INTEGER NOT NULL);
-- alias -> canonical Rebrickable part_num (design ids, molds, alternates)
CREATE TABLE part_alias (alias TEXT NOT NULL, part_num TEXT NOT NULL, kind TEXT NOT NULL,
    PRIMARY KEY (alias, part_num, kind)) WITHOUT ROWID;
"""

INDEXES = """
CREATE INDEX idx_set_parts_part ON set_parts (part_num, color_id);
CREATE INDEX idx_elements_part ON elements (part_num, color_id);
CREATE INDEX idx_sets_name ON sets (name);
CREATE INDEX idx_part_alias_part ON part_alias (part_num);
"""


def open_csv(csv_dir: Path, name: str):
    for candidate in (csv_dir / f"{name}.csv", csv_dir / f"{name}.csv.gz"):
        if candidate.exists():
            if candidate.suffix == ".gz":
                return io.TextIOWrapper(gzip.open(candidate), encoding="utf-8", newline="")
            return open(candidate, encoding="utf-8", newline="")
    raise FileNotFoundError(f"{name}.csv(.gz) not found in {csv_dir}")


def rows(csv_dir: Path, name: str):
    with open_csv(csv_dir, name) as fh:
        yield from csv.DictReader(fh)


def theme_names(csv_dir: Path) -> dict[str, str]:
    themes = {r["id"]: (r["name"], r.get("parent_id") or "") for r in rows(csv_dir, "themes")}
    out = {}
    for tid, (name, parent) in themes.items():
        # "City > Police" style label, at most two levels
        out[tid] = f"{themes[parent][0]} > {name}" if parent in themes else name
    return out


def build(csv_dir: Path, out: Path) -> dict[str, int]:
    missing = [n for n in REQUIRED
               if not (csv_dir / f"{n}.csv").exists() and not (csv_dir / f"{n}.csv.gz").exists()]
    if missing:
        raise SystemExit(f"Missing CSV files in {csv_dir}: {', '.join(missing)}")

    if out.exists():
        out.unlink()
    db = sqlite3.connect(out)
    db.executescript(SCHEMA)

    db.executemany(
        "INSERT INTO colors VALUES (?,?,?,?)",
        ((int(r["id"]), r["name"], r["rgb"], 1 if r["is_trans"].strip().lower() in ("t", "true", "1") else 0)
         for r in rows(csv_dir, "colors")))

    db.executemany("INSERT INTO parts VALUES (?,?)",
                   ((r["part_num"], r["name"]) for r in rows(csv_dir, "parts")))

    themes = theme_names(csv_dir)
    db.executemany(
        "INSERT INTO sets VALUES (?,?,?,?,?,?)",
        ((r["set_num"], r["name"], int(r["year"] or 0), themes.get(r["theme_id"], ""),
          int(r["num_parts"] or 0), r.get("img_url") or None)
         for r in rows(csv_dir, "sets")))
    set_nums = {r[0] for r in db.execute("SELECT set_num FROM sets")}

    # Latest inventory version for every set and minifig.
    latest: dict[str, tuple[int, str]] = {}
    for r in rows(csv_dir, "inventories"):
        version, owner = int(r["version"]), r["set_num"]
        if owner not in latest or version > latest[owner][0]:
            latest[owner] = (version, r["id"])
    inv_owner = {inv_id: owner for owner, (_, inv_id) in latest.items()}

    # Direct parts per inventory owner (set or minifig): {owner: {(part,color,spare): qty}}
    direct: dict[str, dict[tuple[str, int, int], int]] = defaultdict(lambda: defaultdict(int))
    for r in rows(csv_dir, "inventory_parts"):
        owner = inv_owner.get(r["inventory_id"])
        if owner is None:
            continue
        spare = 1 if r["is_spare"].strip().lower() in ("t", "true", "1") else 0
        direct[owner][(r["part_num"], int(r["color_id"]), spare)] += int(r["quantity"])

    minifigs: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for r in rows(csv_dir, "inventory_minifigs"):
        owner = inv_owner.get(r["inventory_id"])
        if owner is not None:
            minifigs[owner].append((r["fig_num"], int(r["quantity"])))

    subsets: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for r in rows(csv_dir, "inventory_sets"):
        owner = inv_owner.get(r["inventory_id"])
        if owner is not None:
            subsets[owner].append((r["set_num"], int(r["quantity"])))

    def expand(owner: str, mult: int, acc: dict, depth: int = 0) -> None:
        if depth > 3:  # guard against pathological cycles
            return
        for key, qty in direct.get(owner, {}).items():
            acc[key] += qty * mult
        for fig, qty in minifigs.get(owner, []):
            expand(fig, mult * qty, acc, depth + 1)
        for sub, qty in subsets.get(owner, []):
            expand(sub, mult * qty, acc, depth + 1)

    n_set_parts = 0
    batch = []
    for set_num in set_nums:
        acc: dict[tuple[str, int, int], int] = defaultdict(int)
        expand(set_num, 1, acc)
        for (part, color, spare), qty in acc.items():
            batch.append((set_num, part, color, qty, spare))
        if len(batch) > 50_000:
            db.executemany("INSERT INTO set_parts VALUES (?,?,?,?,?)", batch)
            n_set_parts += len(batch)
            batch.clear()
    db.executemany("INSERT INTO set_parts VALUES (?,?,?,?,?)", batch)
    n_set_parts += len(batch)

    known_parts = {r[0] for r in db.execute("SELECT part_num FROM parts")}
    db.executemany(
        "INSERT OR IGNORE INTO elements VALUES (?,?,?)",
        ((r["element_id"], r["part_num"], int(r["color_id"]))
         for r in rows(csv_dir, "elements") if r["part_num"] in known_parts))

    aliases: set[tuple[str, str, str]] = set()
    for r in rows(csv_dir, "elements"):
        design = (r.get("design_id") or "").strip()
        if design and r["part_num"] in known_parts and design != r["part_num"]:
            aliases.add((design, r["part_num"], "design"))
    for r in rows(csv_dir, "part_relationships"):
        kind = {"M": "mold", "A": "alternate"}.get(r["rel_type"])
        child, parent = r["child_part_num"], r["parent_part_num"]
        if kind and child in known_parts and parent in known_parts:
            aliases.add((child, parent, kind))
            aliases.add((parent, child, kind))
    db.executemany("INSERT OR IGNORE INTO part_alias VALUES (?,?,?)", aliases)

    db.executescript(INDEXES)
    db.executemany("INSERT INTO meta VALUES (?,?)", [
        ("built_at", dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")),
        ("source", "Rebrickable (https://rebrickable.com)"),
        ("schema_version", "1"),
    ])
    db.commit()
    db.execute("VACUUM")
    stats = {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
             for t in ("colors", "parts", "sets", "set_parts", "elements", "part_alias")}
    db.close()

    with open(out, "rb") as src, gzip.open(out.with_suffix(out.suffix + ".gz"), "wb", 9) as dst:
        shutil.copyfileobj(src, dst)
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv-dir", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("catalog.sqlite"))
    args = ap.parse_args(argv)
    stats = build(args.csv_dir, args.out)
    for k, v in stats.items():
        print(f"{k:12} {v:>10,}")
    print(f"written {args.out} and {args.out}.gz")
    return 0


if __name__ == "__main__":
    sys.exit(main())

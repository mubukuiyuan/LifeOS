"""Remove index rows whose original and archive files are both gone.

Only database rows are touched. Photos on disk are never deleted.
"""
import argparse
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from photo_analysis import group_trips
from photo_library import ARCHIVE_LAYOUT, CLASSIFIER_VERSION, PhotoLibrary

ROOT = Path(__file__).resolve().parent


def empty_dirs(root):
    removed = 0
    for path in sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if path.is_dir():
            try:
                path.rmdir()
                removed += 1
            except OSError:
                pass
    return removed


def main():
    parser = argparse.ArgumentParser(description="Remove LifeOS index rows with no original and no archive file")
    parser.add_argument("--index", default=str(ROOT / "received" / ".lifeos" / "index.sqlite3"))
    parser.add_argument("--output", default=str(ROOT / "received"))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    index = Path(args.index)
    output = Path(args.output)
    library = PhotoLibrary(index, output)
    with library.connect() as db:
        rows = db.execute("""
            SELECT p.digest, p.name, s.backup, ar.path, ar.filed_as
            FROM photos p
            LEFT JOIN photo_storage s ON s.digest = p.digest
            LEFT JOIN photo_archive ar ON ar.digest = p.digest
        """).fetchall()

    orphans = []
    repairs = []
    for row in rows:
        original = output / (row["backup"] or row["name"])
        archive = output / row["path"] if row["path"] else None
        archive_ok = bool(archive and archive.is_file())
        if not original.is_file() and not archive_ok:
            orphans.append(row)
        elif original.is_file() and row["filed_as"] == ARCHIVE_LAYOUT and not archive_ok:
            repairs.append(row)

    print(f"index {index}")
    print(f"rows {len(rows)}; orphan rows {len(orphans)}; archive repairs {len(repairs)}")
    for row in orphans[:10]:
        print("  drop", row["name"])
    for row in repairs[:10]:
        print("  repair", row["name"], "->", row["path"])
    if not args.apply:
        print("dry-run only; add --apply to write changes")
        return

    backup_dir = ROOT.parent / f"_backup_{datetime.now():%Y%m%d_%H%M%S}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / "index-before-cleanup.sqlite3"
    shutil.copy2(index, backup)
    print("backup", backup)

    if orphans:
        with library.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            for row in orphans:
                digest = row["digest"]
                for table in ("photo_sources", "photo_reviews", "photo_analysis", "photo_storage", "photo_archive", "photos"):
                    db.execute(f"DELETE FROM {table} WHERE digest = ?", (digest,))
        print("dropped", len(orphans))

    repaired = 0
    failed = 0
    for row in repairs:
        target = output / row["path"]
        try:
            if not target.resolve().is_relative_to(output.resolve()):
                raise OSError("archive path escapes output")
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                shutil.copy2(output / (row["backup"] or row["name"]), target)
            with library.connect() as db, db:
                db.execute("UPDATE photo_archive SET filed_as = ?, classification_version = ? WHERE digest = ?",
                           (ARCHIVE_LAYOUT, CLASSIFIER_VERSION, row["digest"]))
            repaired += 1
        except OSError as exc:
            failed += 1
            print("  repair failed", row["name"], exc)
    print("repaired", repaired, "failed", failed)

    library.store_trips(group_trips(library.trip_inputs()))
    print("removed empty dirs", empty_dirs(output / "分类相册") + empty_dirs(output / "原始备份"))

    with sqlite3.connect(index) as db:
        try:
            db.execute("VACUUM")
        except sqlite3.OperationalError as exc:
            print("vacuum skipped", exc)


if __name__ == "__main__":
    main()

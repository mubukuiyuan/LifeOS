"""Reclassify photos that were archived with an older classifier version.

Usage:
    python reclassify.py --limit 3          # dry run on a few photos
    python reclassify.py --apply            # rewrite decisions and move archive copies
    python reclassify.py --apply --limit 20 # small batch

Originals under 原始备份 are never modified. Only the index and the
分类相册 copies are rewritten. Run with the receiver stopped.
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import photo_analysis  # noqa: F401  (adds the bundled runtime to sys.path)
from archive_agent import ArchiveAgent, apply_content_evidence, archive_copy, prune_old_archive_folders
from local_archive_model import LocalVision, installed
from photo_library import CLASSIFIER_VERSION, PhotoLibrary, archive_topic, verify_retirement


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write decisions and move archive copies")
    parser.add_argument("--limit", type=int, default=0, help="only process the first N pending photos")
    parser.add_argument("--raw", action="store_true", help="compare raw model topics without screenshot/burst preference")
    parser.add_argument("--index", default=str(ROOT / "received" / ".lifeos" / "index.sqlite3"))
    parser.add_argument("--output", default=str(ROOT / "received"))
    args = parser.parse_args()

    library = PhotoLibrary(Path(args.index), Path(args.output))
    all_pending = library.archive_pending()
    with library.connect() as db:
        total_rows = db.execute("SELECT COUNT(*) FROM photo_archive").fetchone()[0]
    pending = all_pending[:args.limit] if args.limit else all_pending
    print(f"classifier version {CLASSIFIER_VERSION}; pending {len(pending)}; apply={args.apply}", flush=True)
    if not pending:
        return

    if not installed():
        print("local vision model is not installed", file=sys.stderr)
        return 1

    today = date.today().isoformat()
    moved = []
    missing = []
    kept = []
    failures = []
    with LocalVision() as vision:
        agent = ArchiveAgent(vision, library)
        for position, row in enumerate(pending, 1):
            digest = row["digest"]
            current = library.get(digest)
            if current is None:
                missing.append((row["name"], "index row missing"))
                continue
            source = library.original_path(current)
            if not source.is_file():
                missing.append((current["name"], str(source)))
                continue
            try:
                if not library.verify(current):
                    missing.append((current["name"], "checksum mismatch"))
                    continue
                cached = json.loads(current["agent_decision"]) if current["agent_decision"] else None
                confirmed = bool(cached and cached.get("topicConfirmed"))
                old_album = (cached or {}).get("album") or ""
                old_topic = archive_topic(current["agent_topic"] or "", old_album)
                if confirmed:
                    decision = {**cached, "classifierVersion": CLASSIFIER_VERSION}
                    kept.append(current["name"])
                else:
                    model = agent.classify(current)
                    model_topic = model["topic"] if args.raw else library.prefer_topic(
                        current, model["topic"], old_topic, min_votes=1, trusted_only=False)
                    decision = {**model, "topic": model_topic,
                                "asset": "review", "reason": "",
                                "classifierVersion": CLASSIFIER_VERSION}
                    decision = apply_content_evidence(decision, current["ocr_text"])
                    decision = verify_retirement(decision, current["ocr_text"], today)
                topic, album = library.file_group(current, decision, current["ocr_text"])
                before = f"{current['agent_topic'] or '-'}/{old_album or '-'}"
                decision = {**decision, "topic": topic, "album": album}
                print(f"[{position}/{len(pending)}] {current['name'][:42]} | {before} -> {topic}/{album or '-'}"
                      + (" (manual)" if confirmed else ""), flush=True)
                if not args.apply:
                    continue
                # Copy first: if the index write fails afterwards the photo stays
                # visible under its old layout instead of pointing at nothing.
                relative = archive_copy(library, current, decision)
                library.save_archive_decision(digest, decision)
                library.save_archive_path(digest, relative)
                prune_old_archive_folders(library, current, relative)
                moved.append(current["name"])
            except Exception as exc:  # keep going so one bad photo does not block the batch
                failures.append((current["name"], f"{type(exc).__name__}: {exc}"))
                print(f"[{position}/{len(pending)}] FAILED {current['name'][:42]}: {exc}", flush=True)

    print("\n=== 结果 ===", flush=True)
    print(f"处理: {len(moved)}  保留人工分类: {len(kept)}  缺失原件: {len(missing)}  失败: {len(failures)}", flush=True)
    print(f"未进入队列（原件缺失或不可见）: {max(0, total_rows - len(all_pending))}", flush=True)
    if missing:
        print("缺失原件:", flush=True)
        for name, reason in missing[:30]:
            print(f"  {name} | {reason}", flush=True)
    if failures:
        print("失败:", flush=True)
        for name, reason in failures[:30]:
            print(f"  {name} | {reason}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

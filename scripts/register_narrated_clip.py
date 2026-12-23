"""Register a narrated export as a project clip titled "<source title> (Narrated)".

The export pipeline writes the narrated file to output/exports; this adds it to
the project's clip list (DB row + copy under output/clips) so it shows up in the
desktop app next to the raw clips.

Usage:
  python scripts/register_narrated_clip.py <project_id> <source_clip_index> <export_mp4>
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path

from backend.core.path_utils import get_data_directory, get_project_directory

SUFFIX = " (Narrated)"


def _safe(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]+', "-", name).strip(" .")[:120] or "clip"


def register(project_id: str, clip_index: str, export: Path) -> Path | None:
    if not export.is_file():
        raise FileNotFoundError(f"export not found: {export}")
    db_path = get_data_directory() / "autoclip.db"
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    rows = db.execute("select * from clips where project_id=?", (project_id,)).fetchall()
    src = None
    for row in rows:
        if str(json.loads(row["clip_metadata"] or "{}").get("id")) == str(clip_index):
            src = row
            break
    if src is None:
        raise SystemExit(f"project {project_id} has no clip with index {clip_index}")
    title = (src["title"] + SUFFIX)[:255]
    if db.execute("select 1 from clips where project_id=? and title=?", (project_id, title)).fetchone():
        print(f"already registered: {title}")
        return None

    clips_dir = get_project_directory(project_id) / "output" / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    dest = clips_dir / f"{clip_index}_narrated_{_safe(title)}.mp4"
    shutil.copy2(export, dest)

    meta = json.loads(src["clip_metadata"] or "{}")
    meta.update({"narrated": True, "narrated_export": str(export)})
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
    db.execute(
        "insert into clips (title, description, status, start_time, end_time, duration, score,"
        " recommendation_reason, video_path, thumbnail_path, processing_step, tags, clip_metadata,"
        " project_id, id, created_at, updated_at) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (title, src["title"], "COMPLETED", src["start_time"], src["end_time"], src["duration"],
         src["score"], src["recommendation_reason"], str(dest), None, src["processing_step"],
         src["tags"], json.dumps(meta, ensure_ascii=False), project_id, str(uuid.uuid4()), now, now))
    db.commit()
    db.close()
    print(f"registered {title!r} -> {dest}")
    return dest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project_id")
    parser.add_argument("clip_index", help="source clip index from clip metadata (e.g. 3)")
    parser.add_argument("export", type=Path, help="narrated mp4 from output/exports")
    args = parser.parse_args()
    register(args.project_id, args.clip_index, args.export)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

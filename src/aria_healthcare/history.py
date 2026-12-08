"""Inspect a local task's administrative revision history without changing it."""
from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3

from .pubmed import canonical, digest
from .service import parse_json, record_id


def task_history(workspace, task_id):
    task_id = record_id(task_id)
    database = Path(workspace).expanduser().resolve() / "research.sqlite3"
    if database.is_symlink() or not database.is_file():
        raise ValueError("Workspace database unavailable")
    query = """
        SELECT kind, id, body FROM records
        WHERE (kind = 'task' AND id = ?)
           OR (kind = 'task_revision' AND id >= ? AND id < ?)
        ORDER BY kind, length(id), id
    """
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(query, (task_id, task_id + ":", task_id + ";"))
        current = next(rows, None)
        if current is None or current[0] != "task":
            raise ValueError("Task unavailable in this workspace")
        revisions = []
        previous = tail = None
        for ordinal, (_, key, body) in enumerate(rows, 1):
            try:
                revision = parse_json(body)
                snapshot = revision["snapshot"]
                if (
                    key != f"{task_id}:{ordinal}"
                    or revision["task_id"] != task_id
                    or type(snapshot["revision"]) is not int
                    or snapshot["revision"] != ordinal
                    or revision["previous_digest"] != previous
                    or digest(snapshot) != revision["digest"]
                ):
                    raise ValueError("Task revision chain is inconsistent")
                revisions.append({
                    "revision": ordinal,
                    "stage": snapshot["stage"],
                    "updated_at": snapshot["updated_at"],
                    "digest": revision["digest"],
                    "previous_digest": previous,
                })
                previous, tail = revision["digest"], body
            except (TypeError, KeyError, ValueError) as exc:
                raise ValueError("Task revision chain is inconsistent") from exc
        if tail != current[2]:
            raise ValueError("Current task does not match its latest stored revision")
    return {"task_id": task_id, "revision_count": len(revisions), "revisions": revisions}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--task-id", required=True)
    args = parser.parse_args(argv)
    try:
        result = task_history(args.workspace, args.task_id)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(canonical(result))


if __name__ == "__main__":
    main()

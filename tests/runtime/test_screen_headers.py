"""Snapshot headers kept per file identity for `screen.py refresh` staleness (`screen.store.SnapshotHeaders`)."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import runtime_test_home  # noqa: F401  Isolate all runtime writes from the real home.
from screen import publish, store, tasks
from storage import paths as runtime_paths
from storage import screen_changes
from storage.files import atomic_write_json


class SnapshotHeaderTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="af-screen-headers-")
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name) / "project"
        self.project.mkdir()
        runtime_paths.resolve(self.project, create=True)
        self.location = store.locate(self.project)
        screen_changes.take(self.location.runtime_root)

    def full_reads(self, name: str):
        """Count `store.read` calls on one snapshot file while the patch is active."""
        calls = []
        original = store.read

        def counted(path):
            if Path(path).name == name:
                calls.append(path)
            return original(path)
        return calls, mock.patch.object(store, "read", side_effect=counted)

    def test_a_kept_header_equals_the_full_read_until_the_file_changes(self):
        path = self.location.path("tasks")
        fresh = store.timestamp(datetime.now(timezone.utc) + timedelta(minutes=5))
        atomic_write_json(path, {"kind": "tasks", "schemaVersion": 1, "revision": 3, "freshUntil": fresh,
                                 "features": ["a"], "briefs": [{"id": "x" * 100}]})
        with mock.patch.object(store, "RACY_NS", 0):
            first = store.SnapshotHeaders(self.location)
            header = first.read(path)
            self.assertEqual(header, {"kind": "tasks", "schemaVersion": 1, "revision": 3, "freshUntil": fresh,
                                      "features": ["a"]})
            first.save()
            calls, patch = self.full_reads("tasks.json")
            with patch:
                self.assertEqual(store.SnapshotHeaders(self.location).read(path), header)
            self.assertEqual(calls, [], "an unchanged snapshot is not parsed again")
            atomic_write_json(path, {"kind": "tasks", "schemaVersion": 1, "revision": 4, "freshUntil": None})
            changed = store.SnapshotHeaders(self.location)
            self.assertEqual(changed.read(path)["revision"], 4, "a rewritten snapshot is read again")
            changed.save()
            path.unlink()
            self.assertIsNone(store.SnapshotHeaders(self.location).read(path))
            path.write_text("{broken", encoding="utf-8")
            self.assertIsNone(store.SnapshotHeaders(self.location).read(path), "an unreadable snapshot reads as None")

    def test_a_file_changed_just_before_its_read_is_not_kept(self):
        path = self.location.path("catalog")
        atomic_write_json(path, {"kind": "catalog", "schemaVersion": 1, "revision": 1})
        headers = store.SnapshotHeaders(self.location)
        headers.read(path)
        headers.save()
        index = self.location.screen_root / store.HEADER_INDEX
        kept = json.loads(index.read_text(encoding="utf-8"))["entries"] if index.exists() else {}
        self.assertNotIn("catalog.json", kept)

    def test_refresh_decides_from_kept_headers_as_from_full_reads(self):
        """`refresh` rebuilds exactly what it rebuilt before, without parsing an unchanged task list again."""
        with mock.patch.object(store, "RACY_NS", 0):
            publish.refresh(self.project)  # Writes the missing snapshots.
            publish.refresh(self.project)  # Keeps their headers.
            calls, patch = self.full_reads("tasks.json")
            with patch, mock.patch.object(publish, "publish", return_value=[]) as rebuilt:
                publish.refresh(self.project, agents=[])
            self.assertEqual(calls, [])
            self.assertFalse(rebuilt.call_args.kwargs["include_tasks"])
            # An expired list is rebuilt, as a full read decides (`tasks-live.json` would carry a newer freshUntil).
            path = self.location.path("tasks")
            document = store.read(path)
            atomic_write_json(path, {**document, "freshUntil": "2000-01-01T00:00:00Z"})
            (self.location.screen_root / tasks.LIVE).unlink(missing_ok=True)
            self.assertTrue(tasks.stale(self.location))
            with mock.patch.object(publish, "publish", return_value=[]) as rebuilt:
                publish.refresh(self.project, agents=[])
            self.assertTrue(rebuilt.call_args.kwargs["include_tasks"])


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Read-only storage-mode documentation contract; no Core, account, journal or provider interaction."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


def source(path):
    return (ROOT / path).read_text(encoding="utf-8")


class HistoryDocumentation(unittest.TestCase):
    def test_storage_mode_matches_config_and_uploader(self):
        config = source("src/config.rs")
        guard = source("src/session/guard.rs")
        history = source("src/session/history.rs")
        self.assertIn('env::var("CLOUDROOM_API_URL").ok().filter(|v| !v.is_empty())', config)
        self.assertIn('return if env::var("CLOUDROOM_LOCAL_HISTORY").as_deref() == Ok("1")', config)
        self.assertIn("if !self.history.saves_externally() {", guard)
        self.assertIn("self.api.is_some()", history)
        setup = source("docs/setup.md")
        self.assertIn("omit `CLOUDROOM_API_URL` and explicitly set `CLOUDROOM_LOCAL_HISTORY=1`", setup)
        self.assertIn("even if the local-history flag is also set", setup)
        self.assertIn("no external history uploader starts", setup)
        readme = source("README.md")
        self.assertIn("does not connect directly to PostgreSQL", readme)
        self.assertNotIn("History is saved to PostgreSQL", readme)
        self.assertNotIn("Apply the two SQL files", readme)

    def test_ready_and_dashboard_are_local_conditions_not_remote_history_health(self):
        manager = source("src/session/mod.rs")
        catalog = source("src/session/catalog.rs")
        self.assertIn(
            "!self.is_stopping() && !self.storage.blocks() && self.recording_available()",
            manager,
        )
        self.assertIn(
            "!self.is_stopping() && storage.level != Level::Blocked && local.journal.writable()",
            catalog,
        )
        api = source("docs/api.md")
        dashboard = source("docs/dashboard.md")
        self.assertIn("storage is not blocked and the local journal is writable", api)
        self.assertIn("storage is not blocked, and the local journal is writable", dashboard)
        self.assertIn("does not contact the external history API", api)
        self.assertIn("does not contact the external history API", dashboard)
        self.assertNotIn("storage and the database are usable", api)
        self.assertNotIn("both history tables are reachable", dashboard)
        self.assertNotIn("this deployment check queries the database", dashboard)

    def test_protection_and_remote_acknowledgement_are_distinct_from_backup_proof(self):
        history = source("src/session/history.rs")
        guard = source("src/session/guard.rs")
        journal = source("src/session/outbox.rs")
        self.assertIn(".https_only(!upload_urls.local_fixture())", history)
        self.assertIn('.header("content-type", "application/gzip")', history)
        self.assertIn("let ack_failed = result.is_ok()", guard)
        self.assertIn(".acknowledge(batch.last().unwrap().sequence)", guard)
        self.assertIn("file.sync_all()?", journal)
        setup = source("docs/setup.md")
        self.assertIn("an external acknowledgement is separate from local acceptance", setup)
        self.assertIn("gzip format is compression, not encryption", setup)
        self.assertIn("non-loopback backend remains plaintext HTTP, not TLS", source("README.md"))
        self.assertIn("responsible for filesystem and backup protection", setup)
        self.assertIn("External API and file-storage operators control remote storage", setup)
        self.assertIn("does not establish negotiated post-quantum algorithms", setup)
        lifecycle = source("docs/session-lifecycle.md")
        self.assertIn("External acknowledgement is separate from local durability", lifecycle)
        self.assertNotIn("A remote database outage", lifecycle)


if __name__ == "__main__":
    unittest.main()

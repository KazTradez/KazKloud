#!/usr/bin/env python3
"""Source-wiring contract for inert history status metadata, not a Core integration test."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


def source(path):
    return (ROOT / path).read_text(encoding="utf-8")


class HistoryStatusWiring(unittest.TestCase):
    def test_external_mode_comes_from_the_actual_history_configuration(self):
        manager = source("src/session/mod.rs")
        saving = manager.split("pub fn saving(&self) -> Value {", 1)[1].split(
            "pub async fn records", 1
        )[0]
        self.assertIn("history_status::external_history_status(", saving)
        self.assertIn("self.history.saves_externally()", saving)
        self.assertIn('"history_mode":external.mode', saving)
        self.assertIn('"external_pending_records":external.pending_records', saving)
        self.assertIn('"last_remote_upload_succeeded":external.last_remote_upload_succeeded', saving)

    def test_uploader_result_is_unknown_until_call_and_separate_from_ack(self):
        state = source("src/session/state.rs")
        guard = source("src/session/guard.rs")
        self.assertIn("last_upload_result: None", state)
        observed = guard.index("let result = manager.history.upload(&batch).await;")
        reported = guard.index("local.last_upload_result = Some(result.is_ok());")
        acknowledged = guard.index(".acknowledge(batch.last().unwrap().sequence)")
        self.assertLess(observed, reported)
        self.assertLess(reported, acknowledged)

    def test_legacy_fields_retain_previous_types_and_cursor_gap(self):
        manager = source("src/session/mod.rs")
        saving = manager.split("pub fn saving(&self) -> Value {", 1)[1].split(
            "pub async fn records", 1
        )[0]
        self.assertIn("let pending_records = local.journal.last() - local.journal.saved();", saving)
        self.assertIn('"locally_recorded_through":local.journal.last()', saving)
        self.assertIn('"externally_saved_through":local.journal.saved()', saving)
        self.assertIn('"pending_records":pending_records', saving)
        self.assertIn('"last_upload_succeeded":local.last_upload_result.unwrap_or(false)', saving)

    def test_boundary_terms_remain_explicit_in_public_contract(self):
        docs = source("docs/api.md")
        for text in (
            "mode is then unknown",
            "`null` in local-only mode",
            "whose acknowledgement was not persisted",
            "before any external upload attempt in this process",
            "Neither proves an independent backup",
            "not interpret local-only history as an upload failure",
        ):
            self.assertIn(text, docs)


if __name__ == "__main__":
    unittest.main()

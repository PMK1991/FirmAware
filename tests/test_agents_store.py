"""Unit tests for the 6-table SQLite WorkflowStore."""

from __future__ import annotations

import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from firmaware.agents.contracts import (
    CheckerAssessment,
    MLAssessment,
    OrchestratorResult,
    PolicyAssessment,
    RAGAssessment,
    StepTrace,
)
from firmaware.agents.store import (
    _SCHEMA_SQL,
    AzureSQLStore,
    SQLiteStore,
    _pack_entra_token,
    _parse_azuresql_uri,
    store_from_uri,
)


def _sample_result(
    run_id: str = "run-abc123",
    deployment_id: str = "UPC_00055",
    verdict: str = "recommend_caution",
) -> OrchestratorResult:
    ml = MLAssessment(
        deployment_id=deployment_id,
        site_id="SITE_028",
        vendor_name="Moxa",
        device_type="EdgeAI-Node",
        site_criticality="HIGH",
        prediction="GO",
        risk_band="MEDIUM",
        probability=0.3759,
        threshold=0.50,
        model_run="2026-07-21T20:11:30Z",
        unseen_categories={"vendor_name": "Moxa"},
        active_flags=["high_criticality_site"],
        context_block="Vendor: Moxa\nMax CVSS: 5.5\nActive Risk Flags: high_criticality_site",
    )
    policy = PolicyAssessment(deployment_id, "HIGH", [], False, False, [])
    rag = RAGAssessment(
        deployment_id=deployment_id,
        verdict="insufficient_evidence",
        reasons=["no Moxa evidence in the corpus"],
        matched_chunks=0,
        distinct_docs=0,
        mean_score=None,
        grounded_flags=[],
        queries_run=["q"],
        refinement_hops=0,
        evidence_hits=[],
        all_routes={"evidence": []},
    )
    checker = CheckerAssessment(
        deployment_id=deployment_id,
        ml_trusted=False,
        ml_trust_reasons=["ML saw unseen vendor_name='Moxa'"],
        rag_trusted=False,
        rag_trust_reasons=["no Moxa evidence in the corpus"],
        agree=None,
        agreement_reason="No comparison possible",
        independent_corroboration=False,
    )
    return OrchestratorResult(
        run_id=run_id,
        deployment_id=deployment_id,
        prompt_version="deadbeef1234",
        index_version="local",
        verdict=verdict,  # type: ignore[arg-type]
        verdict_reasons=["ML untrusted", "RAG untrusted"],
        ml=ml,
        policy=policy,
        rag=rag,
        checker=checker,
        traces=[StepTrace("ml_specialist", "ok", 12)],
    )


class SQLiteStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "workflow.db"
        self.store = SQLiteStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_recipient_upsert_is_idempotent_and_validates_role(self) -> None:
        r1 = self.store.upsert_recipient("SITE_028", "security_lead", "sec1@example.com")
        r2 = self.store.upsert_recipient("SITE_028", "security_lead", "sec2@example.com")
        self.assertEqual(r1.recipient_id, r2.recipient_id)
        self.assertEqual(r2.email, "sec2@example.com")

        self.store.upsert_recipient("SITE_028", "site_manager", "mgr@example.com")
        listed = self.store.get_recipients("SITE_028")
        self.assertEqual([r.role for r in listed], ["security_lead", "site_manager"])

        with self.assertRaises(ValueError):
            self.store.upsert_recipient("SITE_028", "intern", "x@example.com")  # type: ignore[arg-type]

    def test_agent_run_and_append_only_status_history(self) -> None:
        res = _sample_result()
        self.store.record_agent_run(res)
        saved = self.store.get_agent_run(res.run_id)
        self.assertIsNotNone(saved)
        self.assertEqual(saved["verdict"], "recommend_caution")
        self.assertIsNone(saved["agree"])

        self.store.write_deployment_status("UPC_00055", "HUMAN_APPROVAL_NEEDED", ml_score=0.3759, run_id=res.run_id)
        self.store.write_deployment_status("UPC_00055", "APPROVED", ml_score=0.3759, run_id=res.run_id)

        history = self.store.get_status_history("UPC_00055")
        self.assertEqual(len(history), 2)
        self.assertEqual([row["status"] for row in history], ["HUMAN_APPROVAL_NEEDED", "APPROVED"])
        self.assertEqual([row["is_latest"] for row in history], [0, 1])

        latest = self.store.get_latest_status("UPC_00055")
        self.assertIsNotNone(latest)
        self.assertEqual(latest["status"], "APPROVED")

    def test_record_decision_updates_request_and_appends_status(self) -> None:
        res = _sample_result()
        self.store.record_agent_run(res)
        rec = self.store.upsert_recipient("SITE_028", "security_lead", "sec@example.com")
        self.store.write_deployment_status("UPC_00055", "HUMAN_APPROVAL_NEEDED", 0.3759, res.run_id)
        req_id, _ = self.store.create_approval_request(
            deployment_id="UPC_00055",
            run_id=res.run_id,
            recipient_id=rec.recipient_id,
            status="waiting",
            briefing_subject="Review UPC_00055",
            briefing_body="Body",
            briefing_sent_at="2026-12-25T10:00:00Z",
        )

        decision_id, _ = self.store.record_decision(
            req_id, decision="rejected", actor_id="alice@contoso.com", notes="Wait for vendor notes"
        )
        self.assertGreater(decision_id, 0)

        reqs = self.store.list_approval_requests(deployment_id="UPC_00055")
        self.assertEqual(reqs[0]["status"], "rejected")
        self.assertIsNotNone(reqs[0]["decided_at"])

        latest = self.store.get_latest_status("UPC_00055")
        self.assertEqual(latest["status"], "REJECTED")
        self.assertEqual(len(self.store.get_status_history("UPC_00055")), 2)

        with self.assertRaises(ValueError):
            self.store.record_decision(99999, "approved", "alice@contoso.com")

    def test_record_outcome_enforces_vocabulary_and_appends(self) -> None:
        oid1 = self.store.record_outcome(
            "UPC_00055", "ROLLBACK", "ops@contoso.com", time_to_failure_hours=2.5, rollback_required=True
        )
        oid2 = self.store.record_outcome("UPC_00055", "SUCCESS", "ops@contoso.com", notes="After patch")
        self.assertNotEqual(oid1, oid2)
        outcomes = self.store.get_outcomes("UPC_00055")
        self.assertEqual([o["actual_outcome"] for o in outcomes], ["ROLLBACK", "SUCCESS"])

        with self.assertRaises(ValueError):
            self.store.record_outcome("UPC_00055", "ROLLBACK_REQUIRED", "ops@contoso.com")

    def test_store_from_uri_schemes(self) -> None:
        mem = store_from_uri("sqlite:///:memory:")
        self.assertIsInstance(mem, SQLiteStore)
        mem.upsert_recipient("SITE_001", "security_lead", "sec@example.com")
        self.assertEqual(len(mem.get_recipients("SITE_001")), 1)
        mem.close()

        with mock.patch.object(AzureSQLStore, "ensure_schema"):
            az = store_from_uri("azuresql://srv.database.windows.net/firmaware")
            self.assertIsInstance(az, AzureSQLStore)
            self.assertEqual(az.server, "srv.database.windows.net")
            self.assertEqual(az.database, "firmaware")

        with self.assertRaises(ValueError):
            store_from_uri("azuresql://sa:secret@srv.database.windows.net/firmaware")
        with self.assertRaises(ValueError):
            store_from_uri("postgres://localhost/db")


class AzureSQLStoreTests(unittest.TestCase):
    def test_uri_parser_and_entra_token_struct_packing(self) -> None:
        self.assertEqual(
            _parse_azuresql_uri("azuresql://sql-dev.database.windows.net/firmaware-workflow"),
            ("sql-dev.database.windows.net", "firmaware-workflow"),
        )
        with self.assertRaises(ValueError):
            _parse_azuresql_uri("azuresql://user:pass@sql-dev.database.windows.net/db")
        with self.assertRaises(ValueError):
            _parse_azuresql_uri("azuresql://sql-dev.database.windows.net/")

        packed = _pack_entra_token("eyJ-test-token")
        length = struct.unpack("<I", packed[:4])[0]
        self.assertEqual(length, len("eyJ-test-token".encode("utf-16-le")))
        self.assertEqual(packed[4:].decode("utf-16-le"), "eyJ-test-token")

    def test_azure_sql_store_six_table_roundtrip_via_injected_connection(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.executescript(_SCHEMA_SQL)
        try:
            store = AzureSQLStore(
                server="sql-dev.database.windows.net",
                database="firmaware-workflow",
                connect_fn=lambda: conn,
                ensure_schema=False,
            )
            r1 = store.upsert_recipient("SITE_028", "security_lead", "sec1@contoso.com")
            r2 = store.upsert_recipient("SITE_028", "security_lead", "sec2@contoso.com")
            self.assertEqual(r1.recipient_id, r2.recipient_id)
            self.assertEqual(store.get_recipients("SITE_028")[0].email, "sec2@contoso.com")

            res = _sample_result()
            store.record_agent_run(res)
            self.assertEqual(store.get_agent_run(res.run_id)["verdict"], "recommend_caution")
            self.assertEqual(store.latest_agent_run("UPC_00055")["run_id"], res.run_id)

            store.write_deployment_status("UPC_00055", "HUMAN_APPROVAL_NEEDED", 0.3759, res.run_id)
            req_id, _ = store.create_approval_request(
                "UPC_00055",
                res.run_id,
                r2.recipient_id,
                "waiting",
                briefing_subject="Review UPC_00055",
                briefing_body="Body",
                briefing_sent_at="2026-12-25T10:00:00Z",
            )
            self.assertTrue(store.has_approval_request("UPC_00055", res.run_id, r2.recipient_id))
            self.assertEqual(store.count_dispatches_for_deployment("UPC_00055"), 1)
            self.assertEqual(len(store.list_approval_requests(deployment_id="UPC_00055")), 1)

            dec_id, _ = store.record_decision(req_id, "approved", "operator@contoso.com", "Verified")
            self.assertGreater(dec_id, 0)
            history = store.get_status_history("UPC_00055")
            self.assertEqual([h["status"] for h in history], ["HUMAN_APPROVAL_NEEDED", "APPROVED"])
            self.assertEqual([h["is_latest"] for h in history], [0, 1])

            oid = store.record_outcome("UPC_00055", "SUCCESS", "ops@contoso.com", notes="Clean")
            self.assertGreater(oid, 0)
            self.assertEqual(store.get_outcomes("UPC_00055")[0]["actual_outcome"], "SUCCESS")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

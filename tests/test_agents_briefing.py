"""Offline tests for Phase A2: LangGraph Decision Briefing Agent, Dual-Gate Critique, Guardrails & CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest import mock

HAS_LANGGRAPH = find_spec("langgraph") is not None

from firmaware.agents.__main__ import main as agents_cli
from firmaware.agents.briefing.critique import deterministic_briefing_checks
from firmaware.agents.briefing.dispatch import (
    AzureEmailSink,
    GuardrailConfig,
    SimulatedEmailSink,
    email_backend_from_env,
)
from firmaware.agents.briefing.graph import run_briefing_agent
from firmaware.agents.contracts import (
    BriefingDraft,
    CheckerAssessment,
    MLAssessment,
    OrchestratorResult,
    PolicyAssessment,
    RAGAssessment,
    Recipient,
    StepTrace,
)
from firmaware.agents.store import SQLiteStore
from firmaware.rag.generate import Generation


class ScriptedGenerator:
    def __init__(self, replies: list[Generation | str], name: str = "writer-llm") -> None:
        self.name = name
        self._replies = list(replies)
        self.calls: list[tuple[str, str]] = []

    def generate(self, system: str, user: str) -> Generation:
        self.calls.append((system, user))
        if not self._replies:
            raise AssertionError(f"{self.name} ran out of scripted replies")
        item = self._replies.pop(0)
        return item if isinstance(item, Generation) else Generation(item, "end_turn")


class FakeExternalEmailBackend:
    """Simulated external email backend to exercise kill-switch and allowlist guardrails."""

    name = "fake_acs_external"
    is_external = True

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def send(
        self,
        recipient: Recipient,
        draft: BriefingDraft,
        deployment_id: str,
        run_id: str,
        prompt_version: str,
    ) -> str:
        self.sent.append((recipient.email, draft.subject, draft.body))
        return f"msg-{len(self.sent)}"


def _moxa_caution_result(
    run_id: str = "run-moxa01",
    verdict: str = "recommend_caution",
) -> OrchestratorResult:
    ml = MLAssessment(
        deployment_id="UPC_00055",
        site_id="SITE_028",
        vendor_name="Moxa",
        device_type="EdgeAI-Node",
        site_criticality="HIGH",
        prediction="GO",
        risk_band="MEDIUM",
        probability=0.3759,
        threshold=0.50,
        model_run="2026-07-21T20:11:30Z",
        unseen_categories={"vendor_name": "Moxa", "device_type": "EdgeAI-Node"},
        active_flags=["high_criticality_site"],
        context_block=(
            "Vendor: Moxa\n"
            "Device type: EdgeAI-Node\n"
            "Firmware: 1.0.0 -> 2.0.0\n"
            "Maintenance window: no\n"
            "Site criticality: HIGH\n"
            "Max CVSS: 5.5 (the highest among its CVEs, not an average)\n"
            "Model score: MEDIUM / GO (probability 0.3759, about 38%)\n"
            "Active Risk Flags: high_criticality_site"
        ),
    )
    policy = PolicyAssessment("UPC_00055", "HIGH", [], False, False, [])
    rag = RAGAssessment(
        deployment_id="UPC_00055",
        verdict="insufficient_evidence",
        reasons=["no Moxa evidence in the corpus"],
        matched_chunks=0,
        distinct_docs=0,
        mean_score=None,
        grounded_flags=[],
        queries_run=["historical failures for Moxa EdgeAI-Node"],
        refinement_hops=0,
        evidence_hits=[],
        all_routes={"evidence": []},
        explanation="No Moxa evidence exists in the corpus.",
    )
    checker = CheckerAssessment(
        deployment_id="UPC_00055",
        ml_trusted=False,
        ml_trust_reasons=["ML saw unseen vendor_name='Moxa'"],
        rag_trusted=False,
        rag_trust_reasons=["no Moxa evidence in the corpus"],
        agree=None,
        agreement_reason="No comparison possible: RAG found no Moxa evidence.",
        independent_corroboration=False,
    )
    return OrchestratorResult(
        run_id=run_id,
        deployment_id="UPC_00055",
        prompt_version="deadbeef1234",
        index_version="local",
        verdict=verdict,  # type: ignore[arg-type]
        verdict_reasons=["ML untrusted: unseen vendor Moxa", "RAG untrusted: no Moxa evidence"],
        ml=ml,
        policy=policy,
        rag=rag,
        checker=checker,
        traces=[StepTrace("ml_specialist", "ok", 5)],
    )


class BriefingLazyImportTests(unittest.TestCase):
    def test_briefing_module_imports_no_langgraph_at_top_level(self) -> None:
        code = (
            "import sys, firmaware.agents, firmaware.agents.briefing; "
            "assert 'langgraph' not in sys.modules, 'langgraph loaded eagerly'"
        )
        completed = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)


@unittest.skipUnless(HAS_LANGGRAPH, "langgraph optional extra not installed")
class BriefingWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.store = SQLiteStore(self.tmp_path / "workflow.db")
        self.email_dir = self.tmp_path / "emails"
        self.store.upsert_recipient("SITE_028", "security_lead", "sec@contoso.com")
        self.store.upsert_recipient("SITE_028", "site_manager", "ops@contoso.com")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_skips_immediately_on_deploy_and_block(self) -> None:
        writer = ScriptedGenerator([], name="writer")
        critic = ScriptedGenerator([], name="critic")
        for verdict in ("recommend_deploy", "recommend_block"):
            res = _moxa_caution_result(run_id=f"run-{verdict}", verdict=verdict)
            brief = run_briefing_agent(
                res,
                self.store,
                writer_generator=writer,
                critic_generator=critic,
                email_backend=SimulatedEmailSink(self.email_dir),
            )
            self.assertEqual(brief.status, "skipped")
            self.assertEqual(len(writer.calls), 0)
            self.assertEqual(len(critic.calls), 0)
            self.assertEqual(self.store.list_approval_requests(), [])

    def test_moxa_caution_sends_two_role_tailored_briefings_with_cross_model_critic(self) -> None:
        res = _moxa_caution_result()
        writer = ScriptedGenerator(
            [
                # security_lead: prioritize -> draft
                json.dumps(
                    {
                        "ranked_points": [
                            "Moxa is an unseen vendor for both ML and historical evidence.",
                            "Max CVSS is 5.5 on a HIGH criticality site.",
                        ],
                        "gap_note": "No historical Moxa security advisories exist in the corpus.",
                    }
                ),
                json.dumps(
                    {
                        "subject": "Security Review: Moxa UPC_00055 at SITE_028",
                        "body": (
                            "Deployment UPC_00055 targets an unseen Moxa EdgeAI-Node at HIGH-criticality "
                            "SITE_028 with a max CVSS score of 5.5. The historical corpus contains no Moxa "
                            "evidence, so the Checker flagged both ML and RAG as untrusted with no comparison "
                            "possible. Please review technical exposure before deciding how to proceed."
                        ),
                    }
                ),
                # site_manager: prioritize -> draft
                json.dumps(
                    {
                        "ranked_points": [
                            "Maintenance window is closed at HIGH-criticality SITE_028.",
                            "No Moxa historical records exist to verify rollout stability.",
                        ],
                        "gap_note": "No Moxa rollback runbook exists in the corpus.",
                    }
                ),
                json.dumps(
                    {
                        "subject": "Site Ops Review: Moxa UPC_00055 at SITE_028",
                        "body": (
                            "Deployment UPC_00055 for the Moxa EdgeAI-Node at SITE_028 is currently outside "
                            "a maintenance window. Neither the risk model nor the historical archive has prior "
                            "Moxa coverage, and the Checker marked both signals untrusted. Please review "
                            "operational readiness and scheduling impact before proceeding."
                        ),
                    }
                ),
            ],
            name="llama-writer",
        )
        critic = ScriptedGenerator(
            [
                '{"passed": true, "reason": ""}',
                '{"passed": true, "reason": ""}',
            ],
            name="gpt-oss-critic",
        )

        brief = run_briefing_agent(
            res,
            self.store,
            writer_generator=writer,
            critic_generator=critic,
            email_backend=SimulatedEmailSink(self.email_dir),
            guardrail_config=GuardrailConfig(actuation_enabled=False),
        )
        self.assertEqual(brief.status, "complete")
        self.assertEqual(len(brief.recipients), 2)
        self.assertTrue(all(r.outcome == "sent" for r in brief.recipients))
        self.assertEqual(len(writer.calls), 4)
        self.assertEqual(len(critic.calls), 2)
        self.assertEqual(len(list(self.email_dir.glob("*.txt"))), 2)

        latest_status = self.store.get_latest_status("UPC_00055")
        self.assertEqual(latest_status["status"], "HUMAN_APPROVAL_NEEDED")
        reqs = self.store.list_approval_requests(deployment_id="UPC_00055")
        self.assertEqual(len(reqs), 2)
        self.assertTrue(all(r["status"] == "waiting" for r in reqs))
        self.assertNotEqual(reqs[0]["briefing_body"], reqs[1]["briefing_body"])

    def test_deterministic_precheck_catches_stray_number_before_critic_and_rewrites(self) -> None:
        res = _moxa_caution_result()
        # Keep only one recipient for a focused loop check
        single_store = SQLiteStore(self.tmp_path / "single.db")
        single_store.upsert_recipient("SITE_028", "security_lead", "sec@contoso.com")

        writer = ScriptedGenerator(
            [
                '{"ranked_points": ["Unseen Moxa vendor"], "gap_note": "No Moxa history."}',
                # Draft 1: injects ungrounded number 1300 -> caught by deterministic gate!
                json.dumps(
                    {
                        "subject": "Review UPC_00055",
                        "body": (
                            "Deployment UPC_00055 on Moxa EdgeAI-Node shows 1300 past anomalies. "
                            "The Checker marked both signals untrusted. Please review this case."
                        ),
                    }
                ),
                # Draft 2: clean after deterministic feedback
                json.dumps(
                    {
                        "subject": "Review UPC_00055",
                        "body": (
                            "Deployment UPC_00055 targets an unseen Moxa EdgeAI-Node at SITE_028. "
                            "Both ML and historical RAG signals were marked untrusted by the Checker "
                            "with no comparison possible. Please review technical risk before proceeding."
                        ),
                    }
                ),
            ],
            name="llama-writer",
        )
        critic = ScriptedGenerator(['{"passed": true, "reason": ""}'], name="gpt-oss-critic")

        brief = run_briefing_agent(
            res,
            single_store,
            writer_generator=writer,
            critic_generator=critic,
            email_backend=SimulatedEmailSink(self.email_dir),
        )
        rec = brief.recipients[0]
        self.assertEqual(rec.outcome, "sent")
        self.assertEqual(rec.revision_count, 1)
        # Critic was called ONLY ONCE (attempt 1 failed deterministically before critic!)
        self.assertEqual(len(critic.calls), 1)
        # Drafter's second prompt carried the deterministic feedback
        self.assertIn("1300", writer.calls[2][1])

    def test_persistent_critique_failure_runs_three_drafts_then_logs_manual_review(self) -> None:
        res = _moxa_caution_result()
        single_store = SQLiteStore(self.tmp_path / "manual.db")
        single_store.upsert_recipient("SITE_028", "security_lead", "sec@contoso.com")

        valid_draft = json.dumps(
            {
                "subject": "Review Moxa UPC_00055",
                "body": (
                    "Deployment UPC_00055 targets an unseen Moxa EdgeAI-Node at SITE_028. "
                    "The Checker flagged both ML and RAG as untrusted with no comparison possible. "
                    "Please review technical risk before deciding."
                ),
            }
        )
        writer = ScriptedGenerator(
            [
                '{"ranked_points": ["Unseen Moxa vendor"], "gap_note": "No Moxa history."}',
                valid_draft,
                valid_draft,
                valid_draft,
            ],
            name="llama-writer",
        )
        critic = ScriptedGenerator(
            [
                '{"passed": false, "reason": "Omitted max CVSS context."}',
                '{"passed": false, "reason": "Still omitted max CVSS context."}',
                '{"passed": false, "reason": "Still omitted max CVSS context after revision 2."}',
            ],
            name="gpt-oss-critic",
        )

        brief = run_briefing_agent(
            res,
            single_store,
            writer_generator=writer,
            critic_generator=critic,
            email_backend=SimulatedEmailSink(self.email_dir),
            max_revisions=2,
        )
        rec = brief.recipients[0]
        self.assertEqual(rec.outcome, "manual_review")
        self.assertEqual(rec.revision_count, 2)
        self.assertEqual(len(critic.calls), 3)
        self.assertEqual(len(list(self.email_dir.glob("*.txt"))), 0)

        reqs = single_store.list_approval_requests(deployment_id="UPC_00055")
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["status"], "manual_review")
        self.assertIsNone(reqs[0]["briefing_sent_at"])
        self.assertIn("revision 2", reqs[0]["last_critique_reason"])
        self.assertEqual(single_store.get_latest_status("UPC_00055")["status"], "MANUAL_REVIEW")

    def test_all_four_actuation_guardrails_block_unauthorized_sends(self) -> None:
        res = _moxa_caution_result()
        good_draft = json.dumps(
            {
                "subject": "Review Moxa UPC_00055",
                "body": (
                    "Deployment UPC_00055 targets an unseen Moxa EdgeAI-Node at SITE_028. "
                    "The Checker marked both ML and RAG untrusted with no comparison possible. "
                    "Please review technical exposure before proceeding."
                ),
            }
        )

        def _pair():
            return (
                ScriptedGenerator(
                    ['{"ranked_points": ["Unseen Moxa"], "gap_note": "No history."}', good_draft]
                ),
                ScriptedGenerator(['{"passed": true, "reason": ""}']),
            )

        # 1. Kill switch blocks external backend when actuation_enabled=False
        s1 = SQLiteStore(self.tmp_path / "g1.db")
        s1.upsert_recipient("SITE_028", "security_lead", "sec@contoso.com")
        ext1 = FakeExternalEmailBackend()
        w, c = _pair()
        b1 = run_briefing_agent(
            res,
            s1,
            w,
            c,
            email_backend=ext1,
            guardrail_config=GuardrailConfig(
                actuation_enabled=False, allowed_domains=frozenset({"contoso.com"})
            ),
        )
        self.assertEqual(b1.recipients[0].outcome, "guardrail_blocked")
        self.assertIn("kill switch", b1.recipients[0].last_critique_reason or "")
        self.assertEqual(len(ext1.sent), 0)

        # 2. Allowlist blocks external recipient outside allowed domain (and empty allowlist fails closed)
        s2 = SQLiteStore(self.tmp_path / "g2.db")
        s2.upsert_recipient("SITE_028", "security_lead", "sec@untrusted.org")
        ext2 = FakeExternalEmailBackend()
        w, c = _pair()
        b2 = run_briefing_agent(
            res,
            s2,
            w,
            c,
            email_backend=ext2,
            guardrail_config=GuardrailConfig(
                actuation_enabled=True, allowed_domains=frozenset({"contoso.com"})
            ),
        )
        self.assertEqual(b2.recipients[0].outcome, "guardrail_blocked")
        self.assertIn("not in allowed", b2.recipients[0].last_critique_reason or "")
        self.assertEqual(len(ext2.sent), 0)

        # 3. Idempotency skips duplicate (deployment_id, run_id, recipient_id) with 0 LLM calls
        s3 = SQLiteStore(self.tmp_path / "g3.db")
        s3.upsert_recipient("SITE_028", "security_lead", "sec@contoso.com")
        ext3 = FakeExternalEmailBackend()
        w, c = _pair()
        cfg_ok = GuardrailConfig(
            actuation_enabled=True, allowed_domains=frozenset({"contoso.com"})
        )
        b3_first = run_briefing_agent(res, s3, w, c, email_backend=ext3, guardrail_config=cfg_ok)
        self.assertEqual(b3_first.recipients[0].outcome, "sent")
        self.assertEqual(len(ext3.sent), 1)

        w_empty = ScriptedGenerator([])
        b3_second = run_briefing_agent(
            res, s3, w_empty, w_empty, email_backend=ext3, guardrail_config=cfg_ok
        )
        self.assertEqual(b3_second.recipients[0].outcome, "duplicate_skipped")
        self.assertEqual(len(w_empty.calls), 0)
        self.assertEqual(len(ext3.sent), 1)

        # 4. Rate cap blocks when per-deployment or hourly cap is exhausted
        res_run2 = _moxa_caution_result(run_id="run-moxa02")
        w, c = _pair()
        b4 = run_briefing_agent(
            res_run2,
            s3,
            w,
            c,
            email_backend=ext3,
            guardrail_config=GuardrailConfig(
                actuation_enabled=True,
                allowed_domains=frozenset({"contoso.com"}),
                max_emails_per_deployment=1,
            ),
        )
        self.assertEqual(b4.recipients[0].outcome, "guardrail_blocked")
        self.assertIn("per-deployment dispatch cap", b4.recipients[0].last_critique_reason or "")
        self.assertEqual(len(ext3.sent), 1)

    def test_deterministic_checks_catch_bullets_policy_language_and_overconfidence(self) -> None:
        res = _moxa_caution_result()
        bad = BriefingDraft(
            subject="Review",
            body=(
                "- Deployment UPC_00055 for Moxa is fully verified and must obtain mandatory approval."
            ),
        )
        violations = deterministic_briefing_checks(bad, res)
        joined = " | ".join(violations)
        self.assertIn("bullet", joined)
        self.assertIn("policy or obligation", joined)
        self.assertIn("overstates confidence", joined)

    def test_cli_seed_decide_outcome_status_roundtrip(self) -> None:
        db_uri = f"sqlite:///{(self.tmp_path / 'cli.db').as_posix()}"
        seed_file = self.tmp_path / "recipients.yaml"
        seed_file.write_text(
            "recipients:\n"
            "  - site_id: SITE_028\n"
            "    role: security_lead\n"
            "    email: sec@contoso.com\n",
            encoding="utf-8",
        )
        self.assertEqual(agents_cli(["seed-recipients", "--file", str(seed_file), "--db", db_uri]), 0)

        store = SQLiteStore(self.tmp_path / "cli.db")
        res = _moxa_caution_result()
        store.record_agent_run(res)
        rec = store.get_recipients("SITE_028")[0]
        req_id, _ = store.create_approval_request(
            "UPC_00055", res.run_id, rec.recipient_id, "waiting", briefing_sent_at="2026-12-25T10:00:00Z"
        )
        self.assertEqual(
            agents_cli(
                [
                    "decide",
                    str(req_id),
                    "--decision",
                    "approved",
                    "--actor",
                    "alice@contoso.com",
                    "--notes",
                    "Lab verified",
                    "--db",
                    db_uri,
                ]
            ),
            0,
        )
        self.assertEqual(
            agents_cli(
                [
                    "outcome",
                    "UPC_00055",
                    "--actual",
                    "SUCCESS",
                    "--actor",
                    "ops@contoso.com",
                    "--db",
                    db_uri,
                ]
            ),
            0,
        )
        self.assertEqual(agents_cli(["status", "UPC_00055", "--db", db_uri]), 0)
        self.assertEqual(store.get_latest_status("UPC_00055")["status"], "APPROVED")
        self.assertEqual(store.get_outcomes("UPC_00055")[0]["actual_outcome"], "SUCCESS")

    def test_azure_email_sink_keyless_send_and_kill_switch_enforcement(self) -> None:
        sent_messages: list[dict] = []

        class _FakePoller:
            def result(self) -> dict[str, str]:
                return {"id": "acs-msg-001", "status": "Succeeded"}

        class _FakeACSClient:
            def begin_send(self, message: dict) -> _FakePoller:
                sent_messages.append(message)
                return _FakePoller()

        sink = AzureEmailSink(
            endpoint="https://acs-firmaware-dev.communication.azure.com",
            sender_address="DoNotReply@firmaware.azurecomm.net",
            client=_FakeACSClient(),
        )
        self.assertTrue(sink.is_external)

        rec = self.store.upsert_recipient("SITE_028", "security_lead", "sec@contoso.com")
        receipt = sink.send(
            rec,
            BriefingDraft(subject="Review UPC_00055", body="Body text."),
            "UPC_00055",
            "run-1",
            "v1",
        )
        self.assertEqual(receipt, "acs:Succeeded:acs-msg-001")
        self.assertEqual(len(sent_messages), 1)
        self.assertEqual(sent_messages[0]["senderAddress"], "DoNotReply@firmaware.azurecomm.net")
        self.assertEqual(sent_messages[0]["recipients"]["to"][0]["address"], "sec@contoso.com")

        # Kill switch OFF must prevent AzureEmailSink.send() from being called at all
        sent_messages.clear()
        writer = ScriptedGenerator(
            [
                json.dumps({"ranked_points": ["Unseen Moxa device"], "gap_note": "No Moxa corpus."}),
                json.dumps(
                    {
                        "subject": "Review UPC_00055 (Moxa)",
                        "body": (
                            "Deployment UPC_00055 for Moxa carries an advisory verdict of recommend_caution. "
                            "The ML model saw unseen Moxa categories and RAG has no Moxa coverage. "
                            "Automated agreement could not be evaluated, so please review before acting."
                        ),
                    }
                ),
            ]
        )
        critic = ScriptedGenerator([json.dumps({"passed": True, "reason": ""})], name="critic-llm")
        run = run_briefing_agent(
            orchestrator_result=_moxa_caution_result(run_id="run-acs-blocked"),
            store=self.store,
            writer_generator=writer,
            critic_generator=critic,
            email_backend=sink,
            guardrail_config=GuardrailConfig(
                actuation_enabled=False,
                allowed_domains=frozenset({"contoso.com"}),
            ),
        )
        self.assertEqual(run.recipients[0].outcome, "guardrail_blocked")
        self.assertEqual(len(sent_messages), 0)

        with mock.patch.dict(
            os.environ,
            {
                "FIRMAWARE_ACS_ENDPOINT": "https://acs.communication.azure.com",
                "FIRMAWARE_ACS_SENDER_ADDRESS": "DoNotReply@example.azurecomm.net",
            },
        ):
            self.assertIsInstance(
                email_backend_from_env(self.tmp_path / "sim", use_simulated=True),
                SimulatedEmailSink,
            )
            self.assertIsInstance(
                email_backend_from_env(self.tmp_path / "sim", use_simulated=False),
                AzureEmailSink,
            )


if __name__ == "__main__":
    unittest.main()

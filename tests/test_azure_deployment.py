from __future__ import annotations

import re
import unittest
from pathlib import Path

import pandas as pd
import yaml

from firmaware.schema import validate

ROOT = Path(__file__).resolve().parents[1]
AZURE_INFRA = ROOT / "infra" / "azure"
AZURE_DEPLOY = ROOT / "deploy" / "azure"


def _read(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


class AzureIdentityTests(unittest.TestCase):
    """The RBAC posture must be auditable from the code alone."""

    def test_scores_role_can_read_write_and_append_but_not_delete(self) -> None:
        identity = _read("infra", "azure", "modules", "identity", "main.tf")
        block = identity.split('resource "azurerm_role_definition" "scores_appender"')[1]
        block = block.split("assignable_scopes")[0]

        prefix = "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/"
        self.assertIn(f"{prefix}read", block)
        self.assertIn(f"{prefix}write", block)
        self.assertIn(f"{prefix}add/action", block)
        # The omission is the control. Scores are evidence: superseded, never
        # removed, and not by the identity that produced them either.
        self.assertNotIn(f"{prefix}delete", block)

    def test_scores_uses_the_appender_role_not_blob_contributor(self) -> None:
        identity = _read("infra", "azure", "modules", "identity", "main.tf")
        for name in ("workspace_scores_appender", "cicd_scores_appender"):
            block = identity.split(f'resource "azurerm_role_assignment" "{name}"')[
                1
            ].split("resource ")[0]
            self.assertIn("azurerm_role_definition.scores_appender", block)
            self.assertNotIn("Storage Blob Data Contributor", block)

    def test_cicd_can_write_scores_so_the_immutability_assertion_is_real(self) -> None:
        """The batch smoke test asserts an overwrite of a published score object
        is refused. Under a read-only grant that refusal would come from RBAC,
        not from the immutability policy, and the test would pass without ever
        exercising the guarantee it claims to prove. CI therefore holds the
        appender role -- enough to have succeeded, so the refusal means something
        -- and still cannot delete."""
        identity = _read("infra", "azure", "modules", "identity", "main.tf")
        block = identity.split(
            'resource "azurerm_role_assignment" "cicd_scores_appender"'
        )[1].split("resource ")[0]
        self.assertIn('var.container_ids["scores"]', block)
        self.assertIn("data.azurerm_user_assigned_identity.cicd.principal_id", block)

        smoke = _read("deploy", "azure", "batch_smoke_test.sh")
        # Every data-plane call authenticates as the identity, never by key:
        # shared_access_key_enabled is false, so a key path would fail outright.
        invocations = [
            line
            for line in smoke.splitlines()
            if "az storage " in line and not line.lstrip().startswith("#")
        ]
        self.assertEqual(len(invocations), smoke.count("--auth-mode login"))
        self.assertNotIn("--auth-mode key", smoke)

    def test_cicd_can_stage_local_inputs_on_the_workspace_account(self) -> None:
        """`az ml batch-endpoint invoke --input <local file>` and a job spec's
        `code:` directory are both uploaded by the CLI to the workspace's default
        datastore before the service ever sees them, so the caller needs
        data-plane write on the workspace storage account. Control-plane
        Contributor does not provide it."""
        identity = _read("infra", "azure", "modules", "identity", "main.tf")
        block = identity.split(
            'resource "azurerm_role_assignment" "cicd_workspace_storage_contributor"'
        )[1].split("resource ")[0]
        self.assertIn("var.workspace_storage_account_id", block)
        self.assertIn('"Storage Blob Data Contributor"', block)

        # The grant lands on the workspace's scratch account, never the lake --
        # that separation is what keeps it clear of the append-only containers.
        storage_scoped = [
            name
            for name in re.findall(
                r'resource "azurerm_role_assignment" "(cicd_\w+)"', identity
            )
            if "storage" in name or "scores" in name or "state" in name
        ]
        self.assertEqual(
            sorted(storage_scoped),
            [
                "cicd_scores_appender",
                "cicd_state_contributor",
                "cicd_workspace_storage_contributor",
            ],
        )

        run_batch = _read("deploy", "azure", "run_batch_scoring.sh")
        self.assertIn("workspaceblobstore", run_batch)

    def test_runtime_identities_pull_images_but_cannot_push(self) -> None:
        identity = _read("infra", "azure", "modules", "identity", "main.tf")
        for name in ("workspace_acr_pull", "endpoint_acr_pull"):
            block = identity.split(f'resource "azurerm_role_assignment" "{name}"')[
                1
            ].split("resource ")[0]
            self.assertIn('role_definition_name = "AcrPull"', block)
            # Nothing that runs a job may change what a later job executes.
            self.assertNotIn("AcrPush", block)

    def test_privileged_roles_are_scoped_to_a_resource_group(self) -> None:
        identity = _read("infra", "azure", "modules", "identity", "main.tf")
        for name in ("cicd_rg_contributor", "cicd_rg_user_access_admin"):
            block = identity.split(f'resource "azurerm_role_assignment" "{name}"')[
                1
            ].split("resource ")[0]
            self.assertIn("scope                = var.resource_group_id", block)
        # Owner is never assigned, and no assignment targets a subscription.
        self.assertNotIn('role_definition_name = "Owner"', identity)
        self.assertNotIn("scope                = var.subscription_id", identity)

    def test_only_environment_subjects_are_federated(self) -> None:
        """A branch credential alongside the environment one would let a job
        skip the required-reviewer gate.

        GitHub puts the environment into the OIDC subject whenever a job
        declares one, so a branch-subject credential existing alongside it is
        not a fallback: it is a second door into the same identity that opens
        on any push, without an approval.

        More than one subject is allowed, and expected: GitHub is migrating to
        an immutable subject that embeds the numeric owner and repository IDs,
        and which form a given token carries is not this repository's decision.
        What must hold is that every registered subject is scoped to an
        environment.
        """
        bootstrap = _read("infra", "azure", "bootstrap.sh")
        subjects = re.findall(r'add_federation\s+"[^"]+"\s*\\\s*\n\s*"([^"]+)"', bootstrap)
        self.assertGreaterEqual(len(subjects), 1, "no federated subject is created")
        for subject in subjects:
            with self.subTest(subject=subject):
                self.assertIn(":environment:", subject)
        self.assertNotIn("ref:refs/heads/", bootstrap)

    def test_the_immutable_subject_is_registered_too(self) -> None:
        """GitHub can present repo:owner@<id>/repo@<id>:environment:<env> while
        the customization API still reports use_immutable_subject=false. When
        the classic subject is the only one registered, Entra answers
        AADSTS700213 naming the subject it was offered but not the one it holds,
        which reads like a workflow bug rather than a missing credential."""
        bootstrap = _read("infra", "azure", "bootstrap.sh")
        subjects = re.findall(r'add_federation\s+"[^"]+"\s*\\\s*\n\s*"([^"]+)"', bootstrap)
        self.assertTrue(
            any("@${github_owner_id}" in subject for subject in subjects),
            "register the immutable subject as well as the classic one",
        )
        self.assertIn("github_repo_id=", bootstrap)

    def test_workspace_identity_holds_both_halves_on_key_vault(self) -> None:
        """Key Vault Administrator is data-plane only -- its `actions` list is
        empty -- so on an RBAC-enabled vault it cannot satisfy the control-plane
        Microsoft.KeyVault/vaults/read that workspace creation performs.

        Getting this wrong fails in a uniquely misleading way. Azure ML reports
        one missing action however many are absent, and then caches the failure
        against the workspace *name*, so the same name keeps failing for tens of
        minutes after the grants are correct while a fresh name succeeds at once.
        An operator reading that error will hunt for a permissions bug they have
        already fixed. Microsoft's documented pair is both roles, not either.
        """
        identity = _read("infra", "azure", "modules", "identity", "main.tf")
        for role, name in (
            ("Key Vault Administrator", "workspace_kv_admin"),
            ("Contributor", "workspace_kv_contributor"),
        ):
            block = identity.split(f'resource "azurerm_role_assignment" "{name}"')[1]
            block = block.split("}")[0]
            self.assertIn(f'role_definition_name = "{role}"', block)
            self.assertIn("var.key_vault_id", block)

    def test_workspace_identity_is_granted_on_every_documented_dependency(self) -> None:
        """Storage, Key Vault, ACR and Application Insights, each at the
        individual resource. The group-scope Reader is read-only and does not
        substitute: provisioning performs control-plane writes on all four."""
        identity = _read("infra", "azure", "modules", "identity", "main.tf")
        for name, scope in (
            ("workspace_kv_contributor", "var.key_vault_id"),
            ("workspace_acr_contributor", "var.container_registry_id"),
            ("workspace_system_storage_control", "var.workspace_storage_account_id"),
            ("workspace_app_insights_contributor", "var.application_insights_id"),
        ):
            block = identity.split(f'resource "azurerm_role_assignment" "{name}"')[1]
            block = block.split("}")[0]
            self.assertIn('role_definition_name = "Contributor"', block)
            self.assertIn(scope, block)

    def test_application_insights_precedes_the_workspace_that_uses_it(self) -> None:
        """It lives in foundation, not beside the workspace, because the
        workspace identity needs Contributor on it *before* the workspace is
        created. Declared in the workspace module that grant is unexpressible:
        identity would have to depend on the thing it is a prerequisite for."""
        self.assertIn(
            'resource "azurerm_application_insights" "this"',
            _read("infra", "azure", "modules", "foundation", "main.tf"),
        )
        self.assertNotIn(
            'resource "azurerm_application_insights"',
            _read("infra", "azure", "modules", "workspace", "main.tf"),
        )


class AzureStorageTests(unittest.TestCase):
    def test_shared_keys_and_public_blob_access_are_disabled(self) -> None:
        storage = _read("infra", "azure", "modules", "storage", "main.tf")
        for assignment in (
            "shared_access_key_enabled",
            "allow_nested_items_to_be_public",
        ):
            self.assertRegex(storage, rf"{assignment}\s*=\s*false")
        self.assertRegex(storage, r'min_tls_version\s*=\s*"TLS1_2"')
        self.assertRegex(storage, r"infrastructure_encryption_enabled\s*=\s*true")

    def test_scores_container_has_no_expiration_rule(self) -> None:
        """Tiering artifacts is a cost decision; expiring scores would destroy
        the audit trail the append-only role exists to protect."""
        storage = _read("infra", "azure", "modules", "storage", "main.tf")
        policy = storage.split('resource "azurerm_storage_management_policy"')[1]
        self.assertNotIn('prefix_match = ["scores', policy)

    def test_both_accounts_close_the_non_aad_paths(self) -> None:
        """shared_access_key_enabled = false removes the account key, but SFTP
        and NFS local users are a second credential model with their own
        passwords, and they default to enabled."""
        storage = _read("infra", "azure", "modules", "storage", "main.tf")
        self.assertEqual(len(re.findall(r"local_user_enabled\s*=\s*false", storage)), 2)

    def test_the_workspace_account_can_recover_a_deletion_too(self) -> None:
        """It holds AML run history: the audit trail for every training run.
        It had no blob_properties at all while the lake had 30-day retention."""
        storage = _read("infra", "azure", "modules", "storage", "main.tf")
        workspace = storage.split('resource "azurerm_storage_account" "workspace"')[1]
        workspace = workspace.split('resource "azurerm_storage_container"')[0]
        self.assertRegex(workspace, r"delete_retention_policy\s*\{\s*days\s*=\s*30")
        self.assertRegex(
            workspace, r"container_delete_retention_policy\s*\{\s*days\s*=\s*30"
        )

    def test_read_access_to_the_lake_is_logged(self) -> None:
        """The "audit" category group covers StorageWrite and StorageDelete but
        NOT StorageRead, so who read the data was the missing half."""
        storage = _read("infra", "azure", "modules", "storage", "main.tf")
        diag = storage.split('resource "azurerm_monitor_diagnostic_setting" "blob"')[1]
        for category in ("StorageRead", "StorageWrite", "StorageDelete"):
            self.assertRegex(diag, rf'category\s*=\s*"{category}"')


class AzureNetworkTests(unittest.TestCase):
    def test_every_subnet_is_associated_with_an_nsg(self) -> None:
        """snet-scoring had none while its two siblings each did. A subnet with
        no NSG still routes perfectly, so nothing surfaces the omission."""
        network = _read("infra", "azure", "modules", "network", "main.tf")
        subnets = set(re.findall(r'resource "azurerm_subnet" "(\w+)"', network))
        associated = set(
            re.findall(
                r'resource "azurerm_subnet_network_security_group_association" "(\w+)"',
                network,
            )
        )
        self.assertEqual(subnets, associated, "every subnet needs an NSG association")
        for name in subnets:
            with self.subTest(subnet=name):
                self.assertRegex(
                    network, rf'resource "azurerm_network_security_group" "{name}"'
                )


class CheckovSuppressionTests(unittest.TestCase):
    """checkov runs with soft_fail: false, so a suppression is a real decision.

    Every skip has to carry a reason, and the reason has to say something. A
    bare `#checkov:skip=CKV_x` silently converts a blocking control into no
    control at all, and reads in a diff exactly like the fix.
    """

    TERRAFORM = sorted((ROOT / "infra" / "azure").rglob("*.tf"))

    def test_every_suppression_explains_itself(self) -> None:
        found = 0
        for path in self.TERRAFORM:
            for line in path.read_text(encoding="utf-8").splitlines():
                if "checkov:skip=" not in line:
                    continue
                found += 1
                rule = line.split("checkov:skip=", 1)[1].strip()
                with self.subTest(file=path.name, rule=rule[:40]):
                    self.assertIn(":", rule, "a skip must be CKV_ID:reason")
                    check_id, _, reason = rule.partition(":")
                    self.assertRegex(check_id, r"^CKV2?_[A-Z]+_\d+$")
                    self.assertGreater(
                        len(reason.strip()),
                        40,
                        "state why the control does not apply, not that it does not",
                    )
        self.assertGreater(found, 0, "the suppressions moved; this test is now blind")

    def test_suppressions_are_scoped_to_resources_not_the_whole_scan(self) -> None:
        """A config-file skip list applies everywhere, including to resources
        added later that nobody assessed. Inline skips cannot spread."""
        for name in (".checkov.yaml", ".checkov.yml", "infra/azure/.checkov.yaml"):
            self.assertFalse(
                (ROOT / name).exists(),
                f"{name} would suppress globally; keep skips on the resource",
            )
        workflow = _read(".github", "workflows", "azure-ci.yaml")
        checkov = workflow.split("name: Checkov")[1].split("- name:")[0]
        self.assertIn("soft_fail: false", checkov)
        self.assertNotIn("skip_check", checkov)

    def test_checkov_does_not_write_the_report_gitleaks_needs(self) -> None:
        """The checkov action runs as root and writes results.sarif into the
        workspace. Gitleaks, later in the same job, then cannot overwrite it:
        it reports no leaks and dies on 'permission denied', which reads
        exactly like a leak was found."""
        workflow = _read(".github", "workflows", "azure-ci.yaml")
        checkov = workflow.split("name: Checkov")[1].split("- name:")[0]
        self.assertIn("output_format: cli", checkov)
        self.assertNotIn("output_format: cli,sarif", checkov)
        self.assertNotIn("output_file_path", checkov)
        self.assertNotIn(
            "codeql-action/upload-sarif", workflow, "then the SARIF would be needed"
        )

    def test_tfsec_is_pinned_and_authenticated(self) -> None:
        """Left at its default the action resolves "latest" through an
        unauthenticated GitHub API call on every run. That fails outright when
        the runner's shared IP is rate limited -- a red security job caused by
        nothing in the repository -- and it floats the scanner version, so the
        same Terraform can pass one day and fail the next."""
        workflow = _read(".github", "workflows", "azure-ci.yaml")
        tfsec = workflow.split("name: tfsec")[1].split("- name:")[0]
        self.assertIn("soft_fail: false", tfsec)
        self.assertIn("github_token: ${{ secrets.GITHUB_TOKEN }}", tfsec)
        self.assertRegex(tfsec, r"version: v\d+\.\d+\.\d+")
        self.assertNotIn("version: latest", tfsec)


class TrivySuppressionTests(unittest.TestCase):
    """Trivy blocks on HIGH and CRITICAL because dev runs a Basic registry,
    where ACR quarantine is unavailable. Suppressions are the hole in that, so
    they have to be visible, argued, and confined to the one pin that forces
    them."""

    IGNOREFILE = ROOT / ".trivyignore"

    def _entries(self) -> list[str]:
        return [
            line.strip()
            for line in self.IGNOREFILE.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]

    def test_trivy_still_blocks(self) -> None:
        workflow = _read(".github", "workflows", "azure-ci.yaml")
        trivy = workflow.split("name: Trivy")[1]
        self.assertIn('exit-code: "1"', trivy)
        self.assertIn("severity: HIGH,CRITICAL", trivy)
        self.assertIn("trivyignores: .trivyignore", trivy)
        self.assertNotIn("skip-", trivy, "suppress in the ignore file, with a reason")

    def test_every_entry_is_a_cve_or_advisory_id(self) -> None:
        entries = self._entries()
        self.assertGreater(entries, [], "the ignore file emptied; this test is blind")
        for entry in entries:
            with self.subTest(entry=entry):
                self.assertRegex(entry, r"^(CVE-\d{4}-\d+|GHSA(-[a-z0-9]{4}){3})$")

    def test_the_justifications_are_written_down(self) -> None:
        """A bare ID list is indistinguishable from a list nobody read."""
        text = self.IGNOREFILE.read_text(encoding="utf-8")
        comments = [ln for ln in text.splitlines() if ln.strip().startswith("#")]
        self.assertGreater(len(comments), len(self._entries()))
        for phrase in ("mlflow==2.22.5", "tracking server", "pyarrow<20"):
            self.assertIn(phrase, text, "the reachability argument has been lost")

    def test_suppressions_do_not_outlive_the_pin_that_forces_them(self) -> None:
        """Every entry exists because MLflow cannot move while Azure ML serves
        the MLflow 2 REST surface. If either pin is ever lifted, the file has to
        be re-argued from scratch rather than carried forward."""
        pyproject = _read("pyproject.toml")
        self.assertIn('"mlflow==2.22.5"', pyproject)
        self.assertNotRegex(pyproject, r'"mlflow==3\.')
        self.assertIn('"azureml-mlflow==1.62.0.post5"', pyproject)

    def test_no_floor_is_declared_for_a_capped_dependency(self) -> None:
        """cryptography is suppressed rather than raised because azureml-mlflow
        declares cryptography<49.0.0 and both fixes are 49 and 50. A floor here
        makes the set unsolvable, so the image stops building instead of
        starting to fail the scan."""
        pyproject = _read("pyproject.toml")
        self.assertNotIn('"cryptography>=', pyproject)


class RuntimeImageTests(unittest.TestCase):
    def test_the_base_image_build_toolchain_is_removed(self) -> None:
        """The venv is built without --system-site-packages and is first on
        PATH, so /usr/local's setuptools is unreachable code that still carries
        CVEs through its vendored jaraco.context and wheel."""
        dockerfile = _read("Dockerfile")
        for target in ("site-packages/setuptools", "site-packages/pkg_resources"):
            self.assertIn(target, dockerfile)
        self.assertIn("rm -rf /usr/local/lib/python3.11/site-packages", dockerfile)

    def test_pip_stays_in_the_venv_for_the_batch_driver(self) -> None:
        """pip was removed once, to clear the last two trivy findings: it
        vendors msgpack and setuptools and ships bom.cdx.json describing them,
        which trivy reads as installed packages. That broke batch scoring --
        AML's driver runs `python -m pip` while initialising and exits 42
        before the scoring script is called. The serving stage does not, so
        every pre-deployment check passed. The findings are suppressed in
        .trivyignore instead, where the argument is written down."""
        dockerfile = _read("Dockerfile")
        self.assertNotIn("rm -rf /opt/venv/lib/python3.11/site-packages/pip", dockerfile)
        self.assertNotIn("/opt/venv/bin/pip", dockerfile)

        # The suppressions only hold while pip is the reason they exist.
        trivyignore = _read(".trivyignore")
        self.assertIn("GHSA-6v7p-g79w-8964", trivyignore)
        self.assertIn("CVE-2025-47273", trivyignore)
        self.assertIn("amlbi_main.py", trivyignore)

    def test_transitive_security_floors_are_declared(self) -> None:
        """msgpack arrives under the Azure SDKs, whose range was open enough for
        the resolver to pick a version with a fixed HIGH."""
        pyproject = _read("pyproject.toml")
        azure = pyproject.split("azure = [")[1].split("]")[0]
        self.assertIn('"msgpack>=', azure)


class AzurePolicyTests(unittest.TestCase):
    def test_six_mandatory_tags_are_required_by_policy(self) -> None:
        """The policy module requires exactly the keys of local.tags, so the two
        cannot drift: adding a tag to the map assigns a policy for it."""
        main = _read("infra", "azure", "main.tf")
        block = main.split("locals {")[1].split("\n}")[0]
        for tag in (
            "app",
            "env",
            "owner",
            "cost_center",
            "managed_by",
            "data_classification",
        ):
            self.assertRegex(block, rf"\n\s+{tag}\s*=")
        self.assertIn("required_tags     = keys(local.tags)", main)


class AzureEndpointTests(unittest.TestCase):
    def test_batch_endpoint_uses_a_system_assigned_identity(self) -> None:
        """Batch endpoints reject a user-assigned identity outright: "does not
        support creation of 'UserAssigned' resource identity. The supported types
        are 'SystemAssigned'". The online endpoint above does accept one, so the
        two deliberately differ.

        This gives nothing away. A batch endpoint is only a routing name; the
        work runs in a deployment on the training cluster under the workspace
        identity, so append-only on scores is still enforced where writes occur.
        """
        endpoints = _read("infra", "azure", "modules", "endpoints", "main.tf")
        batch = endpoints.split('resource "azapi_resource" "batch"')[1]
        identity = batch.split("identity {")[1].split("}")[0]
        self.assertIn('type = "SystemAssigned"', identity)
        self.assertNotIn("UserAssigned", identity)

        online = endpoints.split('resource "azapi_resource" "online"')[1]
        online_identity = online.split("identity {")[1].split("}")[0]
        self.assertIn('type         = "UserAssigned"', online_identity)


class AzureEnvironmentTests(unittest.TestCase):
    def test_prod_leaves_every_relaxable_control_at_its_secure_default(self) -> None:
        prod = _read("infra", "azure", "envs", "prod.tfvars")
        # Comments naming the relaxations are expected and wanted; only a real
        # assignment would be an override.
        assignments = "\n".join(
            line for line in prod.splitlines() if not line.lstrip().startswith("#")
        )
        for relaxation in (
            "network_isolation",
            "registry_sku",
            "key_vault_purge_protection",
            "scores_immutability_locked",
            "scores_retention_days",
            "storage_network_default_action",
        ):
            self.assertNotRegex(
                assignments,
                rf"(?m)^\s*{relaxation}\s*=",
                f"prod must not override {relaxation}",
            )

    def test_dev_relaxations_are_named_and_all_present_in_dev_only(self) -> None:
        dev = _read("infra", "azure", "envs", "dev.tfvars")
        self.assertIn("network_isolation = false", dev)
        self.assertIn('registry_sku = "Basic"', dev)
        self.assertIn("key_vault_purge_protection = false", dev)
        # The direct consequence of dropping private endpoints, stated rather
        # than implied: a default-deny firewall would lock dev out of its data.
        self.assertIn('storage_network_default_action = "Allow"', dev)

    def test_dev_disables_the_online_endpoint_that_cannot_scale_to_zero(self) -> None:
        dev = _read("infra", "azure", "envs", "dev.tfvars")
        self.assertIn("online_endpoint_enabled = false", dev)
        self.assertIn("monthly_budget = 40", dev)

    def test_oidc_subject_matches_the_workflow_environment(self) -> None:
        """A mismatch here fails the token exchange with an error that names
        neither file, so it is asserted rather than discovered at deploy time.

        bootstrap.sh is the only place the subject is written -- Terraform does
        not create the credential -- so its per-environment defaults are what
        must line up with the `environment:` each workflow declares.
        """
        bootstrap = _read("infra", "azure", "bootstrap.sh")
        defaults = re.findall(r'GITHUB_ENVIRONMENT:-(\w+)', bootstrap)
        self.assertEqual(defaults, ["production", "dev"], "prod branch is tested first")

        for github_environment, workflow_name in zip(
            defaults, ("azure-deploy-prod.yaml", "azure-deploy-dev.yaml")
        ):
            workflow = _read(".github", "workflows", workflow_name)
            self.assertIn(f"environment: {github_environment}", workflow)

    def test_tfvars_do_not_restate_the_federated_subject(self) -> None:
        """Two sources of truth for the subject drift, and the drift surfaces as
        an unauthorized token exchange rather than as a diff in a plan."""
        for name in ("dev.tfvars", "prod.tfvars"):
            body = _read("infra", "azure", "envs", name)
            self.assertNotRegex(body, r"(?m)^\s*github_\w+\s*=")


class AzurePipelineTests(unittest.TestCase):
    def test_pipeline_config_disables_in_training_registration(self) -> None:
        """The gate must be able to block registration.

        firmaware.train registers the model itself when register_model is true,
        which would leave a registry version behind even when the gate fails.
        """
        config = yaml.safe_load(
            (AZURE_DEPLOY / "azureml" / "config.azure.yaml").read_text(encoding="utf-8")
        )
        self.assertFalse(config["mlflow"]["register_model"])

    def test_pipeline_stops_at_the_first_failed_step(self) -> None:
        pipeline = yaml.safe_load(
            (AZURE_DEPLOY / "azureml" / "pipeline-train.yaml").read_text(
                encoding="utf-8"
            )
        )
        self.assertIs(pipeline["settings"]["continue_on_step_failure"], False)

    def test_register_runs_after_the_gate_and_consumes_its_output(self) -> None:
        pipeline = yaml.safe_load(
            (AZURE_DEPLOY / "azureml" / "pipeline-train.yaml").read_text(
                encoding="utf-8"
            )
        )
        register_inputs = pipeline["jobs"]["register"]["inputs"]
        wired = " ".join(str(value) for value in register_inputs.values())
        self.assertIn("parent.jobs.evaluate", wired)

    def test_deployments_reference_the_directory_holding_score_py(self) -> None:
        for name in ("deployment-blue", "deployment-green", "deployment-batch"):
            spec = yaml.safe_load(
                (AZURE_DEPLOY / "azureml" / f"{name}.yaml").read_text(encoding="utf-8")
            )
            code = AZURE_DEPLOY / "azureml" / spec["code_configuration"]["code"]
            script = code / spec["code_configuration"]["scoring_script"]
            self.assertTrue(script.is_file(), f"{name}: {script} does not exist")


class AzureScoringTests(unittest.TestCase):
    def test_score_returns_a_response_object_not_a_json_string(self) -> None:
        """A returned string makes Azure ML answer 200 whatever the body says,
        which would render every contract violation invisible to a caller."""
        score = (AZURE_DEPLOY / "azureml" / "score.py").read_text(encoding="utf-8")
        self.assertIn("AMLResponse", score)
        self.assertIn("422", score)

    def test_smoke_fixture_matches_the_scoring_contract(self) -> None:
        fixture = pd.read_csv(AZURE_DEPLOY / "fixtures" / "upcoming_smoke.csv")
        validate(fixture, mode="scoring")
        self.assertEqual(len(fixture), 5)
        # Exactly one out-of-corpus vendor, so the smoke test can assert that
        # unseen categories are reported rather than silently defaulted.
        self.assertEqual(int(fixture["vendor_name"].eq("Moxa").sum()), 1)


class AzureReleaseTests(unittest.TestCase):
    def test_prod_promotes_a_dev_digest_and_never_rebuilds(self) -> None:
        workflow = _read(".github", "workflows", "azure-deploy-prod.yaml")
        self.assertIn("environment: production", workflow)
        self.assertIn("az acr import", workflow)
        self.assertIn("refusing to promote a mutable tag", workflow)
        self.assertNotIn("build.sh", workflow)

    def test_prod_triggers_on_a_version_tag(self) -> None:
        """Acceptance criterion 7 is phrased in terms of tagging v0.1.0."""
        workflow = yaml.safe_load(
            _read(".github", "workflows", "azure-deploy-prod.yaml")
        )
        # PyYAML resolves a bare `on:` key to the boolean True.
        triggers = workflow.get("on", workflow.get(True))
        self.assertIn("v*", triggers["push"]["tags"])
        self.assertIn("workflow_dispatch", triggers)

    def test_prod_deploys_only_the_verified_digest(self) -> None:
        """The deploy job must never read the raw input: that would skip the
        provenance check entirely on the manual path."""
        workflow = _read(".github", "workflows", "azure-deploy-prod.yaml")
        deploy = workflow.split("\n  deploy:")[1]
        self.assertNotIn("inputs.image_digest", deploy)
        self.assertNotIn("inputs.model_version", deploy)
        self.assertIn("needs.verify-dev-provenance.outputs.image_digest", deploy)

    def test_ci_cannot_authenticate_to_azure(self) -> None:
        """A pull request from a fork must reach no cloud resource at all."""
        workflow = _read(".github", "workflows", "azure-ci.yaml")
        self.assertNotIn("id-token: write", workflow)
        self.assertNotIn("Azure/login", workflow)

    def test_deploy_targets_the_slot_carrying_least_traffic(self) -> None:
        """"Green is always the new one" is correct exactly once."""
        script = (AZURE_DEPLOY / "deploy_endpoint.sh").read_text(encoding="utf-8")
        self.assertIn("traffic", script)
        self.assertIn("blue", script)
        self.assertIn("green", script)

    def test_promotion_smoke_tests_through_the_endpoint_between_steps(self) -> None:
        script = (AZURE_DEPLOY / "promote_traffic.sh").read_text(encoding="utf-8")
        self.assertIn("for share in 10 50 100", script)
        # Empty, not unset: smoke_test.sh reads it with ${VAR-default}, so this
        # routes through the traffic map instead of probing a named slot.
        self.assertIn("FIRMAWARE_DEPLOYMENT= bash", script)
    def test_every_third_party_action_is_pinned_to_a_commit_sha(self) -> None:
        for name in (
            "azure-ci.yaml",
            "azure-deploy-dev.yaml",
            "azure-deploy-prod.yaml",
        ):
            workflow = _read(".github", "workflows", name)
            for line in workflow.splitlines():
                if "uses:" not in line:
                    continue
                reference = line.split("uses:")[1].strip().split()[0]
                if reference.startswith("./"):
                    continue
                self.assertRegex(
                    reference,
                    r"@[0-9a-f]{40}$",
                    f"{name}: {reference} is not pinned to a full commit SHA",
                )


class AzureFirstDeployTests(unittest.TestCase):
    """Nothing here is theoretical: each of these broke the first real deploy."""

    def test_backend_config_is_committed_because_ci_reads_it(self) -> None:
        # Both deploy workflows run `terraform init -backend-config=envs/*.backend.hcl`.
        # Git-ignoring that file leaves CI with no way to find its own state.
        ignore = _read(".gitignore")
        self.assertNotIn(
            "*.backend.hcl",
            ignore,
            "backend configs must be committed: the deploy workflows init from them",
        )
        bootstrap = (AZURE_INFRA / "bootstrap.sh").read_text(encoding="utf-8")
        self.assertIn("COMMIT THIS FILE", bootstrap)

    def test_deployment_specs_render_beside_the_code_they_upload(self) -> None:
        # `az ml` resolves a spec's relative `code:` against the spec's own
        # location, so rendering into /tmp would upload /tmp rather than the
        # scoring script.
        for name in ("deploy_endpoint.sh", "deploy_batch.sh"):
            script = (AZURE_DEPLOY / name).read_text(encoding="utf-8")
            self.assertIn(
                "mktemp -p deploy/azure/azureml",
                script,
                f"{name} renders the deployment spec away from its code directory",
            )

    def test_batch_release_and_rollback_share_one_implementation(self) -> None:
        """Rollback must not be the only path that can create a batch deployment.

        A batch endpoint has no traffic map, so releasing and rolling back are
        the same operation aimed at different versions. When only
        `rollback_model.sh` implemented it, an environment's first batch
        deployment could be created solely by "rolling back" to a version that
        had never been deployed, and the code an incident depends on was the
        code that had never run.
        """
        rollback = (AZURE_DEPLOY / "rollback_model.sh").read_text(encoding="utf-8")
        self.assertIn("deploy/azure/deploy_batch.sh", rollback)
        self.assertNotIn("batch-deployment create", rollback)

        workflow = _read(".github", "workflows", "azure-deploy-dev.yaml")
        self.assertIn("deploy/azure/deploy_batch.sh", workflow)

    def test_traffic_maps_never_name_a_deployment_that_may_not_exist(self) -> None:
        # On the first release only one slot exists, and the endpoint rejects a
        # traffic map naming a deployment it does not have.
        promote = (AZURE_DEPLOY / "promote_traffic.sh").read_text(encoding="utf-8")
        self.assertIn("online-deployment list", promote)
        self.assertIn("live_exists", promote)

        rollback = (AZURE_DEPLOY / "rollback_endpoint.sh").read_text(encoding="utf-8")
        self.assertIn('traffic="${target}=100"', rollback)

    def test_exact_version_is_asserted_only_at_full_traffic(self) -> None:
        # At a 90/10 split a single probe lands on the old slot most of the time,
        # and the old slot correctly serves the previous version. Asserting the
        # new version there would roll back nearly every release.
        script = (AZURE_DEPLOY / "promote_traffic.sh").read_text(encoding="utf-8")
        self.assertIn("FIRMAWARE_MODEL_VERSION=", script)
        self.assertIn('if [[ "${share}" -eq 100 ]]', script)

    def test_batch_deployment_uses_the_batch_scoring_entry_point(self) -> None:
        spec = yaml.safe_load((AZURE_DEPLOY / "azureml" / "deployment-batch.yaml").read_text())
        # Batch calls run(mini_batch) with file paths and has no HTTP status to
        # set, so it cannot share the online endpoint's score.py.
        self.assertEqual(spec["code_configuration"]["scoring_script"], "batch_score.py")
        self.assertTrue((AZURE_DEPLOY / "azureml" / "batch_score.py").is_file())

    def test_batch_deployment_declares_no_environment_variables(self) -> None:
        # The schema advertises the key and the CLI accepts it, but the service
        # discards it: a created batch deployment reads back
        # `environment_variables: {}` and the job definition in executionlogs.txt
        # carries only AML's own AML_PARAMETER_* keys. Online deployments and
        # command jobs both honour it, which is exactly why this looks safe.
        # Declaring it here would silently reintroduce model_version="unknown".
        spec = yaml.safe_load((AZURE_DEPLOY / "azureml" / "deployment-batch.yaml").read_text())
        self.assertNotIn("environment_variables", spec)

    def test_the_model_version_reaches_batch_through_the_code_snapshot(self) -> None:
        # Since environment variables cannot carry it, deploy_batch.sh writes a
        # sidecar next to the scoring script and removes it again afterwards.
        deploy = (AZURE_DEPLOY / "deploy_batch.sh").read_text(encoding="utf-8")
        self.assertIn("model_version.txt", deploy)
        self.assertIn("trap ", deploy)
        self.assertIn("model_version.txt", (AZURE_DEPLOY / "azureml" / "batch_score.py").read_text())

    def test_batch_deployment_is_always_recreated_never_reused(self) -> None:
        # `az ml batch-deployment create` is an upsert, and the deployment name
        # tracks the model version only. The image, the scoring script and the
        # environment all move independently of it, so skipping the create when
        # the name already exists silently serves stale code -- most damagingly
        # on the rollback path, where the whole point is to restore old code.
        deploy = (AZURE_DEPLOY / "deploy_batch.sh").read_text(encoding="utf-8")
        self.assertIn("az_ml batch-deployment create", deploy)
        self.assertNotIn("already exists; reusing", deploy)

    def test_the_publish_job_names_the_user_assigned_client_id(self) -> None:
        # The cluster runs a user-assigned identity, but DefaultAzureCredential
        # asks IMDS for the system-assigned one unless AZURE_CLIENT_ID names
        # another. Without this the write fails with ClientAuthenticationError,
        # which reads like a missing role assignment and is not one.
        spec = yaml.safe_load((AZURE_DEPLOY / "azureml" / "job-publish-scores.yaml").read_text())
        self.assertIn("AZURE_CLIENT_ID", spec.get("environment_variables", {}))
        run = (AZURE_DEPLOY / "run_batch_scoring.sh").read_text(encoding="utf-8")
        self.assertIn("client_id", run)

    def test_the_publish_step_reads_exactly_what_batch_writes(self) -> None:
        # The staged file is headerless -- the batch driver hardcodes
        # `--append_row_dataframe_header False` -- so nothing at runtime can
        # detect a column-order drift between the two scripts. It would surface
        # as values silently landing in the wrong columns of an immutable object.
        batch = (AZURE_DEPLOY / "azureml" / "batch_score.py").read_text(encoding="utf-8")
        step = (
            AZURE_DEPLOY / "azureml" / "components" / "steps" / "publish_scores_step.py"
        ).read_text(encoding="utf-8")

        written = re.search(r"_OUTPUT_COLUMNS = \[(.*?)\]", batch, re.DOTALL)
        self.assertIsNotNone(written, "batch_score.py no longer declares _OUTPUT_COLUMNS")
        extra = re.findall(r'"([a-z_]+)"', written.group(1))

        read = re.search(r"STAGED_COLUMNS = \[(.*?)\]", step, re.DOTALL)
        self.assertIsNotNone(read, "publish_scores_step.py no longer declares STAGED_COLUMNS")

        from firmaware.model import SCORE_COLUMNS

        self.assertIn("*SCORE_COLUMNS", read.group(1))
        self.assertEqual(
            extra,
            [*SCORE_COLUMNS, "model_version", "threshold"],
            "batch_score._OUTPUT_COLUMNS and publish_scores_step.STAGED_COLUMNS "
            "have drifted; the staged file has no header to catch it",
        )

    def test_the_publish_step_refuses_unattributable_rows(self) -> None:
        # An immutable container cannot be corrected inside its retention
        # window, so a row that cannot name the model that produced it must not
        # enter it at all.
        step = (
            AZURE_DEPLOY / "azureml" / "components" / "steps" / "publish_scores_step.py"
        ).read_text(encoding="utf-8")
        self.assertIn('version == "unknown"', step)
        self.assertIn("Refusing to write unattributable", step)

    def test_every_deployment_carries_the_policy_mandated_tags(self) -> None:
        # A Deny policy at resource-group scope rejects untagged resources, and
        # `az ml` creates deployments outside Terraform's default_tags.
        required = {"owner", "cost_center", "data_classification", "managed_by"}
        for name in ("deployment-blue.yaml", "deployment-green.yaml", "deployment-batch.yaml"):
            spec = yaml.safe_load((AZURE_DEPLOY / "azureml" / name).read_text())
            self.assertTrue(
                required.issubset(spec.get("tags", {})),
                f"{name} is missing mandatory tags: {sorted(required - set(spec.get('tags', {})))}",
            )


class AzureAssetRegistrationTests(unittest.TestCase):
    """Every component references these by name; something has to create them."""

    def test_the_environment_the_components_reference_is_registered(self) -> None:
        script = AZURE_DEPLOY / "register_assets.sh"
        self.assertTrue(script.is_file(), "nothing registers firmaware-env")
        text = script.read_text(encoding="utf-8")
        self.assertIn("az_ml environment create", text)

        for workflow in ("azure-deploy-dev.yaml", "azure-deploy-prod.yaml"):
            self.assertIn(
                "register_assets.sh",
                _read(".github", "workflows", workflow),
                f"{workflow} never registers the environment it deploys against",
            )

    def test_pipeline_data_assets_are_registered_before_training(self) -> None:
        pipeline = (AZURE_DEPLOY / "azureml" / "pipeline-train.yaml").read_text()
        registrar = (AZURE_DEPLOY / "register_assets.sh").read_text(encoding="utf-8")
        for asset in ("firmaware-deployment-events", "firmaware-config"):
            self.assertIn(f"azureml:{asset}@latest", pipeline)
            self.assertIn(asset, registrar, f"{asset} is referenced but never created")

    def test_environment_does_not_layer_conda_on_a_conda_free_image(self) -> None:
        # The runtime image is python:3.11-slim. A conda_file cannot build on it,
        # so the Azure packages belong in the image instead.
        spec = yaml.safe_load((AZURE_DEPLOY / "azureml" / "environment.yaml").read_text())
        self.assertNotIn("conda_file", spec)
        self.assertFalse((AZURE_DEPLOY / "azureml" / "conda.yaml").exists())

        pyproject = _read("pyproject.toml")
        self.assertIn("azureml-inference-server-http", pyproject)
        self.assertIn("azureml-mlflow", pyproject)
        self.assertIn('PIP_EXTRAS:-train,azure', (AZURE_DEPLOY / "build.sh").read_text())

    def test_serving_image_starts_an_inference_server(self) -> None:
        """AML does not override a custom image's entrypoint on an online
        deployment: it injects AZUREML_ENTRY_SCRIPT, mounts the code directory
        and runs the image as-is. The CLI entrypoint would exit immediately, so
        every deployment would crash-loop and never pass a readiness probe.
        """
        dockerfile = _read("Dockerfile")
        azureml_stage = dockerfile.split("FROM runtime AS azureml")[1]
        self.assertIn("azmlinfsrv", azureml_stage)
        # Shell form, or $AZUREML_ENTRY_SCRIPT is passed through as a literal.
        self.assertIn('CMD ["sh", "-c"', azureml_stage)
        self.assertIn("AZUREML_ENTRY_SCRIPT", azureml_stage)
        # Reset, or an AML component's explicit `command:` is appended to the
        # CLI entrypoint inherited from the runtime stage.
        self.assertIn("ENTRYPOINT []", azureml_stage)

        # The GCP path and the local CLI both depend on the runtime entrypoint,
        # which is why this is a separate target rather than an edit in place.
        self.assertIn('ENTRYPOINT ["python", "-m", "firmaware"]', dockerfile)
        self.assertIn('FIRMAWARE_IMAGE_TARGET:-azureml', (AZURE_DEPLOY / "build.sh").read_text())

    def test_a_dirty_tree_cannot_be_published_under_a_commit_sha(self) -> None:
        """The tag is a commit SHA; the build context is the working tree.

        When they disagree the SHA short-circuit at the top of build.sh returns
        whatever was pushed under that SHA before, so a rebuild after an
        uncommitted change silently yields a stale image. Observed: a day-old
        image predating three fixes, whose symptom appeared two deploys later
        as a model that would not load.
        """
        build = (AZURE_DEPLOY / "build.sh").read_text(encoding="utf-8")
        self.assertIn("git status --porcelain", build)
        self.assertIn("FIRMAWARE_ALLOW_DIRTY", build)
        # The escape hatch must not reuse the commit SHA either, or it just
        # relabels the same lie.
        self.assertIn("dirty-", build)
        # CI passes the SHA explicitly and controls its own checkout, so the
        # guard must not fire there.
        self.assertIn("FIRMAWARE_GIT_SHA", build)

    def test_azure_dependency_set_is_exactly_pinned(self) -> None:
        """The azure extra must resolve, and only exact pins make that stable.

        An open `azureml-mlflow` range lets pip backtrack into 1.5x releases
        that cap azure-storage-blob below what the datalake client requires,
        turning a solvable set into ResolutionImpossible.

        mlflow is pinned to 2.x deliberately, and taking the highest version
        azureml-mlflow's cap allows is exactly the mistake this asserts against:
        the cap is satisfiable by a release Azure ML cannot actually serve.
        AML's tracking server implements the MLflow 2 REST surface and has no
        /api/2.0/mlflow/logged-models, while MLflow 3's Model.log() calls
        _create_logged_model unconditionally, so a 3.x pin resolves cleanly,
        installs cleanly, trains to completion and only then fails on a 404.
        """
        pyproject = _read("pyproject.toml")
        self.assertIn('"azureml-mlflow==1.62.0.post5"', pyproject)
        self.assertIn('"mlflow==2.22.5"', pyproject)
        self.assertNotRegex(pyproject, r'"azureml-mlflow[><~]')
        # The failure mode is silent until a job runs against a real workspace,
        # so guard the major version rather than only the exact string.
        self.assertNotRegex(pyproject, r'"mlflow==3\.')

    def test_ci_builds_the_serving_target_it_scans(self) -> None:
        """The scan is also the only automated proof that the azure extra still
        resolves and that the serving stage still builds."""
        workflow = _read(".github", "workflows", "azure-ci.yaml")
        build = workflow.split("name: Build image")[1]
        self.assertIn("PIP_EXTRAS=train,azure", build)
        self.assertIn("--target azureml", build)
    def test_serving_port_and_routes_agree_with_the_server_defaults(self) -> None:
        spec = yaml.safe_load((AZURE_DEPLOY / "azureml" / "environment.yaml").read_text())
        inference = spec["inference_config"]
        port = int(re.search(r"--port (\d+)", _read("Dockerfile")).group(1))
        for route in ("liveness_route", "readiness_route", "scoring_route"):
            self.assertEqual(inference[route]["port"], port)
        self.assertEqual(inference["scoring_route"]["path"], "/score")


class DockerfileTargetTests(unittest.TestCase):
    """A multi-stage Dockerfile has no safe default target.

    `docker build` with no --target builds the LAST stage in the file, so
    appending the `azureml` serving stage retargeted every consumer that had
    relied on the default. The shared CI job started building the inference
    server instead of the CLI and failed the stage's own import guard; the GCP
    build would have pushed that image to Cloud Run Jobs, where its entrypoint
    is not the firmaware CLI at all. Neither build mentions `azureml`, so
    neither would have been an obvious suspect.
    """

    def test_the_last_stage_is_the_one_that_forced_this(self) -> None:
        """`app` is last because ACR's classic builder builds every stage
        preceding --target whether or not the target needs it, so `app` placed
        earlier made `--target azureml --build-arg PIP_EXTRAS=train,azure` run
        the page's streamlit guard and fail. Last, `--target azureml` stops
        before it, and `--target app` builds `azureml` first with the `azure`
        extra that satisfies its guard. Both orders were tried against a real
        ACR build; only this one works."""
        stages = re.findall(r"^FROM\s+\S+\s+AS\s+(\S+)", _read("Dockerfile"), re.MULTILINE)
        self.assertEqual(stages[-1], "app", "the default target changed; recheck every build")
        self.assertIn("runtime", stages)
        self.assertIn("azureml", stages)
        # The order is load-bearing, so say why beside it rather than only here.
        self.assertIn("Stage order here is FORCED", _read("Dockerfile"))

    def test_every_build_names_its_target(self) -> None:
        builds = {
            (".github/workflows/ci.yaml", "target: runtime"),
            (".github/workflows/azure-ci.yaml", "--target azureml"),
            ("deploy/gcp/build.sh", "--target runtime"),
            # build.sh takes the target from FIRMAWARE_IMAGE_TARGET so the same
            # script can publish the page image, but it still always passes one
            # and it still defaults to the serving stage.
            ("deploy/azure/build.sh", '--target "${target}"'),
            ("deploy/azure/build.sh", "FIRMAWARE_IMAGE_TARGET:-azureml"),
        }
        for path, expected in builds:
            with self.subTest(path=path, expected=expected):
                self.assertIn(expected, _read(*path.split("/")))


class TerraformAuthTests(unittest.TestCase):
    """Azure/login authenticates the az CLI, and that is not enough for
    Terraform. The azurerm provider refuses to reuse a CLI session belonging to
    a service principal -- "Authenticating using the Azure CLI is only supported
    as a User (not a Service Principal)" -- so it has to federate itself."""

    WORKFLOWS = (
        (".github/workflows/azure-deploy-dev.yaml", "deploy"),
        (".github/workflows/azure-deploy-prod.yaml", "deploy"),
    )

    def test_terraform_federates_in_every_deploy_job(self) -> None:
        for path, _job in self.WORKFLOWS:
            workflow = _read(*path.split("/"))
            with self.subTest(workflow=path):
                for name in (
                    'ARM_USE_OIDC: "true"',
                    "ARM_CLIENT_ID: ${{ vars.AZURE_CLIENT_ID }}",
                    "ARM_TENANT_ID: ${{ vars.AZURE_TENANT_ID }}",
                    "ARM_SUBSCRIPTION_ID: ${{ vars.AZURE_SUBSCRIPTION_ID }}",
                ):
                    self.assertIn(name, workflow)

    def test_the_arm_variables_sit_inside_a_job_that_named_an_environment(self) -> None:
        """Environment-scoped variables only resolve once a job declares its
        `environment`. At workflow scope `vars.AZURE_CLIENT_ID` silently reads
        the repository-level variable instead, which here is unset -- and an
        unset var is an empty string, not an error."""
        for path, _job in self.WORKFLOWS:
            workflow = _read(*path.split("/"))
            with self.subTest(workflow=path):
                head, _, tail = workflow.partition('ARM_USE_OIDC: "true"')
                self.assertIn("environment:", head)
                self.assertIn("jobs:", head)
                # The environment declaration must be the nearest one above it.
                self.assertLess(
                    head.rindex("jobs:"), head.rindex("environment:"), "wrong scope"
                )
                self.assertTrue(tail, "the variables are the end of the file")

    def test_no_client_secret_is_used_anywhere(self) -> None:
        """OIDC exists so there is nothing to rotate or leak. A secret would
        also work, which is exactly why it has to be blocked in a test."""
        for path, _job in self.WORKFLOWS:
            workflow = _read(*path.split("/"))
            with self.subTest(workflow=path):
                self.assertNotIn("ARM_CLIENT_SECRET", workflow)
                self.assertNotIn("creds:", workflow)


class AzureResourceGroupTests(unittest.TestCase):
    """The resource group is Terraform's to decide, and only Terraform's.
    dev overrides the conventional rg-<prefix> name with a single shared group,
    but the deploy workflows carried the convention as a literal. The mismatch
    is silent: `az acr list -g <missing-group>` returns an empty list rather
    than an error, so the run fails several steps later on an empty registry
    name that points at nothing.
    """

    @staticmethod
    def _declared(env_name: str) -> str | None:
        tfvars = _read("infra", "azure", "envs", f"{env_name}.tfvars")
        found = re.search(r'^resource_group_name\s*=\s*"([^"]*)"', tfvars, re.MULTILINE)
        return found.group(1) if found else None

    def test_the_resolver_default_matches_what_terraform_would_pick(self) -> None:
        main = _read("infra", "azure", "main.tf")
        self.assertIn('name_prefix = "firmaware-${var.env}"', main)
        self.assertRegex(main, r'coalesce\(\s*var\.resource_group_name,\s*"rg-\$\{local\.name_prefix\}"')
        resolver = _read("deploy", "azure", "resource_group.sh")
        self.assertIn('resource_group="rg-firmaware-${env_name}"', resolver)

    def test_workflows_resolve_the_group_instead_of_restating_it(self) -> None:
        for name in ("azure-deploy-dev.yaml", "azure-deploy-prod.yaml"):
            with self.subTest(workflow=name):
                workflow = _read(".github", "workflows", name)
                self.assertIn("deploy/azure/resource_group.sh", workflow)
                # Any literal at all, right or wrong: dev's was right once too.
                self.assertNotRegex(
                    workflow,
                    r"RESOURCE_GROUP:\s*\S",
                    "resolve the group from the tfvars rather than hardcoding it",
                )

    def test_dev_still_uses_the_single_group_that_is_actually_deployed(self) -> None:
        # Live dev is one group named firmAware. Changing this without moving
        # the resources orphans everything the workflows then fail to find.
        self.assertEqual(self._declared("dev"), "firmAware")


class AzureSecurityCheckTests(unittest.TestCase):
    """A control that cannot fail is not a control."""

    def test_append_only_role_lookup_matches_the_name_terraform_creates(self) -> None:
        # Terraform names it "Storage Blob Data Appender (firmaware-dev)" so two
        # environments do not collide, so an equality check never matches.
        terraform = (AZURE_INFRA / "modules" / "identity" / "main.tf").read_text()
        self.assertIn('name        = "Storage Blob Data Appender (${var.name_prefix})"', terraform)

        check = (AZURE_DEPLOY / "security_check.sh").read_text(encoding="utf-8")
        self.assertIn("starts_with(roleName, 'Storage Blob Data Appender')", check)

    def test_the_security_gate_gets_a_fresh_token(self) -> None:
        """The client assertion Azure/login exchanges is valid for five minutes;
        batch scoring takes closer to ten because the cluster scales from zero.
        Without a second login every token the CLI has not already cached fails
        AADSTS700024, and the gate reports on the age of a credential rather
        than on the deployment."""
        for name in ("azure-deploy-dev.yaml", "azure-deploy-prod.yaml"):
            workflow = _read(".github", "workflows", name)
            refresh = "name: Refresh Azure login before the security gate"
            self.assertIn(refresh, workflow, f"{name} has no login refresh")
            # Positional, not a count: prod's provenance job holds a login of its
            # own, so counting logins passes while the gate still runs stale.
            self.assertLess(
                workflow.index(refresh),
                workflow.index("security_check.sh"),
                f"{name} refreshes the login after the gate has already run",
            )
            self.assertLess(
                workflow.index("terraform apply"),
                workflow.index(refresh),
                f"{name} refreshes before the slow work, so it expires again",
            )


        # Storage exposes diagnostic categories on the blob service, not on the
        # account, so including the bare account id guarantees a false failure.
        check = (AZURE_DEPLOY / "security_check.sh").read_text(encoding="utf-8")
        self.assertIn('"${sa_id}/blobServices/default"', check)
        self.assertNotIn('"${acr_id}" "${sa_id}"', check)

    def test_diagnostics_are_counted_off_the_shape_the_cli_returns(self) -> None:
        """`az monitor diagnostic-settings list` returns a plain array, not a
        wrapper object, so `length(value)` evaluated length(null) and errored on
        every call. Paired with `|| echo 0` that reported four settings which all
        existed as missing, and the control had never once been true."""
        check = (AZURE_DEPLOY / "security_check.sh").read_text(encoding="utf-8")
        queries = [
            line
            for line in check.splitlines()
            if "--query" in line and not line.lstrip().startswith("#")
        ]
        diagnostics = [line for line in queries if "length(" in line]
        self.assertTrue(diagnostics, "the diagnostics count query is gone")
        for line in diagnostics:
            self.assertIn("length(@)", line)
            self.assertNotIn("length(value)", line)

    def test_no_control_can_pass_because_its_query_failed(self) -> None:
        """The inverse of a false failure, and the worse half: a gate that
        swallows an error and prints a pass asserts something it never checked.
        Role assignments are read by object id so the query does not depend on
        Graph, which the deploy identity deliberately cannot read at all."""
        check = (AZURE_DEPLOY / "security_check.sh").read_text(encoding="utf-8")
        self.assertIn("--assignee-object-id", check)
        for line in check.splitlines():
            if "az role assignment list" in line or "diagnostic-settings list" in line:
                self.assertNotIn("|| true", line)
                self.assertNotIn("|| echo 0", line)

    def test_credential_check_reports_unverified_rather_than_passing(self) -> None:
        # The deploy identity cannot read Microsoft Graph. Swallowing that error
        # and printing a pass would assert something never checked.
        check = (AZURE_DEPLOY / "security_check.sh").read_text(encoding="utf-8")
        self.assertIn("UNVERIFIED", check)
        # The Graph passwordCredential object has no `type` property, so a
        # [?type=='Password'] filter matched nothing and the check was vacuous.
        commands = [line for line in check.splitlines() if "az ad app credential list" in line]
        self.assertTrue(commands, "the credential check no longer queries credentials")
        for line in commands:
            self.assertNotIn("type=='Password'", line)
        self.assertTrue(
            any("--cert" in line for line in commands),
            "certificate credentials are never checked",
        )


class AzurePrivilegeTests(unittest.TestCase):
    def test_role_assignment_condition_actually_denies_owner(self) -> None:
        # ForAnyOfAnyValues:GuidNotEquals is true whenever the list holds two
        # different GUIDs, so it permits everything including Owner. The
        # documented deny-list form is ForAllOfAllValues.
        terraform = (AZURE_INFRA / "modules" / "identity" / "main.tf").read_text()
        self.assertIn("ForAllOfAllValues:GuidNotEquals", terraform)
        self.assertNotIn("ForAnyOfAnyValues:GuidNotEquals", terraform)

    def test_ci_authenticates_as_the_identity_that_holds_the_roles(self) -> None:
        # Terraform used to create a second identity and grant it everything,
        # while CI authenticated as the bootstrap one and had nothing.
        terraform = (AZURE_INFRA / "modules" / "identity" / "main.tf").read_text()
        self.assertIn('data "azurerm_user_assigned_identity" "cicd"', terraform)
        self.assertNotIn('resource "azurerm_user_assigned_identity" "cicd"', terraform)

        # And Terraform must not own the federation either: it cannot create the
        # credential that authenticates the apply that creates it.
        self.assertNotIn("azurerm_federated_identity_credential", terraform)
        bootstrap = (AZURE_INFRA / "bootstrap.sh").read_text(encoding="utf-8")
        self.assertIn("az identity federated-credential create", bootstrap)

    def test_bootstrap_lets_the_ci_identity_read_itself(self) -> None:
        """The data source above is a control-plane GET on the identity.

        bootstrap's other grant, Storage Blob Data Contributor, is pure
        dataActions and confers no such read, so without this the very first CI
        plan dies with AuthorizationFailed before evaluating anything. Reader
        rather than Managed Identity Contributor: write would let the pipeline
        add federated credentials to its own identity and authorise new subjects.
        """
        bootstrap = (AZURE_INFRA / "bootstrap.sh").read_text(encoding="utf-8")
        grant = bootstrap.split('"Reader" "${identity_id}"')
        self.assertEqual(len(grant), 2, "exactly one Reader grant, on the identity")
        self.assertIn("ensure_role_assignment", grant[0][-200:])
        self.assertNotIn('"Managed Identity Contributor" "', bootstrap)

    def test_azure_client_id_is_scoped_per_environment(self) -> None:
        """bootstrap creates a separate identity per environment. Told to set
        AZURE_CLIENT_ID at repository scope, an operator bootstrapping the second
        environment silently overwrites the first, and OIDC then fails for
        whichever one lost."""
        bootstrap = (AZURE_INFRA / "bootstrap.sh").read_text(encoding="utf-8")
        guidance = bootstrap.split("AZURE_CLIENT_ID       =")[1]
        self.assertNotIn("repository variables", guidance)
        self.assertIn("ENVIRONMENT's variables", bootstrap)

    def test_prod_states_its_warm_instance_floor_explicitly(self) -> None:
        # deploy_endpoint.sh falls back to 0, which is a cold start on the first
        # request after a quiet period.
        self.assertIn("online_min_instances = 1", _read("infra", "azure", "envs", "prod.tfvars"))
        self.assertIn("online_min_instances = 0", _read("infra", "azure", "envs", "dev.tfvars"))
        self.assertIn("online_min_instances", _read("infra", "azure", "outputs.tf"))
        self.assertIn(
            "FIRMAWARE_MIN_INSTANCES: ${{ steps.tf.outputs.min_instances }}",
            _read(".github", "workflows", "azure-deploy-prod.yaml"),
        )


class AppHostingTests(unittest.TestCase):
    """The page is a second workload on the same account, and the whole point of
    hosting it this way is that it can read published scores without a credential
    existing anywhere. These assert the properties that make that true."""

    def test_the_app_stage_ships_the_page_and_stays_non_root(self) -> None:
        dockerfile = _read("Dockerfile")
        stage = dockerfile.split("FROM runtime AS app")[1]
        for path in ("app.py", "demo", ".streamlit"):
            self.assertIn(path, stage)
        # The stage escalates to root only to copy, then drops back. A page
        # reachable from the internet is the last place to run as uid 0.
        self.assertIn("USER 10001:10001", stage)
        self.assertLess(stage.index("USER root"), stage.index("USER 10001:10001"))
        self.assertIn("8501", stage)

    def test_the_app_stage_proves_its_dependencies_at_build_time(self) -> None:
        """The page needs the `app` and `azure` extras. Installed with the wrong
        set the image still builds and still starts -- it fails later, on the
        import, in a running replica, which is the expensive place to find out."""
        stage = _read("Dockerfile").split("FROM runtime AS app")[1]
        self.assertIn("import streamlit", stage)
        self.assertIn("azure.identity", stage)
        for workflow in ("azure-ci.yaml", "azure-deploy-dev.yaml"):
            text = _read(".github", "workflows", workflow)
            self.assertRegex(text, r"PIP_EXTRAS[=:] ?app,azure")

    def test_the_page_identity_can_only_read(self) -> None:
        identity = _read("infra", "azure", "modules", "identity", "main.tf")
        assignments = re.findall(
            r'resource "azurerm_role_assignment" "(app_[a-z_]+)"', identity
        )
        self.assertEqual(
            sorted(assignments),
            ["app_acr_pull", "app_artifacts_reader", "app_data_reader", "app_scores_reader"],
        )
        for name in assignments:
            block = identity.split(f'resource "azurerm_role_assignment" "{name}"')[
                1
            ].split("resource ")[0]
            self.assertNotIn("scores_appender", block)
            self.assertNotIn("Contributor", block)

    def test_the_page_cannot_write_scores(self) -> None:
        """The page renders evidence; it must not be able to become a source of
        it. Anything able to append to the scores container can publish rows the
        pipeline never produced, and nothing downstream would tell the difference."""
        identity = _read("infra", "azure", "modules", "identity", "main.tf")
        granted = [
            block
            for block in identity.split('resource "azurerm_role_assignment" "')[1:]
            if "azurerm_user_assigned_identity.app.principal_id" in block.split("\n}")[0]
        ]
        self.assertEqual(len(granted), 4)
        for block in granted:
            body = block.split("\n}")[0]
            self.assertNotIn("scores_appender", body)
            self.assertNotIn("Key Vault", body)
            self.assertNotIn("Contributor", body)

    def test_the_container_app_holds_no_secrets(self) -> None:
        app = _read("infra", "azure", "modules", "app", "main.tf")
        self.assertNotIn("secret {", app)
        self.assertNotIn("registry_password", app)
        # Both pulls and data reads go through the same managed identity, so
        # there is nothing left that would need one.
        self.assertIn("identity = var.app_identity_id", app)
        self.assertIn("AZURE_CLIENT_ID", app)

    def test_terraform_owns_the_app_but_not_the_release(self) -> None:
        """Same split as the batch endpoint: Terraform describes the app, a
        deploy describes the revision. Without this the next apply silently
        reverts a promotion, or rolls the image back to whatever the last apply
        happened to see."""
        app = _read("infra", "azure", "modules", "app", "main.tf")
        ignored = app.split("ignore_changes = [")[1].split("\n    ]")[0]
        self.assertIn("container[0].image", ignored)
        self.assertIn("traffic_weight", ignored)

    def test_the_image_must_be_a_digest(self) -> None:
        app = _read("infra", "azure", "modules", "app", "main.tf")
        self.assertIn("@sha256:", app)
        self.assertIn("precondition", app)

    def test_the_scores_uri_points_at_the_container_root(self) -> None:
        """Score objects are written to the container root as
        scores_<timestamp>_<jobid>.csv. A prefix under it lists nothing, and the
        page then falls back to the committed demo fixture -- rendering plausible
        numbers that came from the repository rather than from the pipeline."""
        app = _read("infra", "azure", "modules", "app", "main.tf")
        line = [ln for ln in app.splitlines() if "FIRMAWARE_SCORES_URI" in ln]
        self.assertTrue(line)
        block = app.split('name  = "FIRMAWARE_SCORES_URI"')[1].split("}")[0]
        self.assertIn("var.scores_uri", block)
        self.assertNotIn('"/scores"', block)
        self.assertNotIn("/scores}", block)

    def test_a_deploy_never_moves_traffic(self) -> None:
        deploy = _read("deploy", "azure", "deploy_app.sh")
        self.assertIn("--revision-suffix", deploy)
        # Terraform creates the app with latestRevision:true, which would hand
        # the new revision 100% the instant it exists. The live revision has to
        # be pinned by name first, and the result verified rather than assumed.
        self.assertIn("latestRevision", deploy)
        self.assertIn("previous_revision", deploy)
        pin = deploy.index("ingress traffic set")
        create = deploy.index("--revision-suffix")
        self.assertLess(pin, create)

    def test_the_smoke_test_checks_the_new_revision_not_the_live_one(self) -> None:
        smoke = _read("deploy", "azure", "smoke_test_app.sh")
        self.assertIn("revision show", smoke)
        self.assertIn("properties.fqdn", smoke)
        self.assertIn("_stcore/health", smoke)

    def test_the_smoke_test_enforces_the_access_decision(self) -> None:
        """Public access was a deliberate choice, recorded in the Azure README.
        Asserting it here means a later change to the access model has to change
        the decision and the check together, instead of one drifting from the
        other unnoticed."""
        smoke = _read("deploy", "azure", "smoke_test_app.sh")
        self.assertIn("README", smoke)
        for status in ("302", "401", "403"):
            self.assertIn(status, smoke)

    def test_the_smoke_test_cannot_pass_a_control_it_could_not_read(self) -> None:
        smoke = _read("deploy", "azure", "smoke_test_app.sh")
        code = [
            line
            for line in smoke.splitlines()
            if not line.lstrip().startswith("#")
        ]
        for laundered in ("|| echo 0", "|| true"):
            self.assertFalse(
                any(laundered in line for line in code),
                f"a control that swallows its own failure into a pass: {laundered}",
            )
        # az role assignment list resolves a name through Graph, which the deploy
        # identity deliberately cannot reach. The object id is passed directly.
        self.assertIn("--assignee-object-id", smoke)

    def test_both_environments_build_and_scan_the_page_image(self) -> None:
        ci = _read(".github", "workflows", "azure-ci.yaml")
        self.assertIn("--target app", ci)
        self.assertIn("firmaware-app:ci", ci)
        trivy = ci.split("firmaware-app:ci")[1]
        self.assertIn("trivy", trivy.lower())

    def test_prod_promotes_the_digest_dev_is_serving(self) -> None:
        """Same rule as the model image: prod runs the bytes dev proved, not a
        rebuild of the same commit. Read from the revision carrying traffic, not
        from the app template -- those differ for the whole window between a
        deploy and its promotion."""
        prod = _read(".github", "workflows", "azure-deploy-prod.yaml")
        self.assertIn("app_image_digest", prod)
        self.assertIn("az acr import", prod)
        block = prod.split("Resolve the page digest from dev")[1].split("- name:")[0]
        self.assertIn("ingress.traffic", block)
        self.assertIn("weight", block)

    def test_dev_scales_to_zero_and_prod_does_not(self) -> None:
        self.assertIn("app_min_replicas = 0", _read("infra", "azure", "envs", "dev.tfvars"))
        self.assertIn("app_min_replicas = 1", _read("infra", "azure", "envs", "prod.tfvars"))

    def test_the_app_survives_dev_having_no_vnet(self) -> None:
        """dev runs network_isolation = false, so module.network has count 0 and
        there is no subnet to hand over. The subnet has to be optional, and the
        workload profile has to follow it: Container Apps requires a delegated
        subnet for workload profiles and rejects one for Consumption-only."""
        main = _read("infra", "azure", "main.tf")
        block = main.split('module "app"')[1].split("\nmodule ")[0]
        self.assertIn("var.network_isolation ?", block)
        self.assertIn("null", block)

        module = _read("infra", "azure", "modules", "app", "main.tf")
        self.assertIn("dynamic \"workload_profile\"", module)

    def test_the_page_ingress_refuses_plaintext(self) -> None:
        module = _read("infra", "azure", "modules", "app", "main.tf")
        self.assertIn("allow_insecure_connections = false", module)
        self.assertIn("external_enabled = true", module)

    def test_rollback_resolves_latest_revision_instead_of_reading_it_as_nothing(
        self,
    ) -> None:
        """Terraform creates the app routing to `latestRevision`, a traffic entry
        that carries no revisionName. Treating that as "nothing is live" makes the
        fallback pick the newest revision -- the one being rolled away from -- and
        report success. This fired for real: a failed smoke test left the failing
        revision serving 100% while the rollback step went green."""
        rollback = _read("deploy", "azure", "rollback_app.sh")
        self.assertIn("latestRevision", rollback)
        self.assertIn("active[-1] if active else", rollback)
        # The exclusion is what makes resolution matter; without it the fix is
        # inert.
        self.assertIn('grep -vx "${live:-__none__}"', rollback)

    def test_the_secret_check_separates_absent_from_unreadable(self) -> None:
        """An app with no secrets reports "secrets": null, and JMESPath length()
        raises on null -- so the control failed on exactly the apps that should
        pass. Absent is a genuine zero; unreadable must still fail."""
        smoke = _read("deploy", "azure", "smoke_test_app.sh")
        body = "\n".join(
            line for line in smoke.splitlines() if not line.strip().startswith("#")
        )
        self.assertNotIn("length(properties.configuration.secrets)", body)
        self.assertIn("properties.configuration", body)
        # The positive form: pulling by identity, with no password reference.
        self.assertIn("passwordSecretRef", body)

    def test_the_batch_check_gets_a_fresh_assertion(self) -> None:
        """GitHub's OIDC client assertion lasts five minutes. The ARM token minted
        at login carries the steps above from cache, but the batch check is the
        first to ask for a storage audience, and acquiring one needs the
        assertion. The page steps added ~10 minutes ahead of it, which pushed that
        request past the window."""
        dev = _read(".github", "workflows", "azure-deploy-dev.yaml")
        refresh = dev.index("Refresh Azure login before the batch smoke test")
        batch = dev.index("- name: Batch smoke test")
        self.assertLess(refresh, batch, "the refresh must precede the step needing it")
        self.assertIn("--auth-mode login", _read("deploy", "azure", "batch_smoke_test.sh"))


class EvidenceLayerTests(unittest.TestCase):
    """The page now reads a Search index and calls Foundry models. These pin the
    properties that keep that from widening what an internet-facing container
    can do."""

    def test_both_services_are_keyless(self) -> None:
        module = _read("infra", "azure", "modules", "evidence", "main.tf")
        self.assertRegex(module, r"local_auth_enabled\s+=\s+false")
        self.assertRegex(module, r"local_authentication_enabled\s+=\s+false")
        app = _read("infra", "azure", "modules", "app", "main.tf")
        self.assertNotIn("secret {", app)

    def test_the_page_gets_reader_roles_on_the_evidence_and_nothing_more(self) -> None:
        module = _read("infra", "azure", "modules", "evidence", "main.tf")
        roles = re.findall(r'role_definition_name\s+=\s+"([^"]+)"', module)
        self.assertEqual(sorted(roles), ["Cognitive Services User", "Search Index Data Reader"])
        for block in module.split('resource "azurerm_role_assignment"')[1:]:
            self.assertIn("var.app_principal_id", block.split("\n}")[0])

    def test_the_smoke_test_expects_exactly_the_granted_roles(self) -> None:
        smoke = _read("deploy", "azure", "smoke_test_app.sh")
        expected = smoke.split("expected = sorted(")[1].split("\n)")[0]
        for role in ("Storage Blob Data Reader", "AcrPull", "Search Index Data Reader",
                     "Cognitive Services User"):
            self.assertIn(role, expected)
        self.assertIn("Search Index Data Contributor", smoke)  # named as forbidden
        self.assertIn("FIRMAWARE_SEARCH_ENDPOINT", smoke)

    def test_the_page_image_carries_the_manifest_and_no_corpus_document(self) -> None:
        stage = _read("Dockerfile").split("FROM runtime AS app")[1]
        copies = [line for line in stage.splitlines() if line.startswith("COPY") and "data/" in line]
        self.assertEqual(len(copies), 1)
        self.assertIn("data/corpus/manifest.json", copies[0])
        ignore = _read(".dockerignore").splitlines()
        self.assertIn("data/corpus/*", ignore)
        self.assertIn("!data/corpus/manifest.json", ignore)
        self.assertNotIn("!data/corpus/*", ignore)
        self.assertIn(".env", ignore)
        self.assertIn("data/corpus/manifest.json", _read("deploy", "azure", "build.sh"))

    def test_the_page_is_handed_endpoints_never_credentials(self) -> None:
        variables = _read("infra", "azure", "modules", "app", "variables.tf")
        self.assertIn('startswith(name, "FIRMAWARE_")', variables)
        main = _read("infra", "azure", "main.tf")
        block = main.split("evidence_env = {")[1].split("}")[0]
        self.assertIn("module.evidence.search_endpoint", block)
        self.assertNotRegex(block.upper(), r"KEY\s*=")

    def test_dev_search_is_the_free_tier_and_prod_takes_the_default(self) -> None:
        # The hand-made dev resources were adopted with import blocks, then the
        # blocks were removed: tfsec's parser predates them and fails the scan.
        for path in (ROOT / "infra" / "azure").rglob("*.tf"):
            self.assertNotRegex(path.read_text(encoding="utf-8"), r"(?m)^import\s*\{", path.name)
        self.assertIn('search_sku = "free"', _read("infra", "azure", "envs", "dev.tfvars"))
        self.assertNotIn("search_sku", _read("infra", "azure", "envs", "prod.tfvars"))


class AzureWorkflowTests(unittest.TestCase):
    """Phase A4 agentic workflow infra must remain keyless, Entra-only, and gated."""

    def test_workflow_sql_is_entra_only_serverless_with_zero_passwords(self) -> None:
        tf = _read("infra", "azure", "modules", "workflow", "main.tf")
        code = "\n".join(
            line for line in tf.splitlines() if not line.lstrip().startswith("#")
        )
        self.assertIn("azuread_authentication_only = true", code)
        self.assertRegex(code, r'minimum_tls_version\s*=\s*"1\.2"')
        self.assertNotIn("administrator_login_password", code)
        self.assertNotIn("administrator_login", code)
        self.assertIn("auto_pause_delay_in_minutes", code)
        self.assertIn('category = "SQLSecurityAuditEvents"', code)

    def test_workflow_acs_email_is_keyless_and_forbids_list_keys(self) -> None:
        tf = _read("infra", "azure", "modules", "workflow", "main.tf")
        self.assertIn('resource "azurerm_communication_service" "this"', tf)
        self.assertIn('resource "azurerm_email_communication_service" "this"', tf)
        role_block = tf.split('resource "azurerm_role_definition" "acs_email_sender"')[1]
        role_block = role_block.split("assignable_scopes")[0]
        self.assertIn("not_actions", role_block)
        self.assertIn("Microsoft.Communication/CommunicationServices/listKeys/action", role_block)

    def test_app_operator_mode_requires_entra_auth_and_defaults_kill_switch_off(self) -> None:
        app_tf = _read("infra", "azure", "modules", "app", "main.tf")
        app_vars = _read("infra", "azure", "modules", "app", "variables.tf")
        root_tf = _read("infra", "azure", "main.tf")
        root_vars = _read("infra", "azure", "variables.tf")

        self.assertNotIn("secret {", app_tf)
        self.assertIn('var.workflow_mode != "operator" || var.entra_auth_enabled', app_tf)
        self.assertIn("KEY|PASSWORD|SECRET|TOKEN", app_vars)
        self.assertIn('FIRMAWARE_ACTUATION_ENABLED = "false"', root_tf)
        self.assertIn('subresource = "sqlServer"', root_tf)
        self.assertIn('default     = "readonly"', root_vars)

    def test_security_check_and_workflow_smoke_verify_entra_sql_and_keyless_acs(self) -> None:
        sec = _read("deploy", "azure", "security_check.sh")
        self.assertIn("azureAdOnlyAuthentication", sec)
        self.assertIn("Communication Email Sender", sec)
        self.assertIn("listKeys", sec)

        smoke = _read("deploy", "azure", "smoke_test_workflow.sh")
        self.assertIn("azureAdOnlyAuthentication", smoke)
        self.assertIn("FIRMAWARE_ACTUATION_ENABLED", smoke)
        self.assertIn("firmaware.agents eval", smoke)

    def test_dev_enables_workflow_infra_and_wires_live_security_checks(self) -> None:
        dev_tfvars = _read("infra", "azure", "envs", "dev.tfvars")
        self.assertRegex(dev_tfvars, r"workflow_enabled\s*=\s*true")

        wf_tf = _read("infra", "azure", "modules", "workflow", "main.tf")
        self.assertIn('category = "EmailStatusUpdateOperational"', wf_tf)
        self.assertNotIn("EmailDeliveryReportOperational", wf_tf)
        role_block = wf_tf.split('resource "azurerm_role_definition" "acs_email_sender"')[1]
        role_block = role_block.split('\nresource "')[0]
        self.assertIn("scope       = var.resource_group_id", role_block)
        self.assertIn("assignable_scopes = [var.resource_group_id]", role_block)

        assign_block = wf_tf.split('resource "azurerm_role_assignment" "app_acs_email_sender"')[1]
        self.assertIn("scope              = azurerm_communication_service.this.id", assign_block)

        self.assertRegex(dev_tfvars, r'workflow_sql_location\s*=\s*"centralus"')
        self.assertIn("app_entra_auth_enabled", dev_tfvars)
        self.assertRegex(dev_tfvars, r'workflow_mode\s*=\s*"operator"')
        self.assertIn("coalesce(var.workflow_sql_location, var.location)", _read("infra", "azure", "main.tf"))
        self.assertIn('name.endswith("/master")', _read("deploy", "azure", "security_check.sh"))

    def test_entra_easy_auth_is_secretless_and_workflow_image_carries_odbc(self) -> None:
        app_tf = _read("infra", "azure", "modules", "app", "main.tf")
        app_code = "\n".join(
            line for line in app_tf.splitlines() if not line.lstrip().startswith("#")
        )
        self.assertIn('resource "azapi_resource" "auth_config"', app_code)
        self.assertIn("Microsoft.App/containerApps/authConfigs@2024-03-01", app_code)
        self.assertIn('unauthenticatedClientAction = "RedirectToLoginPage"', app_code)
        self.assertIn('excludedPaths               = ["/_stcore/health"]', app_code)
        # Zero client secrets: OIDC id_token flow never declares clientSecretSettingName.
        self.assertNotIn("clientSecretSettingName", app_code)
        self.assertNotIn("secret {", app_code)

        dockerfile_app = _read("Dockerfile").split("FROM runtime AS app")[1]
        self.assertIn("msodbcsql18", dockerfile_app)
        self.assertIn("libgssapi-krb5-2", dockerfile_app)
        self.assertIn("libcurl4t64", dockerfile_app)
        self.assertIn("ctypes.CDLL", dockerfile_app)
        self.assertIn("langgraph", dockerfile_app)
        self.assertIn("pyodbc", dockerfile_app)
        self.assertIn("azure.communication.email", dockerfile_app)

        for wf in ("azure-ci.yaml", "azure-deploy-dev.yaml"):
            text = _read(".github", "workflows", wf)
            self.assertIn("app,azure,agents,azure-workflow", text)

        init_py = _read("deploy", "azure", "init_workflow_db.py")
        self.assertIn("WITH SID =", init_py)
        self.assertIn("TYPE = E", init_py)
        self.assertNotIn("FROM EXTERNAL PROVIDER", init_py)

        # Verify little-endian GUID -> SQL SID conversion helper directly.
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "init_workflow_db", AZURE_DEPLOY / "init_workflow_db.py"
        )
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(
            mod.client_id_to_sql_sid("102dd1c0-a6b7-42cf-9f74-e92c130364f1"),
            "0xC0D12D10B7A6CF429F74E92C130364F1",
        )
        with self.assertRaises(ValueError):
            mod.ensure_app_db_user(
                None, "bad]; DROP TABLE agent_runs;--", "102dd1c0-a6b7-42cf-9f74-e92c130364f1"
            )

        deploy_dev = _read(".github", "workflows", "azure-deploy-dev.yaml")
        self.assertIn("AZURE_WORKFLOW_SQL_SERVER:", deploy_dev)
        self.assertIn("FIRMAWARE_WORKFLOW_ENABLED:", deploy_dev)

        smoke_app = _read("deploy", "azure", "smoke_test_app.sh")
        self.assertIn("Communication Email Sender", smoke_app)


if __name__ == "__main__":
    unittest.main()

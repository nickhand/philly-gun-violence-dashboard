"""Repository-level deployment and scheduler contracts."""

from __future__ import annotations

import importlib.util
import json
import re
import tomllib
import unittest
from collections import Counter
from pathlib import Path
from types import ModuleType

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPOSITORY_ROOT / ".github/workflows"
ALLOWED_LOCAL_REUSABLE_WORKFLOWS = frozenset(
    {
        "./.github/workflows/deployed-scraper-audit.yml",
        "./.github/workflows/production-smoke.yml",
        "./.github/workflows/scraper-image-quality.yml",
        "./.github/workflows/courts-watchdog.yml",
        "./.github/workflows/daily-shootings-sync.yml",
    }
)

EXTERNAL_SCHEDULE_COUNTS = {
    "chrome-update.yml": 1,
    "ubuntu-snapshot-update.yml": 1,
    "courts-scrape.yml": 1,
    "courts-watchdog.yml": 1,
    "daily-homicide-sync.yml": 1,
    "daily-shootings-sync.yml": 3,
    "production-smoke.yml": 1,
    "security-quality.yml": 1,
}
DISPATCH_ONLY_WORKFLOWS = frozenset({*EXTERNAL_SCHEDULE_COUNTS, "courts-process.yml"})
EXPECTED_CRONTAB_LINES = (
    "17 8 * * * python scripts/dispatch_workflow.py chrome-update.yml",
    "30 11 * * * python scripts/dispatch_workflow.py daily-shootings-sync.yml",
    "30 15 * * * python scripts/dispatch_workflow.py daily-shootings-sync.yml",
    "30 17 * * * python scripts/dispatch_workflow.py daily-shootings-sync.yml",
    "15 15 * * * python scripts/dispatch_workflow.py daily-homicide-sync.yml",
    "15 2 * * 5 python scripts/dispatch_workflow.py courts-scrape.yml",
    "0 19 * * * python scripts/dispatch_workflow.py production-smoke.yml",
    "*/10 * * * * python scripts/dispatch_workflow.py courts-watchdog.yml",
    "17 7 * * * python scripts/dispatch_workflow.py security-quality.yml",
    "47 8 * * 1 python scripts/dispatch_workflow.py ubuntu-snapshot-update.yml",
)


def _workflow_files() -> tuple[Path, ...]:
    return tuple(sorted((*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml"))))


def _action_references(source: str) -> tuple[str, ...]:
    uncommented = "\n".join(
        line for line in source.splitlines() if not line.lstrip().startswith("#")
    )
    pattern = re.compile(
        r"(?<![\w-])(?:['\"]uses['\"]|uses)[ \t]*:[ \t]*"
        r"['\"]?([^'\"\s,#}\]]+)"
    )
    return tuple(pattern.findall(uncommented))


def _load_dispatcher() -> ModuleType:
    path = REPOSITORY_ROOT / "packages/api/scripts/dispatch_workflow.py"
    spec = importlib.util.spec_from_file_location("dispatch_workflow_contract", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load workflow dispatcher")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DeploymentContracts(unittest.TestCase):
    def test_chrome_deployment_is_main_only_and_waits_for_all_health_checks(self) -> None:
        source = (WORKFLOWS / "scraper-deploy.yml").read_text()
        self.assertIn("workflows: [ETL quality]", source)
        self.assertIn("github.event.workflow_run.conclusion == 'success'", source)
        self.assertIn(
            "github.event.workflow_run.head_repository.full_name == github.repository", source
        )
        self.assertIn("github.ref == 'refs/heads/main'", source)
        self.assertIn("needs: [candidate, public-health, court-health]", source)
        self.assertIn("uses: ./.github/workflows/production-smoke.yml", source)
        self.assertIn("uses: ./.github/workflows/courts-watchdog.yml", source)
        self.assertNotIn("CHROME_UPDATE_TOKEN", source)
        for name in ("scraper-deploy.yml", "courts-scrape.yml", "courts-process.yml"):
            queued = (WORKFLOWS / name).read_text()
            self.assertIn("group: courts-production", queued)
            self.assertIn("queue: max", queued)
            self.assertIn("cancel-in-progress: false", queued)
        submit = (WORKFLOWS / "courts-scrape.yml").read_text()
        self.assertLess(submit.index("load_courts_release.py"), submit.index("courts submit"))

    def test_deployment_role_cannot_write_court_data_or_modify_queues(self) -> None:
        trust = json.loads((REPOSITORY_ROOT / ".github/aws/chrome-deploy-trust.json").read_text())
        values = trust["Statement"][0]["Condition"]["StringEquals"]
        self.assertEqual(
            values["token.actions.githubusercontent.com:sub"],
            "repo:nickhand/philly-gun-violence-dashboard:ref:refs/heads/main",
        )
        policy = json.loads((REPOSITORY_ROOT / ".github/aws/chrome-deploy-policy.json").read_text())
        actions = {
            a
            for s in policy["Statement"]
            for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])
        }
        self.assertFalse(
            {
                "sqs:SendMessage",
                "sqs:PurgeQueue",
                "sqs:DeleteMessage",
                "s3:DeleteObject",
                "secretsmanager:GetSecretValue",
            }
            & actions
        )
        write = next(s for s in policy["Statement"] if s["Sid"] == "AtomicReleaseOnly")
        self.assertEqual(
            write["Resource"],
            "arn:aws:s3:::philly-gun-violence-dashboard/ujs-scraper/deployment/active.json",
        )
        stop = next(s for s in policy["Statement"] if s["Sid"] == "StopOnlyDeploymentProbes")
        self.assertEqual(
            stop["Condition"]["StringEquals"]["aws:ResourceTag/ManagedBy"], "chrome-deploy"
        )

    def test_frontend_weekly_schedule_stays_native_during_phase_one(self) -> None:
        workflow = (REPOSITORY_ROOT / ".github/workflows/frontend-quality.yml").read_text()
        crontab = (REPOSITORY_ROOT / "packages/api/crontab").read_text()

        self.assertIn('cron: "30 9 * * 1"', workflow)
        self.assertNotIn("dispatch_workflow.py frontend-quality.yml", crontab)

    def test_security_audit_uses_the_external_scheduler(self) -> None:
        workflow = (REPOSITORY_ROOT / ".github/workflows/security-quality.yml").read_text()
        crontab = (REPOSITORY_ROOT / "packages/api/crontab").read_text()

        self.assertNotIn("  schedule:", workflow)
        self.assertIn("  workflow_dispatch:", workflow)
        self.assertIn(
            "17 7 * * * python scripts/dispatch_workflow.py security-quality.yml",
            crontab,
        )

    def test_weekly_clean_build_reuses_the_production_image_gate(self) -> None:
        security = (WORKFLOWS / "security-quality.yml").read_text()
        etl = (WORKFLOWS / "etl-quality.yml").read_text()
        shared = (WORKFLOWS / "scraper-image-quality.yml").read_text()
        reference = "uses: ./.github/workflows/scraper-image-quality.yml"
        self.assertIn(reference, etl)
        self.assertIn(reference, security)
        self.assertIn("if: needs.changes.outputs.image == 'true'", security)
        self.assertIn("needs.changes.outputs.deployed == 'true'", security)
        self.assertIn("uses: ./.github/workflows/deployed-scraper-audit.yml", security)
        self.assertIn("needs: [changes, api, etl, dashboard, scraper, frontend, image]", security)
        self.assertIn('require_routed_job "${IMAGE_SELECTED}" "${IMAGE_RESULT}" "image"', security)
        self.assertIn("workflow_call:", shared)
        self.assertIn("scan-local-image", shared)
        smoke_script = (REPOSITORY_ROOT / ".github/ci/smoke_scraper_image.sh").read_text()
        self.assertIn("bash .github/ci/smoke_scraper_image.sh", shared)
        self.assertIn("chromium_sandbox=False", smoke_script)
        self.assertIn("if: always()", shared)
        self.assertIn("retention-days: 30", shared)

    def test_python_locks_share_the_reviewed_urllib3_security_floor(self) -> None:
        versions = set()
        for name in ("api", "etl", "dashboard-utils", "aws-batch-scraper"):
            package = REPOSITORY_ROOT / "packages" / name
            manifest = tomllib.loads((package / "pyproject.toml").read_text())
            lock = tomllib.loads((package / "uv.lock").read_text())
            with self.subTest(package=name):
                self.assertIn("urllib3>=2.8.0", manifest["tool"]["uv"]["constraint-dependencies"])
                urllib3 = [item for item in lock["package"] if item["name"] == "urllib3"]
                self.assertEqual(len(urllib3), 1)
                version = urllib3[0]["version"]
                self.assertGreaterEqual(tuple(map(int, version.split("."))), (2, 8, 0))
                versions.add(version)
        self.assertEqual(
            len(versions), 1, "coordinate security repairs across all independent locks"
        )

    def test_python_locks_exclude_the_distrusted_emsign_roots(self) -> None:
        versions = set()
        for name in ("api", "etl", "dashboard-utils", "aws-batch-scraper"):
            package = REPOSITORY_ROOT / "packages" / name
            manifest = tomllib.loads((package / "pyproject.toml").read_text())
            lock = tomllib.loads((package / "uv.lock").read_text())
            with self.subTest(package=name):
                self.assertIn(
                    "certifi>=2026.10.23", manifest["tool"]["uv"]["constraint-dependencies"]
                )
                certificates = [item for item in lock["package"] if item["name"] == "certifi"]
                self.assertEqual(len(certificates), 1)
                version = certificates[0]["version"]
                self.assertGreaterEqual(tuple(map(int, version.split("."))), (2026, 10, 23))
                versions.add(version)
        self.assertEqual(len(versions), 1, "update every application trust bundle together")

    def test_courts_schedule_defaults_to_full_run_deduplication(self) -> None:
        source = (WORKFLOWS / "courts-scrape.yml").read_text()

        self.assertIn("allow_recent_full_run:", source)
        override_input = source.split("allow_recent_full_run:", maxsplit=1)[1].split(
            "permissions:", maxsplit=1
        )[0]
        self.assertIn("type: boolean", override_input)
        self.assertIn("default: false", override_input)
        self.assertIn("submit_args=(--force --monitor-in-ecs)", source)
        self.assertIn("submit_args+=(--allow-recent-full-run)", source)
        self.assertIn(
            "allow_recent_full_run is valid only when sample=0 selects a full run",
            source,
        )

    def test_external_schedule_targets_are_exact_and_dispatch_only(self) -> None:
        crontab = (REPOSITORY_ROOT / "packages/api/crontab").read_text()
        active_lines = tuple(
            line.strip()
            for line in crontab.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
        self.assertEqual(Counter(active_lines), Counter(EXPECTED_CRONTAB_LINES))
        targets = tuple(line.rsplit(maxsplit=1)[-1] for line in active_lines)
        self.assertEqual(Counter(targets), Counter(EXTERNAL_SCHEDULE_COUNTS))

        allowed = _load_dispatcher().ALLOWED_WORKFLOWS
        self.assertEqual(set(allowed), {*EXTERNAL_SCHEDULE_COUNTS, "frontend-quality.yml"})
        for workflow_name in DISPATCH_ONLY_WORKFLOWS:
            with self.subTest(workflow=workflow_name):
                source = (WORKFLOWS / workflow_name).read_text()
                self.assertIn("  workflow_dispatch:", source)
                self.assertNotIn("  schedule:", source)

    def test_production_smoke_runs_the_bounded_crawler_discovery_audit(self) -> None:
        source = (WORKFLOWS / "production-smoke.yml").read_text()
        checker = (REPOSITORY_ROOT / ".github/ci/check_crawler_discovery.py").read_text()

        self.assertIn("Check crawler discovery contracts", source)
        self.assertIn("python3 .github/ci/check_crawler_discovery.py", source)
        self.assertIn('--site-origin "${SITE_ORIGIN_URL}"', source)
        self.assertIn('--app-base-url "${APP_BASE_URL}"', source)
        self.assertIn('method="GET"', checker)
        self.assertIn("REQUEST_TIMEOUT_SECONDS = 15", checker)
        self.assertIn("MAX_RESPONSE_BYTES = 5 * 1024 * 1024", checker)
        for crawler in ("OAI-SearchBot", "Claude-SearchBot", "PerplexityBot"):
            with self.subTest(crawler=crawler):
                self.assertIn(crawler, checker)

    def test_production_smoke_is_independent_of_the_chrome_release_feed(self) -> None:
        source = (WORKFLOWS / "production-smoke.yml").read_text()

        self.assertNotIn("chrome_release.py", source)
        self.assertNotIn("update_chrome_release.py", source)
        self.assertNotIn("chrome-lock.json", source)
        self.assertNotIn("dl.google.com/linux/chrome", source)

    def test_chrome_update_uses_one_validated_bot_pull_request(self) -> None:
        source = (WORKFLOWS / "chrome-update.yml").read_text()
        crontab = (REPOSITORY_ROOT / "packages/api/crontab").read_text()
        updater = (REPOSITORY_ROOT / "packages/etl/scripts/update_chrome_release.py").read_text()
        resolver = (REPOSITORY_ROOT / "packages/etl/src/etl/chrome_release.py").read_text()

        self.assertNotIn("  schedule:", source)
        self.assertIn("  workflow_dispatch:", source)
        self.assertIn(
            "17 8 * * * python scripts/dispatch_workflow.py chrome-update.yml",
            crontab,
        )
        self.assertIn("group: chrome-stable-update", source)
        self.assertIn("cancel-in-progress: false", source)
        self.assertIn("actions: write", source)
        self.assertIn("contents: write", source)
        self.assertIn("pull-requests: write", source)
        self.assertIn("UPDATE_BRANCH: automation/chrome-stable", source)
        self.assertIn("secrets.CHROME_UPDATE_TOKEN || github.token", source)

        update = "python packages/etl/scripts/update_chrome_release.py update"
        render = "python packages/etl/scripts/render_chrome_lock.py"
        self.assertIn(update, source)
        self.assertIn(f"{render} --write", source)
        self.assertIn(f"{render} --check", source)
        self.assertLess(source.index(update), source.index(f"{render} --write"))
        self.assertIn("update_chrome_lock()", updater)
        self.assertIn("GOOGLE_SIGNING_KEY_FINGERPRINT", resolver)
        self.assertIn('"gpgv"', resolver)
        self.assertIn("older signed stable release", resolver)
        self.assertIn(
            "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)", source
        )
        self.assertIn(
            'if dpkg --compare-versions "${new_version}" gt "${old_version}"; then', source
        )
        self.assertIn("git diff --name-only", source)
        self.assertIn("git diff --cached --check", source)
        self.assertIn("--force-with-lease=", source)
        self.assertIn('git diff --quiet "${remote_sha}"', source)
        self.assertIn("printf 'reused=%s", source)
        self.assertIn("unexpected_identities=", source)
        self.assertIn("unexpected_remote_paths=", source)
        self.assertIn("Refusing to use a Chrome update branch", source)
        self.assertIn("gh pr create", source)
        self.assertIn('--field head="${GITHUB_REPOSITORY_OWNER}:${UPDATE_BRANCH}"', source)
        self.assertIn("--method PATCH", source)
        self.assertIn('"repos/${GITHUB_REPOSITORY}/pulls/${pr_number}"', source)

        validation = source.split("- name: Validate the exact update commit", maxsplit=1)[1].split(
            "- name: Merge a validated Chrome upgrade", maxsplit=1
        )[0]
        self.assertIn('head_sha="${{ steps.push.outputs.head_sha }}"', validation)
        self.assertIn("select(.headSha ==", validation)
        self.assertIn('gh workflow run "${workflow}"', validation)
        self.assertIn("prepare_validation_run etl-quality.yml", validation)
        self.assertIn("prepare_validation_run config-quality.yml", validation)
        self.assertIn('"${reused}" == true', validation)
        for workflow in ("api", "frontend", "security"):
            self.assertIn(f"prepare_validation_run {workflow}-quality.yml", validation)
        self.assertNotIn("prepare_validation_run dependabot-auto-merge.yml", validation)
        self.assertEqual(validation.count("gh run watch"), 5)
        self.assertEqual(validation.count("--exit-status"), 5)
        self.assertIn("statuses: read", source)
        self.assertIn("GH_TOKEN: ${{ github.token }}", validation)
        self.assertIn("PR_NUMBER: ${{ steps.pull_request.outputs.number }}", validation)
        self.assertIn("EXPECTED_HEAD_SHA: ${{ steps.push.outputs.head_sha }}", validation)
        self.assertIn("EXPECTED_BASE_SHA: ${{ steps.update.outputs.base_sha }}", validation)
        self.assertIn("run: python3 .github/ci/check_chrome_policy.py", validation)

        merge = source.split("- name: Merge a validated Chrome upgrade", maxsplit=1)[1].split(
            "- name: Report a republished Chrome package", maxsplit=1
        )[0]
        report = source.split("- name: Report a republished Chrome package", maxsplit=1)[1]
        self.assertIn("steps.update.outputs.automatic_update == 'true'", merge)
        self.assertIn("--json headRefOid,baseRefOid", merge)
        self.assertIn('tested_head_sha="${{ steps.push.outputs.head_sha }}"', merge)
        self.assertIn('tested_base_sha="${{ steps.update.outputs.base_sha }}"', merge)
        self.assertIn("'.headRefOid'", merge)
        self.assertIn("'.baseRefOid'", merge)
        self.assertIn('current_base_sha="$(gh api', merge)
        self.assertIn('"${current_base_sha}" != "${tested_base_sha}"', merge)
        self.assertIn("gh pr merge", merge)
        self.assertIn('--match-head-commit "${tested_head_sha}"', merge)
        self.assertIn("--squash", merge)
        self.assertIn("--delete-branch", merge)
        self.assertIn("steps.update.outputs.automatic_update != 'true'", report)
        self.assertNotIn("gh pr merge", report)

    def test_frontend_deploys_only_the_exact_green_main_artifact(self) -> None:
        source = (WORKFLOWS / "frontend-quality.yml").read_text()
        smoke = (WORKFLOWS / "production-smoke.yml").read_text()
        checker = (REPOSITORY_ROOT / ".github/ci/check_frontend_release.py").read_text()
        output_checker = (
            REPOSITORY_ROOT / "frontend/scripts/check-cloudflare-output.mjs"
        ).read_text()

        self.assertIn("release: ${{ steps.scope.outputs.release }}", source)
        self.assertIn("Package the exact production Cloudflare artifact", source)
        self.assertIn("frontend-cloudflare-production-${{ github.run_id }}", source)
        # Dependabot may update the release; the security contract is an
        # immutable commit pin, not a permanently frozen action version.
        downloads = [
            reference
            for reference in _action_references(source)
            if reference.startswith("actions/download-artifact@")
        ]
        self.assertEqual(len(downloads), 1)
        self.assertRegex(downloads[0], r"^actions/download-artifact@[0-9a-f]{40}$")
        self.assertIn("group: frontend-production", source)
        self.assertIn("'main-release'", source)
        self.assertIn("queue: max", source)
        self.assertIn("cancel-in-progress: false", source)
        self.assertIn("name: frontend-production", source)
        self.assertIn("github.ref == 'refs/heads/main'", source)
        self.assertGreaterEqual(source.count("git rev-parse FETCH_HEAD"), 3)
        self.assertGreaterEqual(source.count("release=true"), 3)
        self.assertIn("CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_API_TOKEN }}", source)
        self.assertIn("npm run audit:dependencies", source)
        self.assertIn("overwrite: true", source)
        self.assertIn("wrangler versions upload \\", source)
        self.assertIn('wrangler versions deploy "${VERSION}@100%"', source)
        self.assertIn("--strict", source)
        self.assertIn('"workers/tag"', source)
        self.assertIn("Reconcile or roll back an unverified activation", source)
        self.assertIn(
            "PRODUCTION_SMOKE_HEARTBEAT_URL: ${{ secrets.PRODUCTION_SMOKE_HEARTBEAT_URL }}", source
        )
        self.assertIn("check_frontend_release.py", source)
        self.assertIn("uses: ./.github/workflows/production-smoke.yml", source)
        self.assertIn("workflow_call:", smoke)
        self.assertIn("expected build ID must not be blank", checker)
        self.assertIn("production page contains noindex", checker)
        self.assertIn('config.account_id, "8ee768918988df338ff5e82a233f9e32"', output_checker)
        self.assertIn(
            'environment.name, "philly-gun-violence-dashboard-production"', output_checker
        )

    def test_workflows_pin_actions_and_declare_permissions(self) -> None:
        for workflow in _workflow_files():
            source = workflow.read_text()
            with self.subTest(workflow=workflow.name):
                self.assertIn("\npermissions:\n", source)
                for action in _action_references(source):
                    if action.startswith("./"):
                        self.assertIn(action, ALLOWED_LOCAL_REUSABLE_WORKFLOWS)
                        target = REPOSITORY_ROOT / action.removeprefix("./")
                        self.assertTrue(target.is_file())
                        self.assertIn("workflow_call:", target.read_text())
                        continue
                    self.assertRegex(action, r"@[0-9a-f]{40}$")

    def test_action_reference_parser_covers_step_and_reusable_workflow_forms(self) -> None:
        source = """
        jobs:
          first:
            steps:
              - name: Named step
                uses: owner/action@1111111111111111111111111111111111111111
          second:
            uses: o/r/.github/workflows/c.yml@2222222222222222222222222222222222222222
          third:
            "uses": owner/quoted@3333333333333333333333333333333333333333
          fourth:
            uses : owner/spaced@4444444444444444444444444444444444444444
          fifth:
            steps:
              - { uses: owner/flow@5555555555555555555555555555555555555555 }
        """
        self.assertEqual(
            _action_references(source),
            (
                "owner/action@1111111111111111111111111111111111111111",
                "o/r/.github/workflows/c.yml@2222222222222222222222222222222222222222",
                "owner/quoted@3333333333333333333333333333333333333333",
                "owner/spaced@4444444444444444444444444444444444444444",
                "owner/flow@5555555555555555555555555555555555555555",
            ),
        )

    def test_config_quality_uses_the_pinned_offline_actionlint_image(self) -> None:
        source = (WORKFLOWS / "config-quality.yml").read_text()
        self.assertIn(
            "docker.io/rhysd/actionlint:1.7.12@sha256:"
            "b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667",
            source,
        )
        self.assertIn("--network none", source)
        self.assertIn("--read-only", source)
        self.assertIn(
            '-ignore \'unexpected key "queue" for "concurrency" section\'',
            source,
        )

    def test_courts_health_is_independent_and_gates_success_heartbeat(self) -> None:
        watchdog = (WORKFLOWS / "courts-watchdog.yml").read_text()
        smoke = (WORKFLOWS / "production-smoke.yml").read_text()
        self.assertIn("group: courts-watchdog", watchdog)
        self.assertNotIn("schedule:", watchdog)
        self.assertIn("courts health", watchdog)
        self.assertNotIn("--execute", watchdog)
        recovery = (WORKFLOWS / "courts-recovery.yml").read_text()
        self.assertNotIn("workflow_call:", recovery)
        self.assertIn("workflows: [Courts completion watchdog]", recovery)
        self.assertIn("github.event.workflow_run.head_branch == 'main'", recovery)
        self.assertIn("github.event.workflow_run.conclusion == 'failure'", recovery)
        self.assertIn("auto-recover --execute", recovery)
        self.assertNotIn("secrets.GITHUB_PAT", watchdog)
        self.assertIn("inline-session-policy:", watchdog)
        self.assertNotIn("s3:PutObject", watchdog)
        self.assertNotIn("ecs:RunTask", watchdog)
        self.assertIn("if: ${{ !cancelled() }}", watchdog)
        self.assertLess(
            smoke.index("check_courts_freshness.py"),
            smoke.index("- name: Report successful external heartbeat"),
        )
        heartbeat_step = smoke.split("- name: Report successful external heartbeat", 1)[1]
        self.assertNotIn("if:", heartbeat_step)

    def test_scheduler_deploy_prevents_overlapping_cron_machines(self) -> None:
        scheduler_config = (REPOSITORY_ROOT / "fly.scheduler.toml").read_text()
        recipes = (REPOSITORY_ROOT / "packages/api/just/api.just").read_text()

        self.assertIn('strategy = "immediate"', scheduler_config)
        self.assertIn("fly-deploy-scheduler: fly-assert-legacy-scheduler-stopped", recipes)
        self.assertIn("--strategy immediate --ha=false", recipes)
        self.assertIn("fly-assert-single-scheduler", recipes)
        scheduler_guard = recipes.split("fly-assert-single-scheduler:", maxsplit=1)[1].split(
            "# Deploy the scheduler", maxsplit=1
        )[0]
        self.assertIn("scheduler_start_timeout_seconds=120", scheduler_guard)
        self.assertIn("scheduler_start_poll_seconds=5", scheduler_guard)
        self.assertIn('if type == "array" then length', scheduler_guard)
        self.assertNotIn("cron_machines=", scheduler_guard)
        total_guard = scheduler_guard.index('if [ "$total" -gt 1 ]')
        process_group_guard = scheduler_guard.index('if [ "$process_group" != "cron" ]')
        self.assertLess(total_guard, process_group_guard)
        self.assertIn("created|creating|starting|restarting|updating|replacing", scheduler_guard)
        self.assertIn(
            "stopping|stopped|suspending|suspended|failed|destroying|destroyed",
            scheduler_guard,
        )
        started_case = scheduler_guard.index("started) \\")
        success_exit = scheduler_guard.index("exit 0", started_case)
        self.assertEqual(scheduler_guard.count("exit 0"), 1)
        self.assertLess(started_case, success_exit)
        self.assertIn("Machine entered unexpected state", scheduler_guard)
        self.assertEqual(scheduler_guard.count('="$(jq -er'), 3)
        self.assertEqual(scheduler_guard.count('<<< "$machine_list")" || {'), 3)
        self.assertIn(
            'if [ "$elapsed_seconds" -ge "$scheduler_start_timeout_seconds" ]',
            scheduler_guard,
        )
        self.assertIn('flyctl secrets unset GITHUB_PAT --app "{{ fly_api_app }}"', recipes)

    def test_deployment_docs_put_reader_before_scheduler_and_token_removal(self) -> None:
        for relative_path in ("README.md", "packages/api/README.md"):
            with self.subTest(path=relative_path):
                source = (REPOSITORY_ROOT / relative_path).read_text()
                deployment = source.split("## Deployment (Fly.io)", maxsplit=1)[1]
                api_deploy = deployment.index("just fly-deploy-api")
                scheduler_deploy = deployment.index("just fly-deploy-scheduler")
                token_removal = deployment.index("just fly-remove-legacy-api-token")

                self.assertLess(deployment.index("EXPECT_ATOMIC_RELEASE=false"), api_deploy)
                self.assertLess(deployment.index("public/downloads/manifest.json"), api_deploy)
                self.assertLess(api_deploy, scheduler_deploy)
                self.assertLess(scheduler_deploy, token_removal)
                self.assertIn("legacy-backed", deployment)
                self.assertIn("1 GB", deployment)


if __name__ == "__main__":
    unittest.main()


class UbuntuUpdateContracts(unittest.TestCase):
    def test_updater_dispatches_every_gate_when_pr_events_are_suppressed(self):
        source = (WORKFLOWS / "ubuntu-snapshot-update.yml").read_text()
        fallback = source.split('if [[ "$HAS_UPDATE_TOKEN" != true ]]; then', 1)[1]
        for workflow in (
            "etl-quality.yml",
            "config-quality.yml",
            "api-quality.yml",
            "frontend-quality.yml",
            "security-quality.yml",
        ):
            self.assertIn(workflow, fallback)
        self.assertIn("dependabot-auto-merge.yml --ref main", source)
        self.assertNotIn("gh pr merge", source)
        self.assertNotIn("--force-with-lease", source)

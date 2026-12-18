"""Verify the trusted main-branch policy status for one Chrome update."""

import os
import re
import time

from dependabot_policy import CONTEXT, api, validate_identity

WORKFLOW = "dependabot-auto-merge.yml"


def verify_policy(repository, number, head, base):
    repo = f"repos/{repository}"
    pr = api(f"{repo}/pulls/{number}")
    validate_identity(pr, repository, head)
    if (
        pr["state"] != "open"
        or pr["base"]["sha"] != base
        or pr["head"]["repo"]["full_name"] != repository
        or pr["head"]["ref"] != "automation/chrome-stable"
    ):
        raise ValueError("Chrome pull request or base changed during validation")

    # Configuration CI normally starts the policy on main. Its workflow SHA
    # is the base, while the required commit status belongs to the PR head.
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    prefix = f"{server}/{repository}/actions/runs/"
    for attempt in range(60):
        statuses = api(f"{repo}/commits/{head}/statuses?per_page=100")
        latest = next((s for s in statuses if s["context"] == CONTEXT), None)
        if latest is None:
            # Built-in-token PRs may have no pull_request event. Dispatch once,
            # and still require the resulting status on this exact candidate.
            if attempt == 0:
                api(
                    f"{repo}/actions/workflows/{WORKFLOW}/dispatches",
                    {"ref": "main", "inputs": {"pull_request_number": str(number)}},
                )
        else:
            match = re.fullmatch(re.escape(prefix) + r"([1-9][0-9]*)", latest["target_url"] or "")
            if not match or latest["creator"]["id"] != 41898282:
                raise ValueError("Unexpected source of the dependency merge policy status")
            if latest["state"] not in {"pending", "success"}:
                raise RuntimeError(f"Dependency merge policy failed: {latest['target_url']}")
            run = api(f"{repo}/actions/runs/{match[1]}")
            if (
                run["path"] != f".github/workflows/{WORKFLOW}"
                or run["event"] not in {"workflow_run", "workflow_dispatch"}
                or run["head_branch"] != "main"
                or run["head_sha"] != base
                or run["head_repository"]["full_name"] != repository
            ):
                raise ValueError("Dependency merge policy did not run on the tested main commit")
            if run["status"] == "completed" and run["conclusion"] != "success":
                raise RuntimeError(f"Dependency merge policy did not pass: {latest['target_url']}")
            # GitHub can publish the completed run and the commit status separately.
            if run["status"] == "completed" and latest["state"] == "success":
                print(f"Verified {CONTEXT} for {head} from {latest['target_url']}")
                return
        time.sleep(10)
    raise TimeoutError(f"Missing successful {CONTEXT} for {head}")


if __name__ == "__main__":
    verify_policy(
        os.environ["GITHUB_REPOSITORY"],
        int(os.environ["PR_NUMBER"]),
        os.environ["EXPECTED_HEAD_SHA"],
        os.environ["EXPECTED_BASE_SHA"],
    )

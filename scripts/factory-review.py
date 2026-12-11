#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["markdown-it-py==4.2.0"]
# ///
"""Admit agent-authored pull requests to the Factory counterpart-review lane."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _load_pr_readiness():
    """The merge gate's own evaluator, loaded by path.

    `scripts/pr-readiness.py` is not an importable module name, and copying
    its rules here would create a second opinion about what "ready" means --
    the one thing a re-review gate must not have.
    """
    import importlib.util

    path = Path(__file__).resolve().parent / "pr-readiness.py"
    spec = importlib.util.spec_from_file_location("pr_readiness_for_review", path)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    sys.modules["pr_readiness_for_review"] = module
    spec.loader.exec_module(module)
    return module


pr_readiness = _load_pr_readiness()


def _load_review_state():
    import importlib.util

    name = "factory_review_state"
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


review_state = _load_review_state()


# Recusal, and the only thing an author label still decides. A persona must not
# review its own work, and when that work lands under a login other than the
# persona's own app the label is the only signal that says whose it is.
AUTHOR_REVIEWERS = {
    "author:april": "plat",
    "author:plat": "april",
}
# Suppresses review on a pull request that does not want one. An opt-out, because
# an opt-in is a gate someone forgets: an unlabelled pull request used to be
# skipped silently, which is the failure this default reverses.
SKIP_REVIEW_LABEL = "skip-review"
# Admits a fork pull request into the review lane. Applying it takes write access,
# which is the point: it is a person with commit rights vouching for the diff.
#
# Deliberately not `safe-to-run-agent`: that one fires the mention executor on
# `pull_request: labeled` and is deleted once consumed, so a fork admitted with it
# would trigger an unrelated lane and lose its admission on the next push.
FORK_ADMISSION_LABEL = "safe-to-review-fork"
REVIEWER_BOTS = {
    "april": "april-clearwater[bot]",
    "plat": "workspace-agents[bot]",
}
PLATFORM_PREFIXES = (".github/", "infra/")
DEFAULT_DAILY_REVIEW_CAP = 12
# The daily cap counts posted reviews; a crash loop (retries that never post a
# review, see #1179) would otherwise run unbounded. This is a hard ceiling on
# raw run attempts (GITHUB_RUN_ATTEMPT, i.e. `gh run rerun`), independent of
# outcome -- NOT a hard ceiling on model invocations. Since #1179, one raw
# attempt's review step (run-contributor.py's run_action_phase) can itself
# retry once internally on a transient failure, so a single counted attempt
# can now cost up to 2 Claude invocations rather than 1. That in-process
# retry is invisible here by design (it happens inside one workflow step, so
# it can't be observed via run_attempt or double-count the review budget
# below) -- but it does mean this multiplier's cost ceiling should be read as
# "up to 2x raw attempts" worth of model spend, not raw attempts alone.
RUNAWAY_CAP_MULTIPLIER = 3
# The step that actually posts a review, keyed by job name. Checking this
# step's own conclusion (not the job's, and not the overall run's) is what
# tells "a review was posted" apart from "the job trivially succeeded because
# the review step was skipped" (already-reviewed dedup, head changed after
# admission) or "an unrelated sibling job (e.g. telemetry) failed".
REVIEW_STEP_NAME_BY_JOB = {
    "april": "Run April counterpart review",
    "plat": "Run Plat counterpart review",
}
CLOSING_REFERENCE_RE = re.compile(
    r"(?im)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(?P<number>\d+)\b"
)


class FactoryReviewError(RuntimeError):
    """Raised when review admission cannot be evaluated safely."""


class GitHubClient:
    def __init__(self, repository: str, token: str, api_url: str = "https://api.github.com"):
        self.repository = repository
        self.token = token
        self.api_url = api_url.rstrip("/")

    def request(self, path: str) -> Any:
        request = urllib.request.Request(
            f"{self.api_url}{path}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "User-Agent": "workspaces-factory-review",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = response.read()
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise FactoryReviewError(
                f"GitHub API GET {path} failed with HTTP {error.code}: {detail}"
            ) from error
        except urllib.error.URLError as error:
            raise FactoryReviewError(f"GitHub API GET {path} failed: {error.reason}") from error
        return json.loads(body) if body else None

    def pull_request(self, number: int) -> dict[str, Any]:
        return dict(self.request(f"/repos/{self.repository}/pulls/{number}"))

    def pull_request_files(self, number: int) -> list[dict[str, Any]]:
        return self._paginated(f"/repos/{self.repository}/pulls/{number}/files")

    def pull_request_reviews(self, number: int) -> list[dict[str, Any]]:
        return self._paginated(f"/repos/{self.repository}/pulls/{number}/reviews")

    def pull_request_comments(self, number: int) -> list[dict[str, Any]]:
        return self._paginated(f"/repos/{self.repository}/issues/{number}/comments")

    def workflow_runs_on(self, workflow: str, day: str) -> list[dict[str, Any]]:
        runs: list[dict[str, Any]] = []
        page = 1
        while True:
            query = urllib.parse.urlencode(
                {"created": day, "per_page": 100, "page": page}
            )
            payload = dict(
                self.request(
                    f"/repos/{self.repository}/actions/workflows/{workflow}/runs?{query}"
                )
            )
            batch = list(payload.get("workflow_runs") or [])
            runs.extend(dict(run) for run in batch)
            if len(batch) < 100:
                return runs
            page += 1

    def workflow_run_jobs(self, run_id: int) -> list[dict[str, Any]]:
        payload = dict(self.request(f"/repos/{self.repository}/actions/runs/{run_id}/jobs"))
        return [dict(job) for job in payload.get("jobs") or []]

    def workflow_run(self, run_id: int) -> dict[str, Any]:
        return dict(self.request(f"/repos/{self.repository}/actions/runs/{run_id}"))

    def _paginated(self, path: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            separator = "&" if "?" in path else "?"
            batch = list(self.request(f"{path}{separator}per_page=100&page={page}"))
            items.extend(dict(item) for item in batch)
            if len(batch) < 100:
                return items
            page += 1


@dataclass(frozen=True)
class ReviewDecision:
    action: str
    reason: str
    reviewer: str = ""


def label_names(pull_request: dict[str, Any]) -> set[str]:
    return {
        str(label.get("name", ""))
        for label in pull_request.get("labels", []) or []
        if isinstance(label, dict) and label.get("name")
    }


def author_label(pull_request: dict[str, Any]) -> str | None:
    labels = sorted(label for label in label_names(pull_request) if label.startswith("author:"))
    if len(labels) != 1:
        return None
    return labels[0]


def mostly_platform_files(files: list[dict[str, Any]]) -> bool:
    paths = [str(item.get("filename") or "") for item in files]
    if not paths:
        return False
    platform_count = sum(path.startswith(PLATFORM_PREFIXES) for path in paths)
    return platform_count > len(paths) / 2


def counterpart_reviewer(author: str, files: list[dict[str, Any]]) -> str | None:
    """The reviewer a persona's own author label demands, or `None` for every
    other label. Recusal only; `route_reviewer` is what callers want."""
    return AUTHOR_REVIEWERS.get(author)


def route_reviewer(pull_request: dict[str, Any], files: list[dict[str, Any]]) -> str:
    """Who reviews this pull request. Always someone.

    The surface decides it — platform diffs to plat, everything else to april —
    and an `author:april`/`author:plat` label overrides that to keep a persona
    off its own work. No other label participates. Routing by label was the same
    answer the diff already gave for every generalist author, and its one real
    effect was that a pull request nobody had labelled got no review at all.
    """
    author = author_label(pull_request)
    if author is not None:
        counterpart = counterpart_reviewer(author, files)
        if counterpart is not None:
            return counterpart
    return "plat" if mostly_platform_files(files) else "april"


def head_is_on_this_repository(pull_request: dict[str, Any]) -> bool:
    """Whether the head branch lives in the repository being reviewed.

    Pushing a branch here takes write access, so a same-repository head is
    evidence the author had commit rights when they pushed it. A fork head is
    evidence of nothing — this repository is public and anyone may open one.

    `author_association` is deliberately not consulted: apps that legitimately
    push branches here report `NONE` or `CONTRIBUTOR`, so requiring an
    association would refuse the factory's own pull requests.
    """
    head_repository = str(((pull_request.get("head") or {}).get("repo") or {}).get("full_name") or "")
    base_repository = str(((pull_request.get("base") or {}).get("repo") or {}).get("full_name") or "")
    if not head_repository or not base_repository:
        return False
    return head_repository.casefold() == base_repository.casefold()


def admitted_for_review(pull_request: dict[str, Any]) -> bool:
    """Whether this pull request may enter the review lane at all.

    One definition, because both the event-driven lane and the daily reconcile
    sweep ask it and a security gate written twice is a security gate that drifts.
    """
    if not head_is_on_this_repository(pull_request):
        return FORK_ADMISSION_LABEL in label_names(pull_request)
    return True


def reviewed_any_head(reviews: list[dict[str, Any]], *, reviewer: str) -> bool:
    """Whether this reviewer has ever submitted a verdict on this pull request."""
    expected_login = REVIEWER_BOTS[reviewer].casefold()
    return any(
        str((review.get("user") or {}).get("login") or "").casefold() == expected_login
        and str(review.get("state") or "").upper() != "COMMENTED"
        for review in reviews
    )


def latest_review_by(
    reviews: list[dict[str, Any]],
    *,
    reviewer: str,
    head_sha: str,
    as_of: str = "",
) -> dict[str, Any] | None:
    """The reviewer's most recent submitted verdict on this exact head.

    `COMMENTED` reviews are skipped: on GitHub they never replace a reviewer's
    standing verdict, so they must not replace it here either.

    Ties break towards the later element. `submitted_at` has one-second
    resolution and the API returns reviews chronologically, so on a tie the
    list order is the only thing that still knows which came second -- and
    `max` alone would answer with the first.

    `as_of`, when given, excludes anything submitted after that ISO 8601
    timestamp (#1552): live state answers "what is standing right now",
    which is the wrong question for a run deciding what *it* was admitted to
    answer, because "right now" keeps moving while the run itself is still on
    the runner. Comparing as plain strings is safe here only because GitHub
    always returns `submitted_at` in this one zero-padded `...Z` form.
    """
    expected_login = REVIEWER_BOTS[reviewer].casefold()
    mine = [
        review
        for review in reviews
        if str((review.get("user") or {}).get("login") or "").casefold() == expected_login
        and str(review.get("commit_id") or "") == head_sha
        and str(review.get("state") or "").upper() != "COMMENTED"
        and (not as_of or str(review.get("submitted_at") or "") <= as_of)
    ]
    if not mine:
        return None
    return max(
        enumerate(mine),
        key=lambda pair: (str(pair[1].get("submitted_at") or ""), pair[0]),
    )[1]


def standing_rejection_id(
    reviews: list[dict[str, Any]],
    *,
    reviewer: str,
    head_sha: str,
    as_of: str = "",
) -> int | None:
    """The id of the reviewer's standing CHANGES_REQUESTED verdict on this head.

    Two admissions answering one objection have this id in common, and it is
    also what tells them apart once either has answered it: posting a review
    replaces the standing verdict, so the id changes or disappears. Binding an
    admission to the id it set out to answer is what makes "exactly one fresh
    review" a mechanism rather than a hope -- a body edit and the Factory
    Revise dispatch that accompanies it both arrive, and the second one finds
    the objection already superseded (#1509).

    `as_of` bounds that binding to what was standing no later than the given
    moment, rather than whatever is standing live right now (#1552). Admission
    is not serialized -- only the reviewer jobs are -- so a second admission
    can run well after the first reviewer has already posted a fresh verdict
    answering the very objection this run was also dispatched for. Binding
    live would pick up that fresh verdict and think it is the one *this* run
    was asked to answer; its preflight then finds that wrong verdict still
    standing and reviews again. Passing the run's own trigger time here (the
    one fact unaffected by how long admission itself took to execute) recovers
    the verdict that was actually standing when this run was dispatched.
    """
    standing = latest_review_by(reviews, reviewer=reviewer, head_sha=head_sha, as_of=as_of)
    if standing is None or str(standing.get("state") or "").upper() != "CHANGES_REQUESTED":
        return None
    identifier = standing.get("id")
    if not isinstance(identifier, int) or identifier <= 0:
        # Fail closed rather than returning None: None means "nothing standing
        # to bind to", which omits the guard entirely. A standing rejection
        # whose id we cannot read is the one case where that silence would be
        # wrong, so it stops the run instead of quietly permitting a second
        # review of the same objection.
        raise FactoryReviewError(
            "the standing changes-requested review has no usable id, so this "
            "review cannot be bound to the verdict it answers"
        )
    return identifier


def stale_review_refreshable(
    pull_request: dict[str, Any],
    files: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    *,
    reviewer: str,
    head_sha: str,
) -> bool:
    """Whether a standing CHANGES_REQUESTED deserves a fresh look at this head.

    A review can object to the PR body -- a missing Mergeability block, an
    evidence line still `[pending-ci]`, a `blocked:` label -- and the fix for
    that moves no commit. `dismiss_stale_reviews_on_push` only fires on push
    and the reviewer never re-runs, so the objection stays blocking after it
    has been satisfied (#1102, then #1377).

    The test is the readiness gate itself, run here against live PR state,
    rather than "someone edited the body": an edit is not evidence that the
    objection was addressed, and could as easily have added a blocker. Sharing
    scripts/pr-readiness.py with the check that actually gates the merge is
    what keeps this from becoming a second, drifting opinion about what ready
    means.

    Fail-closed on both halves: the reviewer's latest verdict on this exact
    head must still be CHANGES_REQUESTED, and readiness must now pass.
    """
    standing = latest_review_by(reviews, reviewer=reviewer, head_sha=head_sha)
    if standing is None or str(standing.get("state") or "").upper() != "CHANGES_REQUESTED":
        return False
    paths = [str(item.get("filename") or "") for item in files]
    return pr_readiness.evaluate(pull_request, paths).ok


def reviewed_head(
    reviews: list[dict[str, Any]],
    *,
    reviewer: str,
    head_sha: str,
) -> bool:
    expected_login = REVIEWER_BOTS[reviewer].casefold()
    return any(
        str((review.get("user") or {}).get("login") or "").casefold() == expected_login
        and str(review.get("commit_id") or "") == head_sha
        for review in reviews
    )


def linked_issue_number(pull_request: dict[str, Any]) -> int | None:
    match = CLOSING_REFERENCE_RE.search(str(pull_request.get("body") or ""))
    return int(match.group("number")) if match else None


def parse_daily_cap(value: str | None) -> int:
    raw = (value or str(DEFAULT_DAILY_REVIEW_CAP)).strip()
    try:
        cap = int(raw)
    except ValueError as error:
        raise FactoryReviewError(
            f"FACTORY_REVIEW_DAILY_CAP must be a positive integer, got {raw!r}"
        ) from error
    if cap <= 0:
        raise FactoryReviewError("FACTORY_REVIEW_DAILY_CAP must be a positive integer")
    return cap


def parse_runaway_cap(value: str | None, daily_cap: int) -> int:
    raw = (value or "").strip()
    if not raw:
        return daily_cap * RUNAWAY_CAP_MULTIPLIER
    try:
        cap = int(raw)
    except ValueError as error:
        raise FactoryReviewError(
            f"FACTORY_REVIEW_RUNAWAY_CAP must be a positive integer, got {raw!r}"
        ) from error
    if cap <= 0:
        raise FactoryReviewError("FACTORY_REVIEW_RUNAWAY_CAP must be a positive integer")
    return cap


def count_daily_run_attempts(
    runs: list[dict[str, Any]],
    current_run_id: str,
    current_run_attempt: int = 1,
) -> int:
    """Count raw execution attempts today, including retries and failures.

    A first-attempt run whose jobs were all skipped by their `if:` is not an
    attempt. No step ran, so it cannot be part of a crash loop and it spent
    nothing -- only a failure or a real execution is evidence of either. This
    matters since #1509: the signal lane filters title-only, base-branch and
    draft-body `edited` events at the job level, and a
    `workflow_run` record is created for the filtered signal whatever its
    conclusion, so ordinary title edits would otherwise walk this ceiling and
    refuse the lane's real reviews for the rest of the UTC day.

    Only the first attempt, because `conclusion` and `run_attempt` describe
    different things: the conclusion is the latest attempt's, the count is
    cumulative. A rerun that skips everything -- the kill switch flipped
    between attempts, say -- would otherwise erase an earlier attempt that
    really did run. A rerun is deliberate, so counting the whole run is the
    safe direction, and nobody reruns a signal that was filtered.
    """
    attempts_by_run = {
        str(run["id"]): max(1, int(run.get("run_attempt") or 1))
        for run in runs
        if isinstance(run, dict)
        and run.get("id") is not None
        and not (
            str(run.get("conclusion") or "").casefold() == "skipped"
            and max(1, int(run.get("run_attempt") or 1)) == 1
        )
    }
    if current_run_id:
        attempts_by_run[current_run_id] = max(
            attempts_by_run.get(current_run_id, 0),
            current_run_attempt,
        )
    return sum(attempts_by_run.values())


def review_was_posted(jobs: list[dict[str, Any]]) -> bool:
    for job in jobs:
        if not isinstance(job, dict):
            continue
        expected_step = REVIEW_STEP_NAME_BY_JOB.get(str(job.get("name") or ""))
        if expected_step is None:
            continue
        for step in job.get("steps") or []:
            if not isinstance(step, dict):
                continue
            if (
                str(step.get("name") or "") == expected_step
                and str(step.get("conclusion") or "").casefold() == "success"
            ):
                return True
    return False


def count_unproductive_attempts(
    runs: list[dict[str, Any]],
    produced_by_run: dict[str, bool],
    current_run_id: str,
    current_run_attempt: int = 1,
) -> int:
    """Raw attempts today that ended without posting anything.

    Once the daily budget is spent, every further trigger dies at the admit
    gate for free -- and it is those refusals that walk the raw-attempt
    counter to the runaway ceiling. This is how many of them there were, so
    the ceiling's message can say so.
    """
    productive = [
        run
        for run in runs
        if isinstance(run, dict)
        and run.get("id") is not None
        and produced_by_run.get(str(run["id"]), False)
    ]
    return count_daily_run_attempts(
        runs, current_run_id, current_run_attempt
    ) - count_daily_run_attempts(productive, "")


def runaway_guard_reason(
    *,
    raw_attempts: int,
    runaway_cap: int,
    budget: int,
    daily_cap: int,
    unproductive_attempts: int,
    lane_noun: str,
) -> str:
    """Why the raw-attempt ceiling was reached, named for the cause.

    One ceiling, two situations. A crash loop (#1179) posts nothing, so it
    never spends budget and this ceiling is the only thing that can stop it.
    But once the daily budget *is* spent, ordinary trigger volume walks the
    same counter to the same ceiling with every attempt refused at the admit
    gate -- healthy backpressure, self-clearing at 00:00Z.

    Reporting the second as "possible crash loop" points the reader at a
    fault that does not exist: on 2026-08-08 two agents diagnosed the runaway
    cap as the defect and proposed raising it, which would have unblocked
    nothing, since execution would clear this ceiling only to be refused by
    the budget check below (#1271; specimen #1487, run 33382299160).

    The budget being over cap is the discriminator rather than "did anything
    post today", because a crash loop's runs conclude without posting and so
    release their claim -- it cannot present as an exhausted budget, even on
    a day that posted reviews before it started.
    """
    exceeded = (
        f"daily runaway guard of {runaway_cap} run attempts is exceeded "
        f"({raw_attempts} run attempts)"
    )
    if budget <= daily_cap:
        return f"{exceeded} -- possible crash loop"
    return (
        f"{exceeded} -- budget exhaustion, not a crash loop: the daily {lane_noun} "
        f"cap of {daily_cap} is exhausted ({budget} posted or in-flight today) and "
        f"the {unproductive_attempts} attempts refused since walked the count past "
        "the ceiling; both counters reset at 00:00Z UTC"
    )


def count_daily_review_budget(
    runs: list[dict[str, Any]],
    review_posted_by_run: dict[str, bool],
    current_run_id: str,
) -> int:
    """Count runs today that hold a claim on the review budget.

    A posted review holds its claim permanently. A run still in progress
    holds a provisional claim -- this is what stops a burst of concurrent
    triggers (one per PR) from all being admitted before any of them
    resolve, since none would yet show as a posted review. A run that
    finishes without posting a review (skipped admission, or a crash)
    releases its claim and drops out of the count -- this is what stops a
    crash loop from permanently consuming budget it never spent.
    """
    runs_by_id = {
        str(run["id"]): run
        for run in runs
        if isinstance(run, dict) and run.get("id") is not None
    }
    run_ids = set(runs_by_id) | ({current_run_id} if current_run_id else set())

    def holds_claim(run_id: str) -> bool:
        if review_posted_by_run.get(run_id, False):
            return True
        if run_id == current_run_id:
            return True
        status = str((runs_by_id.get(run_id) or {}).get("status") or "")
        return status != "completed"

    return sum(1 for run_id in run_ids if holds_claim(run_id))


def authorize_execution(
    client: GitHubClient,
    daily_cap: int,
    runaway_cap: int,
    current_run_id: str,
    current_run_attempt: int,
) -> None:
    day = datetime.now(UTC).date().isoformat()
    runs = client.workflow_runs_on("factory-review-execute.yml", day)

    raw_attempts = count_daily_run_attempts(runs, current_run_id, current_run_attempt)

    # Deliberately not filtered by the run's overall conclusion: an unrelated
    # sibling job (e.g. telemetry) failing must not erase a review that the
    # april/plat job actually posted.
    review_posted_by_run = {
        str(run["id"]): review_was_posted(client.workflow_run_jobs(run["id"]))
        for run in runs
        if isinstance(run, dict) and run.get("id") is not None
    }
    review_budget = count_daily_review_budget(runs, review_posted_by_run, current_run_id)

    # Both counters print before either check, so a failure at either one
    # carries the other's number -- run 33382299160's log stopped at the raw
    # count and never showed the budget that explained it (#1271).
    print(f"Factory review raw attempt count: {raw_attempts}/{runaway_cap}")
    print(f"Factory review execution budget: {review_budget}/{daily_cap}")

    # A crash loop (#1179) never posts a review, so the budget check below
    # never sees it -- this hard ceiling on raw attempts is what actually
    # stops it from retrying forever, and so it still fires first whatever
    # the budget says. The budget is only computed earlier, to name which of
    # the ceiling's two situations this is; neither threshold moves.
    if raw_attempts > runaway_cap:
        raise FactoryReviewError(
            runaway_guard_reason(
                raw_attempts=raw_attempts,
                runaway_cap=runaway_cap,
                budget=review_budget,
                daily_cap=daily_cap,
                unproductive_attempts=count_unproductive_attempts(
                    runs, review_posted_by_run, current_run_id, current_run_attempt
                ),
                lane_noun="review",
            )
        )
    if review_budget > daily_cap:
        raise FactoryReviewError(
            f"daily review cap of {daily_cap} is exceeded "
            f"({review_budget} posted or in-flight reviews today)"
        )


def evaluate_review(
    pull_request: dict[str, Any],
    files: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    *,
    force: bool,
    stale_refresh: bool = False,
    require_stale_refresh: bool = False,
    preparation_pending: bool = False,
) -> ReviewDecision:
    if str(pull_request.get("state") or "").casefold() != "open":
        return ReviewDecision("skip", "pull request is not open")
    labels = label_names(pull_request)
    if SKIP_REVIEW_LABEL in labels:
        return ReviewDecision("skip", f"review suppressed by the {SKIP_REVIEW_LABEL} label")
    # The trust boundary, and the reason this is not simply "review everything".
    # A review reads the diff and writes to the pull request under a reviewer app's
    # token, so admitting an arbitrary fork would spend the review budget on anyone
    # who asks and would put text a stranger wrote in front of an agent that can
    # post. A fork enters only when someone with write access vouches for it.
    if not admitted_for_review(pull_request):
        return ReviewDecision(
            "skip",
            f"pull request head is not on this repository; apply {FORK_ADMISSION_LABEL} to admit it",
        )
    reviewer = route_reviewer(pull_request, files)
    pull_request_author = str((pull_request.get("user") or {}).get("login") or "").casefold()
    if pull_request_author == REVIEWER_BOTS[reviewer].casefold():
        return ReviewDecision("skip", f"{reviewer} cannot review its own pull request")
    head_sha = str((pull_request.get("head") or {}).get("sha") or "")
    if not head_sha:
        return ReviewDecision("skip", "pull request has no head SHA")
    # A draft gets the first read and then goes quiet. The point of drafting is to
    # keep working, and a review per push while the shape is still moving spends
    # budget on code the author has not finished arguing with. Marking it ready
    # fires `ready_for_review`, which brings the per-push cadence back.
    if bool(pull_request.get("draft")) and not force and reviewed_any_head(reviews, reviewer=reviewer):
        return ReviewDecision("skip", f"{reviewer} already reviewed this draft")
    # A body edit answers a standing rejection (#1509), or retries a trusted
    # preparation failure that submitted no review. The latter still goes
    # through the runtime's prepared-input retry guard before any model runs.
    # Without either requirement the edit would fall
    # through to the dedup below, which passes whenever nothing was reviewed on
    # this head -- so every body edit on every open pull request would buy a
    # review. `stale_refresh` is the same live re-derivation the Evidence
    # Verify lane's request goes through; this only makes it mandatory. `force`
    # still overrides, as it does the draft and dedup skips below: the owner's
    # dispatch reviews outright, whatever else is asking.
    if require_stale_refresh and not force and not stale_refresh and not preparation_pending:
        return ReviewDecision(
            "skip", "body edit has no standing changes-requested verdict or unavailable preparation to answer"
        )
    if (
        not force
        and not stale_refresh
        and reviewed_head(reviews, reviewer=reviewer, head_sha=head_sha)
    ):
        return ReviewDecision("skip", f"{reviewer} already reviewed head {head_sha}")
    return ReviewDecision("review", f"route to {reviewer}", reviewer)


def preparation_pending_for_head(
    comments: list[dict[str, Any]], *, head_sha: str, pr_number: int, reviewer: str,
) -> bool:
    """A prior trusted preparation failure permits re-preparation on a body edit.

    This admits no model work: the runtime's prepared-input retry gate still pauses
    unchanged failures. It lets new evidence repair a never-submitted review.
    """
    receipts = [
        (comment.get("id", 0), review_state.preparation_from_comment(
            comment, expected_head=head_sha, pr_number=pr_number, reviewer=reviewer
        )) for comment in comments
        if type(comment.get("id")) is int and comment["id"] > 0
    ]
    receipts = [(identifier, receipt) for identifier, receipt in receipts if receipt is not None]
    return bool(receipts) and max(receipts, key=lambda pair: pair[0])[1]["status"] == "unavailable"


def write_output(name: str, value: str) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT", "")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")
    else:
        print(f"{name}={value}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--pr", type=int)
    target.add_argument("--authorize", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument(
        "--refresh-stale-review",
        action="store_true",
        help=(
            "Consider re-reviewing a head this reviewer already reviewed, when "
            "their standing verdict is CHANGES_REQUESTED and the readiness gate "
            "now passes. Requested by the Evidence Verify lane; re-derived here "
            "from live PR state."
        ),
    )
    parser.add_argument(
        "--body-edit-review",
        action="store_true",
        help=(
            "This run was triggered by a pull request body edit. Consider "
            "re-reviewing a head this reviewer already reviewed, exactly as "
            "--refresh-stale-review does, or recheck a trusted unavailable "
            "preparation receipt on this head. The runtime still suppresses "
            "unchanged preparation failures before invoking the reviewer."
        ),
    )
    parser.add_argument("--expected-head", default="")
    parser.add_argument("--expected-reviewer", choices=sorted(REVIEWER_BOTS))
    parser.add_argument(
        "--expected-standing-review",
        default="",
        help=(
            "The id of the standing CHANGES_REQUESTED verdict this run was "
            "admitted to answer. Skip if it is no longer the standing one: "
            "another admission answering the same objection got there first."
        ),
    )
    return parser.parse_args()


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise FactoryReviewError(f"{name} is required")
    return value


def run_trigger_time(client: GitHubClient) -> str:
    """When this workflow run itself was created, not when this step got to run.

    Admission and preflight both execute inside the same GitHub Actions run
    (one `GITHUB_RUN_ID`), so both calls recover the same timestamp -- one
    unaffected by queueing or by how long a concurrent reviewer job takes to
    post (#1552). Absent outside of Actions (tests, local runs), which keeps
    `standing_rejection_id`'s `as_of` unset and the binding exactly as it was
    before this existed.
    """
    run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    if not run_id:
        return ""
    return str(client.workflow_run(int(run_id)).get("created_at") or "")


def main() -> int:
    args = parse_args()
    client = GitHubClient(
        require_env("GITHUB_REPOSITORY"),
        require_env("GH_TOKEN"),
        os.environ.get("GITHUB_API_URL", "https://api.github.com"),
    )
    if args.authorize:
        daily_cap = parse_daily_cap(os.environ.get("FACTORY_REVIEW_DAILY_CAP"))
        runaway_cap = parse_runaway_cap(
            os.environ.get("FACTORY_REVIEW_RUNAWAY_CAP"), daily_cap
        )
        authorize_execution(
            client,
            daily_cap,
            runaway_cap,
            require_env("GITHUB_RUN_ID"),
            int(require_env("GITHUB_RUN_ATTEMPT")),
        )
        return 0

    assert args.pr is not None
    pull_request = client.pull_request(args.pr)
    files = client.pull_request_files(args.pr)
    reviews = client.pull_request_reviews(args.pr)
    head_sha = str((pull_request.get("head") or {}).get("sha") or "")
    stale_refresh = False
    preparation_pending = False
    # Two callers ask the same question of live state. The Evidence Verify
    # lane asks permissively (#1379); a body edit asks and is bound by the
    # answer (#1509).
    if (args.refresh_stale_review or args.body_edit_review) and head_sha:
        reviewer = route_reviewer(pull_request, files)
        stale_refresh = stale_review_refreshable(
            pull_request,
            files,
            reviews,
            reviewer=reviewer,
            head_sha=head_sha,
        )
        if not stale_refresh:
            print(
                    f"Factory review stale-refresh for #{args.pr}: declined "
                    "(no standing changes-requested verdict on this head, or the "
                    "readiness gate still fails)"
                )
        if args.body_edit_review and not stale_refresh:
            preparation_pending = preparation_pending_for_head(
                client.pull_request_comments(args.pr), head_sha=head_sha, pr_number=args.pr, reviewer=reviewer
            )
            if preparation_pending:
                print(f"Factory review preparation recovery for #{args.pr}: recheck the recorded unavailable preparation")
    decision = evaluate_review(
        pull_request,
        files,
        reviews,
        force=args.force,
        stale_refresh=stale_refresh,
        require_stale_refresh=args.body_edit_review,
        preparation_pending=preparation_pending,
    )
    if args.expected_head and args.expected_head != head_sha:
        decision = ReviewDecision("skip", "pull request head changed after admission")
    if (
        args.expected_reviewer
        and decision.action == "review"
        and args.expected_reviewer != decision.reviewer
    ):
        decision = ReviewDecision("skip", "counterpart route changed after admission")
    if args.expected_standing_review and decision.action == "review":
        current = standing_rejection_id(
            reviews, reviewer=decision.reviewer, head_sha=head_sha
        )
        if str(current or "") != args.expected_standing_review:
            decision = ReviewDecision(
                "skip", "the standing review this answers was already answered"
            )
    print(f"Factory review decision for #{args.pr}: {decision.action} ({decision.reason})")
    # Only the two paths that answer a rejection bind to one. The owner's
    # force is unconditional by definition: binding it would let a verdict
    # that moved between admission and preflight cancel the dispatch the
    # owner made precisely to override such things.
    standing_review = ""
    if (
        decision.action == "review"
        and decision.reviewer
        and not args.force
        and (args.body_edit_review or args.refresh_stale_review)
    ):
        standing_review = str(
            standing_rejection_id(
                reviews,
                reviewer=decision.reviewer,
                head_sha=head_sha,
                as_of=run_trigger_time(client),
            )
            or ""
        )
    write_output("matched", "true" if decision.action == "review" else "false")
    write_output("pr_number", str(args.pr))
    write_output("reviewer", decision.reviewer)
    write_output("head_sha", head_sha)
    write_output("standing_review", standing_review)
    write_output("linked_issue", str(linked_issue_number(pull_request) or ""))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except FactoryReviewError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1) from error

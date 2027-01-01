#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Security policy tests for workflows, setup, and local runner surfaces.

Intent: keep open-source repo automation fail-closed by checking public
trigger secret isolation, GitHub App identity routing, CODEOWNERS ownership,
Lume password handling, pinned actions, and setup/mise trust boundaries.
"""

from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
CODEX_ENVIRONMENT = (REPO_ROOT / ".codex/environments/workspaces.toml").read_text()
assert 'script = "./scripts/setup --fast"' in CODEX_ENVIRONMENT

def mise_pin_refresher():
    """scripts/mise-pin-refresh.py, imported despite the hyphens in its name.

    The guard reads the refresher's own PIN_SITES rather than restating it: two
    copies of that list could disagree, and a guard that disagrees with the tool
    it guards is worse than no guard.
    """
    spec = importlib.util.spec_from_file_location(
        "mise_pin_refresh", REPO_ROOT / "scripts" / "mise-pin-refresh.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SecurityHardeningTests(unittest.TestCase):
    def run_bash(self, script: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        merged_env = os.environ.copy()
        merged_env["REPO_ROOT"] = str(REPO_ROOT)
        if env:
            merged_env.update(env)
        return subprocess.run(
            ["bash", "-lc", script],
            cwd=REPO_ROOT,
            env=merged_env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_standalone_defaults_to_nat(self) -> None:
        result = self.run_bash(
            'source scripts/lib/lume-standalone-common.sh; printf "%s\\n%s\\n" "$LUME_STANDALONE_RUN_NETWORK" "$LUME_STANDALONE_PREPARE_NETWORK"'
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["nat", "nat"])

    def test_render_requires_guest_password(self) -> None:
        result = subprocess.run(
            ["./scripts/render-lume-unattended-config.sh", "config/lume/unattended/tahoe-workspaces-v26.yml"],
            cwd=REPO_ROOT,
            env={k: v for k, v in os.environ.items() if k not in {"LUME_GUEST_PASSWORD", "LUME_STANDALONE_SSH_PASSWORD"}},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Set LUME_GUEST_PASSWORD", result.stderr)

    def test_render_replaces_template_and_restricts_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = Path(tmpdir) / "rendered.yml"
            result = subprocess.run(
                [
                    "./scripts/render-lume-unattended-config.sh",
                    "config/lume/unattended/tahoe-workspaces-v26.yml",
                    str(output_path),
                ],
                cwd=REPO_ROOT,
                env={**os.environ, "LUME_GUEST_PASSWORD": "ExamplePasscode_1234"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(output_path.exists())
            rendered = output_path.read_text()
            self.assertIn("ExamplePasscode_1234", rendered)
            self.assertNotIn("__LUME_GUEST_PASSWORD__", rendered)
            self.assertEqual(stat.S_IMODE(output_path.stat().st_mode), 0o600)

    def test_agent_mentions_workflow_is_public_triage_only(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/agent-mention.yml").read_text()
        on_block, _ = workflow.split("\npermissions:\n", 1)
        for trigger in ("issue_comment:", "pull_request_review_comment:", "pull_request_review:", "issues:"):
            self.assertIn(trigger, on_block)
        self.assertIn("runs-on: ubuntu-latest", workflow)
        self.assertIn("@april-clearwater", workflow)
        self.assertNotIn("@april')", workflow)
        self.assertNotIn("@april' )", workflow)
        for secret_name in (
            "CLAUDE_CODE_OAUTH_TOKEN",
            "APRIL_PRIVATE_KEY",
            "WORKSPACE_AGENTS_PRIVATE_KEY",
            "EVIDENCE_UPLOAD_TOKEN",
        ):
            self.assertNotIn(secret_name, workflow)

    def test_codeowners_requires_fairchild_for_repo_and_control_paths(self) -> None:
        codeowners = (REPO_ROOT / ".github/CODEOWNERS").read_text()
        self.assertRegex(codeowners, r"(?m)^\*\s+@fairchild$")
        self.assertRegex(codeowners, r"(?m)^/\.github/\s+@fairchild$")

    def test_claude_workflow_stays_deleted(self) -> None:
        # Retired in #1166: dormant since March yet granting id-token: write with
        # no guard. The hardening property is now that it does not come back;
        # @claude mentions are handled by agent-mention.yml.
        self.assertFalse((REPO_ROOT / ".github/workflows/claude.yml").exists())

    def test_agent_executor_is_label_gated(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/agent-executor.yml").read_text()
        on_block, _ = workflow.split("\npermissions:\n", 1)
        self.assertIn("issues:", on_block)
        self.assertIn("pull_request:", on_block)
        self.assertIn("types: [labeled]", on_block)
        self.assertIn("safe-to-run-agent", workflow)
        self.assertIn("privileged_patch_approved:", workflow)
        self.assertIn("--allow-privileged-patches", workflow)
        self.assertIn("requested_agent == 'april-clearwater'", workflow)
        self.assertNotIn("requested_agent == 'april'", workflow)

    def test_public_content_agent_triggers_do_not_receive_privileged_secrets(self) -> None:
        privileged_secrets = (
            "CLAUDE_CODE_OAUTH_TOKEN",
            "ANTHROPIC_API_KEY",
            "APRIL_PRIVATE_KEY",
            "WORKSPACE_AGENTS_PRIVATE_KEY",
            "EVIDENCE_UPLOAD_TOKEN",
            "CODESPACES_WORKER_GITHUB_TOKEN",
        )
        public_content_triggers = (
            "issue_comment:",
            "pull_request_review_comment:",
            "pull_request_review:",
            "types: [opened, assigned]",
        )
        workflows_dir = REPO_ROOT / ".github/workflows"
        for wf in sorted(workflows_dir.glob("agent-*.yml")):
            workflow = wf.read_text()
            on_block = workflow.split("\npermissions:\n", 1)[0]
            if not any(trigger in on_block for trigger in public_content_triggers):
                continue
            for secret_name in privileged_secrets:
                self.assertNotIn(
                    secret_name,
                    workflow,
                    f"{wf.name} must not expose {secret_name} from public content triggers",
                )

    def test_all_actions_pinned_to_sha(self) -> None:
        """Every `uses:` reference to a third-party action must be pinned to a full SHA."""
        workflows_dir = REPO_ROOT / ".github/workflows"
        floating_refs: list[str] = []
        uses_pattern = re.compile(r"^\s*(?:-\s*)?uses:\s+(?!\./)(\S+)@(\S+)")
        for wf in sorted(workflows_dir.glob("*.yml")):
            for i, line in enumerate(wf.read_text().splitlines(), 1):
                m = uses_pattern.match(line)
                if not m:
                    continue
                ref = m.group(2)
                if not re.fullmatch(r"[0-9a-f]{40}", ref):
                    floating_refs.append(f"{wf.name}:{i}  {m.group(1)}@{ref}")
        self.assertEqual(
            floating_refs,
            [],
            "Actions with floating (non-SHA) refs found:\n" + "\n".join(floating_refs),
        )

    def assert_macos_targets_are_hosted(self, workflow: str, name: str) -> None:
        """Every macOS target in the workflow names a GitHub-hosted image.

        The property is hosted-vs-self-hosted, so the image version is not
        asserted: pinning it here would fail every runner-image bump while
        defending nothing.
        """
        targets = re.findall(r"(?m)^\s*runs-on:\s*(.+?)\s*$", workflow)
        self.assertTrue(targets, f"{name} declares no runs-on")
        macos_targets = [t for t in targets if "macos" in t.lower()]
        self.assertTrue(macos_targets, f"{name} declares no macOS runner")
        for target in macos_targets:
            self.assertRegex(
                target,
                r"^macos-(latest|\d+)(-(large|xlarge|intel))?$",
                f"{name} must run macOS work on a GitHub-hosted image, got {target!r}",
            )

    def test_pull_request_ci_uses_github_hosted_runner(self) -> None:
        """Untrusted PR code must not run on persistent self-hosted macOS runners."""
        workflow = (REPO_ROOT / ".github/workflows/ci.yml").read_text()
        self.assertIn("pull_request:", workflow)
        self.assert_macos_targets_are_hosted(workflow, "ci.yml")

    def test_ci_fallback_uses_github_hosted_runner(self) -> None:
        """Failed PR fallback must not execute untrusted commits on self-hosted runners."""
        workflow = (REPO_ROOT / ".github/workflows/ci-fallback.yml").read_text()
        self.assertIn("workflow_run:", workflow)
        self.assert_macos_targets_are_hosted(workflow, "ci-fallback.yml")
        self.assertNotIn("runs-on: [self-hosted, signing-host]", workflow)

    def test_release_workflow_does_not_export_secrets_job_wide(self) -> None:
        """Generated and notarization secrets must not be written into GITHUB_ENV."""
        workflow = (REPO_ROOT / ".github/workflows/release.yml").read_text()
        self.assertIn("::add-mask::$KEYCHAIN_PASSWORD", workflow)
        self.assertIn("environment: release-candidate", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertIn("publish-github-release:", workflow)
        self.assertIn("validate-published-release-assets:", workflow)
        self.assertIn("gh release download", workflow)
        self.assertIn("xcrun stapler validate", workflow)
        self.assertIn("spctl --assess", workflow)
        self.assertIn("APPLE_API_KEY_BASE64", workflow)
        self.assertIn("APPLE_API_KEY_ID", workflow)
        self.assertIn("APPLE_API_ISSUER_ID", workflow)
        self.assertIn("security delete-keychain \"$KEYCHAIN_PATH\"", workflow)
        self.assertIn("${CERT_PATH:-}", workflow)
        self.assertIn("${PROFILE_PATH:-}", workflow)
        self.assertIn("${APPLE_API_KEY_PATH:-}", workflow)
        self.assertIn("permissions:\n  contents: read", workflow)
        self.assertIn("permissions:\n      contents: write", workflow)
        for forbidden in (
            'echo "KEYCHAIN_PASSWORD=$KEYCHAIN_PASSWORD" >> "$GITHUB_ENV"',
            'echo "KEYCHAIN_PATH=$KEYCHAIN_PATH" >> "$GITHUB_ENV"',
            'echo "CODESIGN_KEYCHAIN_PATH=$KEYCHAIN_PATH" >> "$GITHUB_ENV"',
            'echo "PROVISIONING_PROFILE_PATH=$PROFILE_PATH" >> "$GITHUB_ENV"',
            'echo "APP_PASSWORD=$APPLE_APP_PASSWORD" >> "$GITHUB_ENV"',
            'echo "APPLE_ID=$APPLE_ID" >> "$GITHUB_ENV"',
            'echo "TEAM_ID=$APPLE_TEAM_ID" >> "$GITHUB_ENV"',
            'echo "APPLE_API_KEY_PATH=$API_KEY_PATH" >> "$GITHUB_ENV"',
            'echo "APPLE_API_KEY_ID=$APPLE_API_KEY_ID" >> "$GITHUB_ENV"',
            'echo "APPLE_API_ISSUER_ID=$APPLE_API_ISSUER_ID" >> "$GITHUB_ENV"',
        ):
            self.assertNotIn(forbidden, workflow)

    def test_release_workflow_never_bootstraps_mise_from_an_unpinned_source(self) -> None:
        """mise resolves the toolchain that builds the signed binary.

        The original rule was "fail closed, install it out of band", which held
        while release ran on a host we provisioned by hand. On an ephemeral
        hosted image nothing is installed out of band, so the invariant is
        restated rather than dropped: mise may be provisioned, but only from a
        SHA-pinned action, never from a package manager resolving whatever is
        current at release time.
        """
        workflow = (REPO_ROOT / ".github/workflows/release.yml").read_text()

        # Reading the public Sparkle feed with curl is a release check, not a
        # tool bootstrap. Only reject curl inside commands that provision mise.
        for unpinned in ("brew install mise", "mise.run", "| sh", "| bash"):
            self.assertNotIn(unpinned, workflow, f"unpinned mise bootstrap: {unpinned}")
        for job in yaml.safe_load(workflow)["jobs"].values():
            for step in job.get("steps", []):
                command = step.get("run", "")
                if "mise" in command:
                    self.assertNotIn("curl", command, "mise bootstrap must use its pinned action")

        self.assertRegex(
            workflow,
            r"uses: jdx/mise-action@[0-9a-f]{40}",
            "mise must come from a SHA-pinned action",
        )
        self.assertRegex(
            workflow, r"version: \d{4}\.\d+\.\d+", "the mise version itself must be pinned"
        )

    def test_mise_configs_keep_trust_surface_small(self) -> None:
        allowed = {
            REPO_ROOT / ".mise.toml",
            REPO_ROOT / "web/.mise.toml",
        }
        configs = {
            path
            for path in REPO_ROOT.rglob(".mise.toml")
            if "node_modules" not in path.parts and ".git" not in path.parts
        }
        self.assertEqual(configs, allowed)

        forbidden = re.compile(
            r"(?m)(^\s*\[(env|hooks)\]\s*$|trusted_config_paths|^\s*(yes|ci)\s*=\s*true\s*(#.*)?$|_[.](source|file)\s*=)"
        )
        for config in configs:
            body = config.read_text()
            self.assertIsNone(forbidden.search(body), config)

        root_mise = tomllib.loads((REPO_ROOT / ".mise.toml").read_text())
        self.assertTrue(root_mise["settings"]["lockfile"])

    def test_mise_lock_pins_zig_for_ci_platforms(self) -> None:
        lock_path = REPO_ROOT / "mise.lock"
        self.assertTrue(lock_path.exists())
        lock = tomllib.loads(lock_path.read_text())
        zig_entries = lock["tools"]["zig"]
        self.assertEqual(len(zig_entries), 1)
        zig = zig_entries[0]
        self.assertEqual(zig["version"], "0.17.0")
        self.assertEqual(zig["backend"], "core:zig")
        for platform in ("linux-x64", "macos-arm64"):
            entry = zig[f"platforms.{platform}"]
            self.assertRegex(entry["checksum"], r"^sha256:[a-f0-9]{64}$")
            self.assertTrue(entry["url"].startswith("https://"))

    # intent: guard
    def test_mise_installs_only_locked_checksummed_tools(self) -> None:
        settings = tomllib.loads((REPO_ROOT / ".mise.toml").read_text())["settings"]
        self.assertTrue(settings["lockfile"])
        self.assertTrue(settings["locked_require_checksum"])
        self.assertEqual(settings["minimum_release_age"], "7d")
        self.assertEqual(settings["disable_backends"], ["asdf", "vfox"])
        self.assertEqual(settings["lockfile_platforms"], ["macos-arm64", "linux-x64"])
        for workflow in ("ci.yml", "release.yml"):
            text = (REPO_ROOT / ".github/workflows" / workflow).read_text()
            self.assertIn('      MISE_LOCKED: "1"\n', text, workflow)

    def test_mise_invocations_are_locked_and_pinned(self) -> None:
        verify_mise = (REPO_ROOT / "scripts/verify-mise-security.sh").read_text()
        self.assertIn("MISE_EXPECTED_VERSION=\"v2026.12.18\"", verify_mise)
        self.assertIn("verify_locked_zig_exec", verify_mise)
        self.assertIn("github.com/repos/jdx/mise/releases/latest", verify_mise)
        self.assertIn("Authorization: Bearer $GITHUB_TOKEN", verify_mise)
        self.assertIn("SHASUMS256.txt", verify_mise)

        build_ghosttykit = (REPO_ROOT / "scripts/build-ghosttykit.sh").read_text()
        self.assertLess(
            build_ghosttykit.index('[[ -x "$HOMEBREW_ZIG_BIN" ]]'),
            build_ghosttykit.index('command -v mise >/dev/null 2>&1'),
            "build-ghosttykit must prefer Homebrew zig before the upstream mise Zig fallback",
        )
        self.assertIn('mise exec --locked "zig@$ZIG_VERSION" -- zig', build_ghosttykit)
        self.assertIn("MISE_CONFIG_FILE=$PROJECT_DIR/.mise.toml", build_ghosttykit)
        self.assertIn("MISE_CONFIG_ROOT=$PROJECT_DIR", build_ghosttykit)
        self.assertIn("MISE_IGNORED_CONFIG_PATHS=$HOME/.config/mise", build_ghosttykit)

        xcode_cloud_post_clone = (REPO_ROOT / "ci_scripts/ci_post_clone.sh").read_text()
        self.assertIn("brew install zig", xcode_cloud_post_clone)
        self.assertIn('homebrew_zig_bin="/opt/homebrew/opt/zig/bin/zig"', xcode_cloud_post_clone)
        self.assertIn("brew install uv", xcode_cloud_post_clone)
        self.assertIn("uv python install 3.11", xcode_cloud_post_clone)
        self.assertLess(
            xcode_cloud_post_clone.index('echo "stage=release-perf-runtime-probe"'),
            xcode_cloud_post_clone.index("./scripts/build-ghosttykit.sh"),
            "Xcode Cloud must prove the UV benchmark runtime before the expensive GhosttyKit build",
        )

        setup = (REPO_ROOT / "scripts/setup").read_text()
        self.assertIn('"$REPO_ROOT/.mise.toml"|"$REPO_ROOT/web/.mise.toml"', setup)
        self.assertIn('if [[ "$FAST" == "1" ]]', setup)
        self.assertIn("mise install --locked zig@0.17.0", setup)
        self.assertIn("MISE_IGNORED_CONFIG_PATHS=", setup)
        self.assertIn('-path "*/.pnpm-store" -prune', setup)
        self.assertNotIn("trust every checked-in project config", setup)

        conductor = json.loads((REPO_ROOT / "conductor.json").read_text())
        self.assertIn("./scripts/setup --fast", conductor["scripts"]["setup"])

        web_npmrc = (REPO_ROOT / "web/.npmrc").read_text()
        self.assertIn("enable-global-virtual-store=true", web_npmrc)

        sandbox = (REPO_ROOT / "web/src/lib/agent-runtime/vercel-sandbox.ts").read_text()
        # The pin lives in TS constants (single source of truth) that feed both
        # the install command and the base-snapshot fingerprint.
        self.assertIn('const MISE_VERSION = "v2026.12.18"', sandbox)
        self.assertIn(
            '"a893a2fe6f59886986587b6aaa982cd0d7f978eba68b30a5e0959ad564183438"',
            sandbox,
        )
        # The install command still wires the pinned constant and verifies it.
        self.assertIn("MISE_VERSION='${MISE_VERSION}'", sandbox)
        self.assertIn("sha256sum -c -", sandbox)
        self.assertNotIn("mise-latest-linux-x64", sandbox)

    def test_every_workflow_using_mise_action_is_registered_for_refresh(self) -> None:
        """A workflow cannot use mise-action without mise-pin-refresh.py knowing.

        release.yml pinned mise outside the refresher's roster. The pin aged,
        upstream pruned its release assets, and because the action resolves the
        version at run time rather than at pin time it surfaced as a 404 during
        a release (#1297). An unrefreshed pin is worse than no pin: it reads as
        deliberate while guaranteeing an eventual 404.
        """
        refresher = mise_pin_refresher()
        registered = {site for site, _ in refresher.PIN_SITES if site.startswith(".github/")}
        using = refresher.workflows_using_mise_action()

        self.assertTrue(using, "no jdx/mise-action steps found; has the action been renamed?")
        self.assertEqual(
            using - registered,
            set(),
            "these workflows use jdx/mise-action but are absent from "
            f"mise-pin-refresh.py's PIN_SITES, so nothing refreshes their pin: "
            f"{sorted(using - registered)}",
        )
        self.assertEqual(
            registered - using,
            set(),
            "mise-pin-refresh.py lists these workflows but they no longer use "
            f"jdx/mise-action, so --apply will abort: {sorted(registered - using)}",
        )

    def test_every_mise_action_step_carries_the_managed_version(self) -> None:
        """Counted, not parsed: one pinned `version:` per mise-action step.

        `version` is optional on jdx/mise-action and omitting it installs the
        latest release — an unpinned step no refresh can repair, because there
        is nothing to rewrite. Counting occurrences catches a second step that a
        search-near-the-action check walks straight past, and needs no YAML
        parse to do it.
        """
        refresher = mise_pin_refresher()
        verify_mise = (REPO_ROOT / "scripts/verify-mise-security.sh").read_text()
        managed = re.search(r'^MISE_EXPECTED_VERSION="v([^"]+)"', verify_mise, re.M).group(1)

        for site in sorted(refresher.workflows_using_mise_action()):
            text = (REPO_ROOT / site).read_text()
            steps = text.count(refresher.MISE_ACTION)
            pinned = text.count(f"version: {managed}")
            self.assertEqual(
                pinned,
                steps,
                f"{site} has {steps} jdx/mise-action step(s) but {pinned} line(s) reading "
                f"`version: {managed}`. Every step needs the managed version written plainly "
                "— unquoted, no trailing comment — so this count stays meaningful.",
            )

    def test_mise_security_workflow_runs_for_mise_changes(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/mise-security.yml").read_text()
        self.assertIn("name: Mise Security", workflow)
        self.assertIn("GITHUB_TOKEN: ${{ github.token }}", workflow)
        self.assertIn("scripts/verify-mise-security.sh", workflow)
        for expected_path in (
            ".mise.toml",
            "web/.mise.toml",
            "mise.lock",
            "scripts/setup",
            "scripts/build-ghosttykit.sh",
            "scripts/verify-mise-security.sh",
            "web/src/lib/agent-runtime/vercel-sandbox.ts",
        ):
            self.assertIn(expected_path, workflow)

    def test_release_workflow_publishes_and_validates_manifest_and_appcast_signature(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/release.yml").read_text()
        for expected in (
            "release-manifest.json",
            "scripts/verify-sparkle-appcast.swift",
            "scripts/release-manifest.sh generate",
            "scripts/release-manifest.sh validate",
            "COMMITTED_SPARKLE_PUBLIC_KEY",
            "SUPublicEDKey",
            "--sparkle-public-key \"$COMMITTED_SPARKLE_PUBLIC_KEY\"",
        ):
            self.assertIn(expected, workflow)

    def test_release_change_validator_covers_release_manifest_and_appcast_verifier(self) -> None:
        validator = (REPO_ROOT / "scripts/validate-release-changes.py").read_text()
        policy = (REPO_ROOT / "scripts/release_policy.py").read_text()
        self.assertIn("from release_policy import RELEASE_PATHS", validator)
        self.assertIn('"scripts/release-manifest.sh"', policy)
        self.assertIn('"scripts/verify-sparkle-appcast.swift"', policy)
        self.assertIn("validate_swift_parse", validator)

    def test_web_terminal_status_does_not_return_direct_ttyd_urls(self) -> None:
        status_route = (REPO_ROOT / "web/src/app/api/terminal/status/route.ts").read_text()

        self.assertNotIn("terminalUrl: state.terminalUrl", status_route)
        self.assertNotIn("terminalAccess", status_route)

    def test_sparkle_appcast_verifier_accepts_valid_ed25519_signature(self) -> None:
        if sys.platform != "darwin" or shutil.which("swift") is None:
            self.skipTest("verify-sparkle-appcast.swift imports CryptoKit, which is Apple-only")

        # RFC 8032 Ed25519 test vector 1: signature for an empty message.
        public_key = "11qYAYKxCrfVS/7TyWQHOg7hcvPapiMlrwIaaPcHURo="
        signature = (
            "5VZDAMNgrHKQhuLMgG6CioSHfx645dl02HPgZSJJAVVfuIIVkKM7"
            "rMYeOXAc+bRr0lv18FlbviRlUUFDjnoQCw=="
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            dmg = tmp / "WorkSpaces-9.9.9.dmg"
            appcast = tmp / "appcast.xml"
            dmg.write_bytes(b"")
            appcast.write_text(
                f"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle">
  <channel>
    <item>
      <sparkle:version>999</sparkle:version>
      <sparkle:shortVersionString>9.9.9</sparkle:shortVersionString>
      <enclosure url="https://example.com/WorkSpaces-9.9.9.dmg" sparkle:edSignature="{signature}" length="0" />
      <description><![CDATA[
        <h2>WorkSpaces 9.9.9</h2>
        <p>Rendered release notes, which the verifier now requires.</p>
      ]]></description>
    </item>
  </channel>
</rss>
""",
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    "./scripts/verify-sparkle-appcast.swift",
                    "--appcast",
                    str(appcast),
                    "--dmg",
                    str(dmg),
                    "--public-key",
                    public_key,
                    "--expected-url",
                    "https://example.com/WorkSpaces-9.9.9.dmg",
                    "--expected-version",
                    "999",
                    "--expected-short-version",
                    "9.9.9",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_release_manifest_script_validates_hash_bound_assets(self) -> None:
        if not Path("/usr/libexec/PlistBuddy").exists():
            self.skipTest("release-manifest.sh requires macOS's PlistBuddy")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            app = tmp / "WorkSpaces.app"
            contents = app / "Contents"
            contents.mkdir(parents=True)
            info = {
                "CFBundleIdentifier": "com.cloudcompute.workspaces",
                "SUPublicEDKey": "2iJCG30PnNC42c7NxxsMNFup+mnlKOU2/MZMEwm6lg4=",
            }
            with (contents / "Info.plist").open("wb") as f:
                plistlib.dump(info, f)

            dmg = tmp / "WorkSpaces-9.9.9.dmg"
            latest = tmp / "WorkSpaces-latest.dmg"
            appcast = tmp / "appcast.xml"
            manifest = tmp / "release-manifest.json"
            dmg.write_bytes(b"dmg")
            latest.write_bytes(b"dmg")
            appcast.write_text("<rss />", encoding="utf-8")

            generate = subprocess.run(
                [
                    "./scripts/release-manifest.sh",
                    "generate",
                    "--output",
                    str(manifest),
                    "--commit",
                    "abc123",
                    "--tag",
                    "v9.9.9",
                    "--version",
                    "9.9.9",
                    "--build",
                    "999",
                    "--app",
                    str(app),
                    "--dmg",
                    str(dmg),
                    "--latest-dmg",
                    str(latest),
                    "--appcast",
                    str(appcast),
                    "--team-id",
                    "LKVN4J3C6C",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(generate.returncode, 0, generate.stderr)

            validate = subprocess.run(
                [
                    "./scripts/release-manifest.sh",
                    "validate",
                    "--manifest",
                    str(manifest),
                    "--commit",
                    "abc123",
                    "--tag",
                    "v9.9.9",
                    "--version",
                    "9.9.9",
                    "--build",
                    "999",
                    "--dmg",
                    str(dmg),
                    "--latest-dmg",
                    str(latest),
                    "--appcast",
                    str(appcast),
                    "--bundle-id",
                    "com.cloudcompute.workspaces",
                    "--team-id",
                    "LKVN4J3C6C",
                    "--sparkle-public-key",
                    "2iJCG30PnNC42c7NxxsMNFup+mnlKOU2/MZMEwm6lg4=",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(validate.returncode, 0, validate.stderr)

    def test_release_setup_uses_app_store_connect_api_key_notarization(self) -> None:
        """Release setup should configure App Store Connect API-key notarization."""
        setup_script = (REPO_ROOT / "scripts/setup-release-secrets.sh").read_text()
        signing_template = (REPO_ROOT / "scripts/signing-config.sh.template").read_text()
        releasing_doc = (REPO_ROOT / "RELEASING.md").read_text()

        for content in (setup_script, signing_template, releasing_doc):
            self.assertIn("APPLE_API_KEY_ID", content)
            self.assertIn("APPLE_API_ISSUER_ID", content)
            self.assertNotIn("APPLE_APP_PASSWORD", content)
            self.assertNotIn("--app-password", content)

    def test_ci_workflows_have_explicit_permissions(self) -> None:
        """CI workflows should declare explicit top-level permissions to limit default token scope."""
        for name in ("ci.yml", "ci-agents.yml", "web-ci.yml"):
            workflow = (REPO_ROOT / ".github/workflows" / name).read_text()
            self.assertIn(
                "\npermissions:\n",
                workflow,
                f"{name} must declare explicit top-level permissions",
            )

    def test_no_pull_request_target_trigger(self) -> None:
        """No workflow should use pull_request_target, which runs with write access on untrusted PRs."""
        workflows_dir = REPO_ROOT / ".github/workflows"
        for wf in sorted(workflows_dir.glob("*.yml")):
            content = wf.read_text()
            self.assertNotIn(
                "pull_request_target",
                content,
                f"{wf.name} must not use pull_request_target trigger",
            )


if __name__ == "__main__":
    unittest.main()

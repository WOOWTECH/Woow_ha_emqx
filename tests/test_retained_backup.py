"""Tests for the Supervisor backup hook woow-retained-backup: where it reads
the portable_retained policy from.

The hook runs inside the add-on container. Here it runs with plain bash, its
absolute paths redirected into a temporary directory, a stub `curl` for the
Supervisor API and a stub `emqx eval` that writes the policy it was given as
the export, so the test sees which policy reached the broker. The stderr of
the container's main process (the add-on log) is a file here.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "emqx/rootfs/opt/emqx/bin/woow-retained-backup"
TOKEN = "0123456789abcdef" * 4
FALLBACK_WARNING = (
    "EMQX retained backup could not read the saved add-on options; "
    "using the options from the last start."
)

CURL_STUB = r"""#!/bin/bash
# Records its arguments and the config read from stdin, then answers like the
# Supervisor API (or fails like an unreachable one).
printf '%s\n' "$@" > "$TEST_DIR/curl.args"
cat > "$TEST_DIR/curl.config"
case "${TEST_API:-down}" in
    down) exit 7 ;;
    http-error) exit 22 ;;
    *) cat "$TEST_API" ;;
esac
"""

EMQX_STUB = r"""#!/bin/bash
# `emqx eval EXPR`: copy the policy file named in EXPR to the export file.
[[ "$1" == eval ]] || exit 9
policy=$(sed -n 's/.*file:read_file("\([^"]*\)").*/\1/p' <<< "$2")
export=$(sed -n 's/.*file:write_file("\([^"]*\)".*/\1/p' <<< "$2")
touch "$TEST_DIR/emqx.called"
# While the hook is running, note any temp file that holds the ngrok secret.
grep -rl ngrok-secret "$TEST_DIR/work" "$TEST_DIR/data/emqx" > "$TEST_DIR/secret.hits" 2>/dev/null
cp "$policy" "$export"
"""


def rule(topic: str, digit: str = "a") -> dict[str, str]:
    return {"topic": topic, "payload_sha256": digit * 64}


class HookHarness(unittest.TestCase):
    def setUp(self) -> None:
        if shutil.which("jq") is None:
            self.skipTest("jq is required")
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.state = self.tmp / "data/emqx"
        self.state.mkdir(parents=True)
        self.options = self.tmp / "data/options.json"
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.s6_env = self.tmp / "container_environment"
        self.s6_env.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.addon_log = self.tmp / "addon.log"
        for name, text in (("curl", CURL_STUB), ("emqx", EMQX_STUB)):
            path = self.bin / name
            path.write_text(text)
            path.chmod(0o755)
        self.hook = self.tmp / "hook"
        script = HOOK.read_text(encoding="utf-8")
        for old, new in (
            ("/tmp/woow-emqx-backup-", f"{self.work}/woow-emqx-backup-"),
            ("/run/s6/container_environment", str(self.s6_env)),
            ("/opt/emqx/bin/emqx", str(self.bin / "emqx")),
            ("/data/options.json", str(self.options)),
            ("/data/emqx", str(self.state)),
            ("/proc/1/fd/2", str(self.addon_log)),
        ):
            self.assertIn(old, script)
            script = script.replace(old, new)
        self.hook.write_text(script)

    def write_options(self, rules) -> None:
        self.options.write_text(json.dumps({"env_vars": [], "portable_retained": rules}))

    def api_answers(self, body) -> None:
        path = self.tmp / "api.json"
        path.write_text(body if isinstance(body, str) else json.dumps(body))
        self.api = str(path)

    def api_saved(self, rules) -> None:
        self.api_answers({"result": "ok", "data": {
            "env_vars": [], "ngrok_authtoken": "ngrok-secret", "portable_retained": rules,
        }})

    def run_hook(self, *, api: str | None = None, token: str | None = TOKEN, mode: str = "pre"):
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "TEST_DIR": str(self.tmp)}
        if api is not None:
            env["TEST_API"] = api
        if token is not None:
            env["SUPERVISOR_TOKEN"] = token
        if not self.addon_log.is_dir():
            self.addon_log.write_text("")
        return subprocess.run(
            ["bash", str(self.hook), mode], env=env, capture_output=True, text=True, timeout=30
        )

    def logged(self) -> str:
        """What the hook wrote to the add-on log during the last run."""
        return self.addon_log.read_text() if self.addon_log.is_file() else ""

    def exported(self):
        artifact = self.state / "retained-v2.json"
        return json.loads(artifact.read_text()) if artifact.exists() else None

    def assertFellBack(self, proc, fell_back: bool = True) -> None:
        """The fallback is reported once on stderr and once in the add-on log
        (Supervisor drops the hook's own output when it succeeds), never on the
        normal path, and neither the token nor the Supervisor answer is printed."""
        self.assertEqual(proc.stderr.count(FALLBACK_WARNING), 1 if fell_back else 0, proc.stderr)
        self.assertEqual(self.logged().count(FALLBACK_WARNING), 1 if fell_back else 0, self.logged())
        self.assertNotIn(FALLBACK_WARNING, proc.stdout)
        output = proc.stdout + proc.stderr + self.logged()
        self.assertNotIn(TOKEN, output)
        self.assertNotIn("ngrok-secret", output)
        self.assertNotIn("Bearer", output)

    def assertClean(self) -> None:
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertEqual(
            sorted(p.name for p in self.state.iterdir() if p.name.startswith(".retained-backup-")), []
        )


class OptionSourceTest(HookHarness):
    def test_saved_options_win_over_the_last_start(self) -> None:
        self.write_options([rule("old/topic")])
        new = [rule("new/b", "b"), rule("new/a")]
        self.api_saved(new)
        proc = self.run_hook(api=self.api)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.exported(), sorted(new, key=lambda r: r["topic"]))
        self.assertFellBack(proc, False)
        self.assertClean()

    def test_temp_files_hold_only_the_policy(self) -> None:
        self.write_options([rule("old/topic")])
        self.api_saved([rule("new/a")])
        proc = self.run_hook(api=self.api)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.tmp / "emqx.called").exists())
        self.assertEqual((self.tmp / "secret.hits").read_text(), "")
        self.assertClean()

    def test_unreachable_api_falls_back_to_options_json(self) -> None:
        self.write_options([rule("old/topic")])
        for api in ("down", "http-error"):
            with self.subTest(api=api):
                proc = self.run_hook(api=api)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.exported(), [rule("old/topic")])
                self.assertFellBack(proc)
                self.assertClean()

    def test_unexpected_answers_fall_back_to_options_json(self) -> None:
        self.write_options([rule("old/topic")])
        for body in ('{"result": "error", "message": "no"}', '{"result": "ok", "data": []}',
                     "not json", "",
                     '{"result": "error", "data": {"ngrok_authtoken": "ngrok-secret"}}'):
            with self.subTest(body=body):
                self.api_answers(body)
                proc = self.run_hook(api=self.api)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.exported(), [rule("old/topic")])
                self.assertFellBack(proc)
                self.assertNotIn(body or "\0", proc.stdout + proc.stderr + self.logged())

    def test_without_token_the_api_is_not_called(self) -> None:
        self.write_options([rule("old/topic")])
        self.api_saved([rule("new/topic")])
        proc = self.run_hook(api=self.api, token=None)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.exported(), [rule("old/topic")])
        self.assertFalse((self.tmp / "curl.args").exists())
        self.assertFellBack(proc)

    def test_token_from_the_s6_container_environment(self) -> None:
        (self.s6_env / "SUPERVISOR_TOKEN").write_text(TOKEN)
        self.write_options([rule("old/topic")])
        self.api_saved([rule("new/topic")])
        proc = self.run_hook(api=self.api, token=None)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.exported(), [rule("new/topic")])
        self.assertFellBack(proc, False)

    def test_request_and_token_handling(self) -> None:
        self.write_options([])
        self.api_saved([rule("new/topic")])
        proc = self.run_hook(api=self.api)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        args = (self.tmp / "curl.args").read_text()
        self.assertIn("http://supervisor/addons/self/options/config", args.splitlines())
        self.assertNotIn(TOKEN, args)
        self.assertEqual((self.tmp / "curl.config").read_text(),
                         f'header = "Authorization: Bearer {TOKEN}"\n')
        self.assertNotIn("ngrok-secret", proc.stdout + proc.stderr)
        self.assertFellBack(proc, False)

    def test_odd_token_is_not_put_into_the_curl_config(self) -> None:
        self.write_options([rule("old/topic")])
        self.api_saved([rule("new/topic")])
        proc = self.run_hook(api=self.api, token='x"\nurl = "http://elsewhere')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.exported(), [rule("old/topic")])
        self.assertFalse((self.tmp / "curl.args").exists())
        self.assertFellBack(proc)
        self.assertNotIn("elsewhere", proc.stdout + proc.stderr)

    def test_saved_empty_policy_skips_the_export(self) -> None:
        self.write_options([rule("old/topic")])
        for rules in ([], None):
            with self.subTest(rules=rules):
                self.api_saved(rules)
                proc = self.run_hook(api=self.api)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIsNone(self.exported())
                self.assertFalse((self.tmp / "emqx.called").exists())
                self.assertFellBack(proc, False)

    def test_invalid_saved_policy_fails_without_falling_back(self) -> None:
        self.write_options([rule("old/topic")])
        self.api_saved([rule("dup/topic"), rule("dup/topic", "b")])
        proc = self.run_hook(api=self.api)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("EMQX retained backup policy is invalid.", proc.stderr)
        self.assertEqual(self.logged().count("EMQX retained backup policy is invalid."), 1)
        self.assertFellBack(proc, False)
        self.assertIsNone(self.exported())
        self.assertClean()

    def test_no_source_at_all_is_invalid(self) -> None:
        proc = self.run_hook(api="down")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("EMQX retained backup policy is invalid.", proc.stderr)
        self.assertEqual(self.logged().count("EMQX retained backup policy is invalid."), 1)
        self.assertFellBack(proc)
        self.assertClean()

    def test_unusable_addon_log_does_not_stop_the_hook(self) -> None:
        self.write_options([rule("old/topic")])
        self.addon_log.mkdir()
        proc = self.run_hook(api="down")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr.count(FALLBACK_WARNING), 1, proc.stderr)
        self.assertEqual(self.exported(), [rule("old/topic")])
        self.assertClean()

    def test_post_clears_the_export_without_reading_options(self) -> None:
        (self.state / "retained-v2.json").write_text("{}")
        proc = self.run_hook(api="down", mode="post")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIsNone(self.exported())
        self.assertFalse((self.tmp / "curl.args").exists())
        self.assertFellBack(proc, False)


class ValidationParityTest(HookHarness):
    """Both sources go through the same policy check."""

    CASES = {
        "valid": ([rule("a/b"), rule("c/d/e", "f")], True),
        "128 topics": ([rule(f"t/{i:03d}") for i in range(128)], True),
        "129 topics": ([rule(f"t/{i:03d}") for i in range(129)], False),
        "200 chars": ([rule("a/" + "b" * 198)], True),
        "201 chars": ([rule("a/" + "b" * 199)], False),
        "one level": ([rule("single")], False),
        "wildcard": ([rule("a/+")], False),
        "upper digest": ([{"topic": "a/b", "payload_sha256": "A" * 64}], False),
        "short digest": ([{"topic": "a/b", "payload_sha256": "a" * 63}], False),
        "extra key": ([{**rule("a/b"), "qos": 1}], False),
        "duplicate": ([rule("a/b"), rule("a/b", "b")], False),
        "not a list": ({"topic": "a/b"}, False),
    }

    def test_same_verdict_from_api_and_options_json(self) -> None:
        for name, (rules, ok) in self.CASES.items():
            for source in ("api", "options.json"):
                with self.subTest(case=name, source=source):
                    (self.state / "retained-v2.json").unlink(missing_ok=True)
                    if source == "api":
                        self.write_options([rule("fallback/topic")])
                        self.api_saved(rules)
                        proc = self.run_hook(api=self.api)
                    else:
                        self.write_options(rules)
                        proc = self.run_hook(api="down")
                    self.assertEqual(proc.returncode, 0 if ok else 1, proc.stderr)
                    self.assertFellBack(proc, source == "options.json")
                    if ok:
                        self.assertEqual(self.exported(), sorted(rules, key=lambda r: r["topic"]))
                    else:
                        self.assertIsNone(self.exported())
                    self.assertClean()


class StaticTest(unittest.TestCase):
    def test_hook_is_executable_and_parses(self) -> None:
        self.assertTrue(os.access(HOOK, os.X_OK))
        subprocess.run(["bash", "-n", str(HOOK)], check=True)

    def test_export_format_is_unchanged(self) -> None:
        text = HOOK.read_text(encoding="utf-8")
        self.assertIn('format => <<"woow-emqx-retained-v2">>, addon_version => <<"5.9.5">>,', text)
        self.assertIn('engine => <<"5.8.9">>, edition => ce, backend => emqx_retainer_mnesia,', text)

    def test_no_extra_supervisor_permission(self) -> None:
        # /addons/self/options/config is open to every add-on's own token.
        import yaml

        config = yaml.safe_load((ROOT / "emqx/config.yaml").read_text())
        self.assertNotIn("hassio_api", config)
        self.assertNotIn("hassio_role", config)


if __name__ == "__main__":
    unittest.main()

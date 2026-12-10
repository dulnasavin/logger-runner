"""Exercise the recovery and legacy guards without production credentials."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"


def shell_step(workflow, name):
    body = (WORKFLOWS / workflow).read_text()
    step = body.split(f"      - name: {name}\n", 1)[1]
    script = re.search(r"^        run: \|\n((?:          [^\n]*\n|\n)+)", step, re.M)
    return textwrap.dedent(script.group(1))


class FiveMinuteCutoverTests(unittest.TestCase):
    def test_scheduled_writer_stays_dormant_until_v2(self):
        step = shell_step("crypto_five_minute_writer.yml", "Check protected collection mode")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
            (root / "config").mkdir()
            # The helper resolves its own path for the default config.
            step = step.replace("scripts/verify_collection_mode.py",
                                "scripts/verify_collection_mode.py --path config/five_minute_collection.json")
            config = root / "config/five_minute_collection.json"
            output = root / "output"
            env = {**os.environ, "GITHUB_EVENT_NAME": "schedule", "GITHUB_OUTPUT": str(output)}
            for mode, expected in (({"mode": "legacy"}, "false"), ({
                    "mode": "v2", "first_slot_utc": "2026-12-10T00:00:00Z"}, "true")):
                config.write_text(json.dumps({"schema_version": 1, **mode}))
                output.write_text("")
                result = subprocess.run(["bash", "-c", step], cwd=root, env=env,
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output.read_text().strip(), f"enabled={expected}")

    def test_legacy_operations_stop_at_migration_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "private_data"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            for workflow in ("csv_maintenance.yml", "csv_audit.yml"):
                step = shell_step(workflow, "Require unmigrated runtime data")
                self.assertEqual(subprocess.run(["bash", "-c", step], cwd=root).returncode, 0)
            marker = repo / "five_minute/partition_manifest.json"
            marker.parent.mkdir()
            marker.write_text("{}")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
                            "user.email=test@example.test", "commit", "-qm", "migrate"], check=True)
            for workflow in ("csv_maintenance.yml", "csv_audit.yml"):
                step = shell_step(workflow, "Require unmigrated runtime data")
                result = subprocess.run(["bash", "-c", step], cwd=root, text=True, capture_output=True)
                self.assertEqual(result.returncode, 1)
                self.assertIn("migration has frozen", result.stdout)

    def test_restore_uses_original_git_object_after_legacy_csv_is_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "private_data"
            subprocess.run(["git", "init", "-qb", "runtime-data", str(repo)], check=True)

            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.test")
            (repo / "price_log.csv").write_text("original price backup\n")
            git("add", ".")
            git("commit", "-qm", "backup")
            source = git("rev-parse", "HEAD")
            manifest = repo / "five_minute/partition_manifest.json"
            manifest.parent.mkdir()
            manifest.write_text(json.dumps({"source_commit": source}))
            part = repo / "five_minute/prices/BTC/2026/12.csv"
            part.parent.mkdir(parents=True)
            part.write_text("existing partition\n")
            (repo / "price_log.csv").unlink()
            git("add", "-A")
            git("commit", "-qm", "migrated")
            remote = root / "remote.git"
            subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(remote)], check=True)
            git("remote", "add", "origin", str(remote))
            helper = root / "private_source/Crypto Logger-Private Repo/five_minute_store.py"
            helper.parent.mkdir(parents=True)
            helper.write_text("import sys\nfrom pathlib import Path\n"
                              "assert Path(sys.argv[sys.argv.index('--source')+1]).read_text()"
                              " == 'original price backup\\n'\n")
            env = dict(os.environ, GITHUB_WORKSPACE=tmp, RUNNER_TEMP=tmp,
                       DATA_BRANCH="runtime-data", PARTITION="prices/BTC/2026/12.csv",
                       SOURCE_SNAPSHOT="")
            step = shell_step("crypto_five_minute_migrate.yml",
                              "Restore a verified baseline file and check its remote commit")
            result = subprocess.run(["bash", "-c", step], cwd=root, env=env,
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            rejected = subprocess.run(["bash", "-c", step], cwd=root,
                                      env={**env, "SOURCE_SNAPSHOT": "f" * 40},
                                      text=True, capture_output=True)
            self.assertEqual(rejected.returncode, 1)
            self.assertIn("differs from the migration source", rejected.stdout)

    def test_watchdog_extracts_gap_map_from_audit_report(self):
        step = shell_step("crypto_five_minute_watchdog.yml", "Audit and checkpoint every expected slot")
        line = next(line.strip() for line in step.splitlines() if "'.gaps | objects'" in line)
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "audit-report.json"
            gaps = {"2026-12-10T00:00:00Z": ["BTC"]}
            source.write_text(json.dumps({"gaps": gaps, "status": "PENDING", "baseline": {}}))
            result = subprocess.run(["bash", "-ec", line], env={**os.environ, "RUNNER_TEMP": tmp})
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads((Path(tmp) / "audit-gaps.json").read_text()), gaps)
            source.write_text('{"status":"PENDING"}')
            self.assertNotEqual(subprocess.run(["bash", "-ec", line],
                                              env={**os.environ, "RUNNER_TEMP": tmp}).returncode, 0)

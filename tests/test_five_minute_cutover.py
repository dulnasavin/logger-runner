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


class MigrationWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.root / "private_data"
        self.remote = self.root / "runtime.git"
        self.git("init", "-qb", "runtime-data", str(self.repo), cwd=self.root)
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.test")
        (self.repo / "price_log.csv").write_text("frozen row\n")
        (self.repo / "csv_state.json").write_text('{"generation":1}\n')
        self.commit("legacy snapshot")
        self.original = self.git("rev-parse", "HEAD")
        self.git("clone", "-q", "--bare", str(self.repo), str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        (self.root / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
        helper = self.root / "private_source/Crypto Logger-Private Repo/five_minute_store.py"
        helper.parent.mkdir(parents=True)
        # The public runner tests Git publication with a fixture. The private
        # store has its own tests for CSV validation and real partition hashes.
        helper.write_text(textwrap.dedent('''\
            import hashlib
            import json
            import os
            from pathlib import Path
            import subprocess
            import sys

            partition = "prices/BTC/2026/12.csv"
            flags = dict(zip(sys.argv[2::2], sys.argv[3::2]))
            command = sys.argv[1]
            if command == "migrate":
                source = Path(flags["--source"]).read_bytes()
                root = Path(flags["--destination"])
                (root / partition).parent.mkdir(parents=True)
                (root / partition).write_bytes(source)
                (root / "history_seed.csv").write_bytes(source)
                manifest = {"source_sha256": hashlib.sha256(source).hexdigest(),
                            "partition_timezone": os.environ.get("TEST_PARTITION_TIMEZONE", "UTC"),
                            "source_rows": 1, "history_seed_sha256": "fixture",
                            "partitions": {partition: {"rows": 1}}}
                (root / "partition_manifest.json").write_text(json.dumps(manifest))
                race = os.environ.get("TEST_CHANGE_SOURCE_IN")
                if race:
                    (Path(race) / "price_log.csv").write_text("new legacy row\\n")
                    git = lambda *args: subprocess.run(["git", "-C", race, *args], check=True)
                    git("commit", "-qam", "new legacy price")
                    git("push", "origin", "HEAD:runtime-data")
            elif command == "verify":
                print(json.dumps({"rows": 1, "partitions": 1}))
            elif command == "restore-baseline":
                path = Path(flags["--root"]) / flags["--partition"]
                path.parent.mkdir(parents=True)
                source = Path(flags["--source"]).read_bytes()
                path.write_bytes(b"bad restore" if os.environ.get("TEST_BAD_RESTORE") else source)
            else:
                raise AssertionError(command)
            '''))
        self.summary = self.root / "summary"
        self.step = shell_step("crypto_five_minute_migrate.yml", "Copy and verify legacy rows before publishing")

    def git(self, *args, cwd=None):
        return subprocess.check_output(["git", *args], cwd=cwd or self.repo, text=True).strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-qm", message)

    def run_migration(self, operation, **env):
        return subprocess.run(["bash", "-c", self.step], cwd=self.root, capture_output=True, text=True,
                              env={**os.environ, "GITHUB_WORKSPACE": str(self.root), "RUNNER_TEMP": str(self.root),
                                   "GITHUB_STEP_SUMMARY": str(self.summary), "DATA_BRANCH": "runtime-data",
                                   "SOURCE_SNAPSHOT": self.original, "OPERATION": operation, **env})

    def remote_head(self):
        return self.git("--git-dir", str(self.remote), "rev-parse", "refs/heads/runtime-data")

    def test_rehearsal_and_migration_then_idempotent_verification(self):
        rehearsal = self.run_migration("rehearse")
        self.assertEqual(rehearsal.returncode, 0, rehearsal.stderr)
        self.assertIn("byte for byte", self.summary.read_text())
        self.assertIn("monthly partitions (UTC)", self.summary.read_text())
        self.assertEqual(self.remote_head(), self.original)
        self.assertFalse((self.repo / "five_minute").exists())

        migration = self.run_migration("migrate")
        self.assertEqual(migration.returncode, 0, migration.stderr)
        published = self.remote_head()
        self.assertNotEqual(published, self.original)
        self.assertEqual(self.git("show", f"{published}:price_log.csv"), "frozen row")
        self.assertEqual(self.git("show", f"{published}:csv_state.json"), '{"generation":1}')
        manifest = json.loads(self.git("show", f"{published}:five_minute/partition_manifest.json"))
        self.assertEqual(manifest["source_commit"], self.original)

        repeated = self.run_migration("migrate")
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertIn("Existing migration verified", self.summary.read_text())
        self.assertEqual(self.remote_head(), published)

    def test_failed_restore_proof_and_partial_target_never_publish(self):
        failed = self.run_migration("migrate", TEST_BAD_RESTORE="1")
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.remote_head(), self.original)

        partial = self.repo / "five_minute/unfinished.txt"
        partial.parent.mkdir()
        partial.write_text("preserve for review")
        rejected = self.run_migration("migrate")
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("Partial five_minute target exists", rejected.stdout)
        self.assertEqual(partial.read_text(), "preserve for review")
        self.assertEqual(self.remote_head(), self.original)

    def test_refuses_new_baseline_using_auckland_months(self):
        rejected = self.run_migration("migrate", TEST_PARTITION_TIMEZONE="Pacific/Auckland")
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("must use UTC calendar months", rejected.stdout)
        self.assertEqual(self.remote_head(), self.original)

    def test_mismatched_snapshot_and_pending_transaction_stop_preparation(self):
        mismatched = self.run_migration("rehearse", SOURCE_SNAPSHOT="f" * 40)
        self.assertNotEqual(mismatched.returncode, 0)
        self.assertIn("requested source snapshot differs", mismatched.stdout)
        journal = self.repo / ".price_log.csv.transaction.json"
        journal.write_text("{}")
        self.commit("Pending legacy transaction")
        blocked = self.run_migration("migrate", SOURCE_SNAPSHOT="")
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("pending CSV transaction", blocked.stdout)
        self.assertEqual(self.remote_head(), self.original)

    def test_concurrent_legacy_write_stops_stale_migration(self):
        other = self.root / "other"
        self.git("clone", "-q", str(self.remote), str(other))
        self.git("config", "user.name", "Test", cwd=other)
        self.git("config", "user.email", "test@example.test", cwd=other)
        result = self.run_migration("migrate", TEST_CHANGE_SOURCE_IN=str(other))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Legacy CSV changed during migration", result.stdout)
        self.assertEqual(self.remote_head(), self.git("rev-parse", "HEAD", cwd=other))
        self.assertFalse((self.repo / "five_minute").exists())

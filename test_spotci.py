"""No cloud, network, repository or VM access required."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import spotci


class SpotTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(Path("pools.example.json").read_text())
        self.state = json.loads(Path("demo.json").read_text())
        self.p, self.q = self.config["pools"]
        self.repo = self.p["repo"]
        self.other = self.q["repo"]
        self.run, self.job = self.state[self.repo]["queue"][0]
        self.vm = self.state[self.repo]["vms"][0]

    def actions(self):
        return [(act, repo) for act, repo, _ in spotci.plan(self.config, self.state, 1000)]

    def test_demo_is_offline(self):
        with patch.object(spotci, "command", side_effect=AssertionError), \
                patch("sys.argv", ["spotci.py", "demo"]), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(spotci.main(), 0)
            self.assertEqual(out.getvalue().count("plan create"), 2)
            self.assertEqual(out.getvalue().count("plan delete"), 1)

    def test_estimate_includes_cleanup_and_expected_retries(self):
        self.assertAlmostEqual(spotci.cost(0.2, 9, 1, 1, 100, 0.1), 4.074074074)
        for rate in (-1, 1, float("nan")):
            with self.assertRaises(ValueError):
                spotci.cost(1, 2, 3, 4, 5, rate)
        with self.assertRaises(ValueError):
            spotci.cost(0.2, -3, 0, 0, 100, 0.1)

    def test_strict_repository_workflow_ref_and_event(self):
        self.assertTrue(spotci.trusted(self.p, self.run))
        for key, value in (("event", "pull_request"), ("event", "pull_request_target"),
                           ("head_branch", "topic"), ("path", ".github/workflows/other.yml"),
                           ("head_repository", None), ("repository", {"full_name": self.other, "private": True}),
                           ("repository", {"full_name": self.repo, "private": False}),
                           ("head_repository", {"full_name": self.other}), ("status", "completed")):
            with self.subTest(key=key, value=value):
                self.assertFalse(spotci.trusted(self.p, {**self.run, key: value}))

    def test_requires_both_labels_and_current_attempt(self):
        self.assertTrue(spotci.eligible(self.run, self.job))
        for labels in ([], [spotci.LABEL], ["self-hosted", spotci.LABEL],
                       [spotci.LABEL, "run-1-1-tests", "other"], [spotci.LABEL, "run-1-1-"],
                       [spotci.LABEL, "run-1-2-tests"], [spotci.LABEL, "run-1-1-;shell"]):
            self.assertFalse(spotci.eligible(self.run, {**self.job, "labels": labels}))
        for key, value in (("status", "in_progress"), ("head_sha", "different"),
                           ("run_attempt", 2), ("run_id", 12), ("id", "10")):
            self.assertFalse(spotci.eligible(self.run, {**self.job, key: value}))

    def test_reconciliation_and_capacity(self):
        self.state[self.repo]["queue"] *= 2
        self.state[self.repo]["queue"].append([self.run, {**self.job, "id": 11}])
        self.assertEqual(self.actions(), [("delete", self.repo), ("create", self.repo),
                                          ("create", self.other)])
        self.config["capacity"] = 1
        self.assertEqual(self.actions(), [("delete", self.repo)])
        self.config["capacity"] = 5
        self.p["capacity"] = 1
        self.assertEqual(self.actions(), [("delete", self.repo), ("create", self.other)])
        self.p["capacity"] = 5
        self.state[self.repo]["queue"].pop()
        self.assertEqual(self.actions().count(("create", self.repo)), 1)
        self.state[self.repo]["vms"].append({"name": spotci.name(self.p, self.job["id"])})
        self.assertNotIn(("create", self.repo), self.actions())

    def test_prunes_only_owned_and_finished_or_expired(self):
        self.vm["tags"]["spotciExpires"] = "1001"
        self.assertNotIn(("delete", self.repo), self.actions())
        self.state[self.repo]["completed"] = [9]
        self.assertIn(("delete", self.repo), self.actions())
        self.vm["tags"]["spotciPool"] = spotci.owner(self.q)
        self.assertNotIn(("delete", self.repo), self.actions())
        self.vm["tags"]["spotciPool"] = spotci.owner(self.p)
        self.vm["name"] = "some-other-vm"
        self.assertNotIn(("delete", self.repo), self.actions())

    def test_rejects_shared_or_invalid_pool_configuration(self):
        for key in ("repo", "profile", "subnet_id", "resource_group"):
            with self.subTest(key=key), patch.dict(self.p, {key: self.q[key]}):
                with self.assertRaises(ValueError):
                    spotci.validate(self.config)
        for key, value in (("profile", "../other"), ("workflow", "*"), ("branch", "*"),
                           ("capacity", -1), ("max_price", -1), ("ttl_minutes", 0)):
            with self.subTest(key=key), patch.dict(self.p, {key: value}):
                with self.assertRaises(ValueError):
                    spotci.validate(self.config)

    def test_read_only_sync_never_provisions_or_deletes(self):
        with patch.object(spotci.Pool, "create") as create, patch.object(spotci.Pool, "delete") as delete, \
                contextlib.redirect_stdout(io.StringIO()):
            spotci.sync(self.config, Path("."), inventory=self.state, now=1000)
            create.assert_not_called()
            delete.assert_not_called()

    def test_partial_inventory_allows_expiry_but_blocks_provisioning(self):
        with patch.object(spotci.Pool, "inventory", side_effect=[self.state[self.repo], spotci.Failure()]), \
                patch.object(spotci.Pool, "create") as create, patch.object(spotci.Pool, "delete") as delete, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(spotci.sync(self.config, Path("."), apply=True, now=1000), 1)
            delete.assert_called_once_with(self.vm)
            create.assert_not_called()

    def test_inventory_uses_live_queue_and_completion(self):
        pool = spotci.Pool(self.p, Path("."))
        responses = [{"status": "completed"}, {"workflow_runs": []},
                     {"workflow_runs": [self.run]}, {"jobs": [self.job]}]
        with patch.object(pool, "azure", return_value=json.dumps([self.vm])), \
                patch.object(pool, "github", side_effect=responses) as gh:
            found = pool.inventory()
            self.assertEqual(found["completed"], [9])
            self.assertEqual(found["queue"], [(self.run, self.job)])
            self.assertEqual(gh.call_args.args[0], "runs/1/jobs?filter=latest&per_page=100&page=1")

    def test_no_ambient_github_token_or_azure_defaults(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"GH_TOKEN": "ambient"}):
            pool = spotci.Pool(self.p, Path(directory))
            for tool in ("az", "gh"):
                (pool.profile / tool).mkdir(parents=True)
                self.assertNotIn("GH_TOKEN", pool.env(tool))
            self.assertNotEqual(pool.env("gh")["GH_CONFIG_DIR"], pool.env("az")["AZURE_CONFIG_DIR"])

    def test_cli_failure_does_not_disclose_output(self):
        with patch("subprocess.run", return_value=subprocess.CompletedProcess(["gh"], 1, "hidden", "hidden")):
            with self.assertRaises(spotci.Failure) as caught:
                spotci.command(["gh", "api"])
            self.assertNotIn("hidden", str(caught.exception))

    def test_private_spot_vm_one_use_jit_only_on_pinned_ssh_stdin(self):
        pool = spotci.Pool(self.p, Path("."))
        host = {"value": [{"message": "ok\n[stdout]\nssh-ed25519 AAAA host\n[stderr]"}]}
        responses = [self.run, self.job, {"encoded_jit_config": "test-marker"}]
        with patch.object(pool, "azure", side_effect=[json.dumps({"privateIpAddress": "10.2.1.4"}),
                                                      json.dumps(host)]) as az, \
                patch.object(pool, "github", side_effect=responses) as gh, \
                patch.object(spotci, "command") as command:
            pool.create(self.job)
            args = az.call_args_list[0].args
            for option, value in (("--public-ip-address", ""), ("--nsg", ""), ("--priority", "Spot"),
                                  ("--eviction-policy", "Delete"), ("--os-disk-delete-option", "Delete"),
                                  ("--nic-delete-option", "Delete"), ("--max-price", "0.2")):
                self.assertEqual(args[args.index(option) + 1], value)
            self.assertNotIn("test-marker", str(az.call_args_list))
            self.assertEqual(gh.call_args.args[0], "runners/generate-jitconfig")
            self.assertEqual(gh.call_args.args[1]["labels"], self.job["labels"])
            ssh = command.call_args.args[0]
            self.assertIn("StrictHostKeyChecking=yes", ssh)
            self.assertIn("spotadmin@10.2.1.4", ssh)
            self.assertNotIn("test-marker", str(ssh))
            self.assertEqual(command.call_args.kwargs["stdin"], "test-marker\n")

    def test_failed_host_verification_deletes_fresh_vm_before_issuing_jit(self):
        pool = spotci.Pool(self.p, Path("."))
        responses = [json.dumps({"privateIpAddress": "10.0.0.5"}),
                     json.dumps({"value": [{"message": "no key"}]}), ""]
        with patch.object(pool, "azure", side_effect=responses) as az, \
                patch.object(pool, "github") as gh, patch.object(spotci, "command"):
            with self.assertRaises(spotci.Failure):
                pool.create(self.job)
            self.assertEqual(az.call_args.args[0], "delete")
            gh.assert_not_called()

    def test_cancelled_while_booting_never_receives_credentials(self):
        pool = spotci.Pool(self.p, Path("."))
        host = {"value": [{"message": "ssh-ed25519 AAAA host"}]}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(pool, "azure", return_value=json.dumps(host)), \
                patch.object(pool, "github", side_effect=[self.run, {**self.job, "status": "completed"}]) as gh:
            with self.assertRaises(spotci.Failure):
                pool.activate(self.job, "temporary", Path(directory) / "key", "10.2.1.4", 10**12)
            self.assertEqual(gh.call_count, 2)

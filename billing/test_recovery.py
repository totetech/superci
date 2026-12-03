import gzip
import json
import os
import unittest
from io import BytesIO
from unittest import mock

from botocore.exceptions import ClientError

from backfill import Requests, merge, pending_runs
from configuration import apply_runner_cpu_evidence, runner_cpu_evidence


class RecoveryTests(unittest.TestCase):
    def test_only_allowlisted_pre_cutoff_runs_are_selected(self):
        owners = {
            "1": {"job_id": 1, "repo": "example/backend", "run_id": 10, "at_ms": 9},
            "2": {"job_id": 2, "repo": "example/backend", "run_id": 11, "at_ms": 10},
            "3": {"job_id": 3, "repo": "other/private", "run_id": 10, "at_ms": 8},
        }
        pending = pending_runs(owners, {}, 10, {"example/backend"})
        self.assertEqual([entry[1] for entry in pending], ["example/backend:10"])

    def test_conflict_retry_preserves_newer_cache_entries(self):
        def existing(etag, epoch):
            old = {"example/backend:10": {"checked_epoch": epoch}}
            return {"Body": BytesIO(gzip.compress(json.dumps(old).encode())), "ContentEncoding": "gzip", "ETag": etag}
        s3 = mock.Mock()
        s3.get_object.side_effect = [existing("old", 1), existing("current", 3)]
        s3.put_object.side_effect = [
            ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject"),
            {},
        ]
        merge(s3, "bucket", "account", {"example/backend:10": {"checked_epoch": 2}})
        calls = [item.kwargs for item in s3.put_object.call_args_list]
        self.assertEqual([call["IfMatch"] for call in calls], ["old", "current"])
        self.assertEqual(json.loads(gzip.decompress(calls[-1]["Body"]))["example/backend:10"]["checked_epoch"], 3)
        self.assertEqual(calls[-1]["ExpectedBucketOwner"], "account")

    def test_request_reserve_stops_additional_calls(self):
        budget = Requests(1)
        budget.take()
        with self.assertRaisesRegex(RuntimeError, "rate reserve"):
            budget.take()

    def test_override_revocation_and_native_cpu_priority(self):
        env = {
            "ALLOWED_REPOS": "example/backend",
            "VERIFIED_RUNNER_CPUS": '[{"repo":"example/backend","run_id":10,"job_id":1,"vcpu":2}]',
        }
        with mock.patch.dict(os.environ, env):
            evidence = runner_cpu_evidence()
        row = {"repo": "example/backend", "run_id": 10, "job_id": 1, "cpu": 8}
        apply_runner_cpu_evidence(row, evidence)
        self.assertEqual(row["cpu"], 8)
        row["cpu"] = None
        apply_runner_cpu_evidence(row, evidence)
        self.assertEqual(row["cpu"], 2)
        apply_runner_cpu_evidence(row, {})
        self.assertIsNone(row["cpu"])

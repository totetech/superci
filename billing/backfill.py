"""Recover closed-run job histories using local gh credentials and conditional S3 writes."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time, timezone
import argparse
import gzip
import hashlib
import json
from threading import Lock

import boto3
from botocore.exceptions import ClientError

from collector import Collector, GITHUB_RATE_RESERVE
from configuration import repository_set


CACHE_KEY = "state/run-metadata.json"
OWNER_KEY = "state/worker-metadata.json"
CONFLICTS = {"PreconditionFailed", "412", "ConditionalRequestConflict", "409"}


class Requests:
    def __init__(self, count):
        self.remaining = count
        self.lock = Lock()

    def take(self):
        with self.lock:
            if self.remaining <= 0:
                raise RuntimeError("GitHub rate reserve preserved for CI controller")
            self.remaining -= 1


def read(s3, bucket, owner, key):
    response = s3.get_object(Bucket=bucket, Key=key, ExpectedBucketOwner=owner)
    raw = response["Body"].read()
    if response.get("ContentEncoding") == "gzip":
        raw = gzip.decompress(raw)
    return json.loads(raw), response["ETag"]


def merge(s3, bucket, owner, changes):
    for _ in range(5):
        cache, etag = read(s3, bucket, owner, CACHE_KEY)
        for key, value in changes.items():
            old = cache.get(key, {})
            if value["checked_epoch"] > old.get("checked_epoch", 0):
                cache[key] = value
        raw = json.dumps(cache, separators=(",", ":"), allow_nan=False).encode()
        try:
            s3.put_object(
                Bucket=bucket, Key=CACHE_KEY, ExpectedBucketOwner=owner,
                Body=gzip.compress(raw, mtime=0), ContentEncoding="gzip",
                ContentType="application/json", ServerSideEncryption="AES256",
                IfMatch=etag,
            )
            return
        except ClientError as error:
            if error.response["Error"]["Code"] not in CONFLICTS:
                raise
    raise RuntimeError("Concurrent cache updates prevented safe merge")


def pending_runs(owners, cache, cutoff, allowed):
    grouped = defaultdict(dict)
    for key, value in owners.items():
        if value.get("run_id") and value.get("repo") in allowed:
            grouped[value["repo"], int(value["run_id"])][int(key)] = value
    pending = []
    for (repo, run_id), jobs in grouped.items():
        newest = max(job["at_ms"] for job in jobs.values())
        if newest >= cutoff:
            continue
        key = f"{repo}:{run_id}"
        previous = cache.get(key)
        if previous and previous.get("complete"):
            fields = sorted((job["job_id"], job.get("attempt"), job["state"]) for job in jobs.values())
            fingerprint = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
            if previous.get("fingerprint") == fingerprint:
                continue
        pending.append((newest, key, jobs, previous))
    return sorted(pending, key=lambda row: row[0], reverse=True)


class BackfillCollector(Collector):
    def __init__(self, plane, key, previous, requests):
        self.now = datetime.now(timezone.utc)
        self.plane = plane
        self.bootstrap = True
        self.api_calls = 0
        self.key = key
        self.previous = previous
        self.requests = requests
        self.saved = {}

    def get(self, key, default=None):
        return {self.key: self.previous} if self.previous else {}

    def put(self, key, value):
        self.saved.update(value)

    def github(self, repo, path, data=None):
        self.requests.take()
        return super().github(repo, path, data)


def recover(plane, pending, requests):
    _, key, jobs, previous = pending
    source = BackfillCollector(plane, key, previous, requests)
    try:
        _, unresolved, _, errors = source.metadata(jobs, budget=1)
        value = source.saved.get(key)
        if value and not unresolved and value.get("complete"):
            return key, value, None
        return key, None, errors[0].get("reason", "pending") if errors else "pending"
    except (RuntimeError, ValueError) as error:
        return key, None, type(error).__name__


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--account", required=True, help="Expected owner of the private billing bucket")
    parser.add_argument("--plane", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True, help="Exclusive UTC cutoff date")
    parser.add_argument("--max-requests", type=int, default=200)
    args = parser.parse_args()
    allowed = set(repository_set("ALLOWED_REPOS"))
    if not allowed:
        parser.error("Set ALLOWED_REPOS before running a backfill")
    if args.max_requests <= 0:
        parser.error("--max-requests must be positive")
    if args.end > datetime.now(timezone.utc).date():
        parser.error("--end must exclude active UTC days")
    s3 = boto3.client("s3", region_name=args.region)
    owners, _ = read(s3, args.bucket, args.account, OWNER_KEY)
    cache, _ = read(s3, args.bucket, args.account, CACHE_KEY)
    cutoff = datetime.combine(args.end, time.min, tzinfo=timezone.utc).timestamp() * 1000
    pending = pending_runs(owners, cache, cutoff, allowed)
    cli = BackfillCollector(args.plane, "", None, Requests(1))
    rate = cli.github("", "rate_limit")["resources"]["core"]
    available = min(args.max_requests, max(0, int(rate["remaining"]) - GITHUB_RATE_RESERVE - 1))
    requests = Requests(available)
    if available == 0:
        print(json.dumps({"pending": len(pending), "attempted": 0, "reason": "rate_reserve"}))
        return
    selected = pending[:available]
    completed, unresolved = 0, defaultdict(int)
    batch = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(recover, args.plane, item, requests) for item in selected]
        for future in as_completed(futures):
            key, value, reason = future.result()
            if value:
                batch[key] = value
                completed += 1
                if len(batch) >= 40:
                    merge(s3, args.bucket, args.account, batch)
                    batch.clear()
            else:
                unresolved[reason] += 1
    if batch:
        merge(s3, args.bucket, args.account, batch)
    print(json.dumps({"completed": completed, "unresolved": unresolved, "not_selected": len(pending) - len(selected)}))


if __name__ == "__main__":
    main()

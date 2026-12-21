"""Scheduled read-only-source billing collector; writes only its own S3 ledger.

No permissions to change runners, jobs, deployments, budgets or the controller.
GitHub metadata tokens come from the separate read-only token issuer.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import argparse
import gzip
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from ledger import reconcile, owner_of
from github_metadata import Metadata, read_job_census
from configuration import activity_repos, apply_runner_cpu_evidence, repository_set, runner_cpu_evidence
from activity import build_activity

DEFAULT_METADATA_BUDGET = 40
DEFAULT_ACTIVITY_BUDGET = 40
MAX_METADATA_BUDGET = 200
GITHUB_RATE_RESERVE = 1500
DDB_READ_UNITS_PER_SECOND = 100
# Match crates/plane-aws/src/main.rs (JOB_SHARDS). Read legacy rows first,
# then let the controller's current copy win while its sweeper moves jobs.
JOB_PARTITIONS = ("job", *(f"job.{i}" for i in range(16)))

FIELDS = ("job_id", "run_id", "repo", "state", "at_ms", "launched_ms", "started_ms", "ended_ms",
          "cpu", "cost_usd", "usd_per_hour", "earlier_usd", "name", "workflow", "branch", "attempt", "machine_id")


def utcnow():
    return datetime.now(timezone.utc)


class Collector:
    def __init__(self, *, bootstrap=False):
        self.bootstrap = bootstrap
        self.plane = os.environ["PLANE_ID"]
        self.table = os.environ["SOURCE_TABLE"]
        self.bucket = os.environ["BILLING_BUCKET"]
        self.region = os.environ.get("AWS_REGION", "us-east-2")
        self.account = os.environ["ACCOUNT_ID"]
        self.allowed = set(repository_set("ALLOWED_REPOS"))
        if not self.allowed:
            raise ValueError("ALLOWED_REPOS must be configured")
        self.cpu_evidence = runner_cpu_evidence()
        self.now = utcnow()
        self.end = (self.now.date()+timedelta(days=1)).isoformat()
        start = self.now.date() - timedelta(days=int(os.environ.get("LOOKBACK_DAYS", "35")))
        if floor := os.environ.get("BILLING_START_DATE"):
            start = max(start, date.fromisoformat(floor))
        if start > self.now.date():
            raise ValueError("Billing start date is in the future")
        self.start = start.isoformat()
        config = Config(retries={"mode": "adaptive", "max_attempts": 5}, connect_timeout=8, read_timeout=25)
        self.s3 = boto3.client("s3", region_name=self.region, config=config)
        self.ddb = boto3.client("dynamodb", region_name=self.region, config=config)
        self.ce = boto3.client("ce", region_name="us-east-1", config=config)
        self.lambdas = boto3.client("lambda", region_name=self.region, config=config)
        self.tokens = {}
        self.api_calls = 0

    def get(self, key, default=None):
        try:
            result = self.s3.get_object(Bucket=self.bucket, Key=key)
            raw = result["Body"].read()
            return json.loads(gzip.decompress(raw) if result.get("ContentEncoding") == "gzip" else raw)
        except ClientError as error:
            if error.response["Error"]["Code"] in ["NoSuchKey", "404"]:
                return default
            raise

    def put(self, key, value):
        raw = json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=gzip.compress(raw, mtime=0), ContentEncoding="gzip",
                           ContentType="application/json", ServerSideEncryption="AES256")

    def job_items(self, partition):
        # A DynamoDB cursor is valid only for the partition that returned it.
        args = {"TableName": self.table, "KeyConditionExpression": "#p = :p", "ProjectionExpression": "#v",
                "ExpressionAttributeNames": {"#p": "p", "#v": "v"}, "ExpressionAttributeValues": {":p": {"S": partition}},
                "ConsistentRead": False, "Limit": 250, "ReturnConsumedCapacity": "TOTAL"}
        while True:
            page_started = time.monotonic()
            result = self.ddb.query(**args)
            capacity = float(result["ConsumedCapacity"]["CapacityUnits"])
            self.ddb_read_units = getattr(self, "ddb_read_units", 0) + capacity
            # One shared read budget, including empty pages and shard boundaries.
            delay = capacity / DDB_READ_UNITS_PER_SECOND - (time.monotonic() - page_started)
            if delay > 0:
                time.sleep(delay)
            yield from result.get("Items", [])
            if not result.get("LastEvaluatedKey"):
                break
            args["ExclusiveStartKey"] = result["LastEvaluatedKey"]

    def native_owners(self, billed_owners=()):
        cutoff = datetime.fromisoformat(self.start).replace(tzinfo=timezone.utc).timestamp()*1000-86400000
        owners = {int(k):v for k,v in self.get("state/worker-metadata.json", {}).items()
                  if v.get("at_ms", 0) >= cutoff and v.get("repo") in self.allowed}
        self.job_partition_counts = {}
        for partition in JOB_PARTITIONS:
            self.job_partition_counts[partition] = 0
            for item in self.job_items(partition):
                self.job_partition_counts[partition] += 1
                value = json.loads(item["v"]["S"])
                if value.get("provider") not in [None, "", "github"]:
                    continue  # GitLab has a separate job ID namespace.
                job_id = int(value["job_id"])
                # Cancellation can clear cloud/machine fields after a worker
                # served a differently requested GitHub job. An AWS-posted job
                # allocation tag independently proves its AWS identity; retain
                # that native CPU/lifecycle evidence instead of losing the
                # actual runner-owner join. A price/label alone proves nothing.
                posted_aws = not value.get('cloud') and job_id in billed_owners
                if (value.get("at_ms", 0) < cutoff or value.get("repo") not in self.allowed
                        or not (value.get("cloud") == "aws" or posted_aws)):
                    # A newer copy can also make the old row ineligible.
                    owners.pop(job_id, None)
                    continue
                safe = {k: value.get(k) for k in FIELDS}
                if posted_aws:safe['aws_identity_source']='aws_posted_job_allocation_tag'
                if safe["cost_usd"] is None and value.get("usd_per_hour") is not None and value.get("machine_id"):
                    elapsed = max(60000, (value.get("ended_ms") or int(self.now.timestamp()*1000)) - (value.get("launched_ms") or value["at_ms"]))
                    safe["cost_usd"] = float(Decimal(str(value.get("earlier_usd") or 0)) + Decimal(str(value["usd_per_hour"])) * Decimal(elapsed) / Decimal(3600000))
                owners[job_id] = safe
        for owner in owners.values():
            apply_runner_cpu_evidence(owner, getattr(self, "cpu_evidence", {}))
        # Whitelist only: native job rows may contain bootstrap material.
        self.put("state/worker-metadata.json", {str(k):v for k,v in owners.items()})
        return owners

    def billing(self, full=False):
        saved = self.get("state/billing-days.json", {})
        refresh = self.start if full or not saved or self.now.weekday() == 6 else max(self.start, (self.now.date()-timedelta(days=3)).isoformat())
        filters = [{"Tags": {"Key": "superci-plane", "Values": [self.plane]}},
                   {"Dimensions": {"Key": "SERVICE", "Values": ["AWS Cost Explorer"]}}]
        if project := os.environ.get("BILLING_PROJECT_TAG"):
            filters.append({"Tags": {"Key": "project", "Values": [project]}})
        scope = {"Or": filters}
        args = {"TimePeriod": {"Start": refresh, "End": self.end}, "Granularity": "DAILY", "Metrics": ["UnblendedCost"],
                "Filter": {"And": [{"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [self.account]}},
                                     {"Dimensions": {"Key": "RECORD_TYPE", "Values": ["Usage"]}}, scope]},
                "GroupBy": [{"Type": "TAG", "Key": "superci-job"}]}
        days = {}
        page_number = 0
        while True:
            result = self.ce.get_cost_and_usage(**args)
            page_number += 1
            for day in result.get("ResultsByTime", []):
                key = day["TimePeriod"]["Start"]
                output = days.setdefault(key, {"owners": {}, "shared": "0", "estimated": bool(day.get("Estimated", True))})
                output["estimated"] |= bool(day.get("Estimated", True))
                for group in day.get("Groups", []):
                    owner = group["Keys"][0].split("$", 1)[-1]
                    amount = Decimal(group["Metrics"]["UnblendedCost"]["Amount"])
                    if amount < 0:
                        raise ValueError("Negative Usage charge needs review; not silently redistributed")
                    if owner:
                        if not owner.isdigit():
                            raise ValueError("Unexpected job cost-allocation tag")
                        output["owners"][owner] = str(Decimal(output["owners"].get(owner, "0")) + amount)
                    else:
                        output["shared"] = str(Decimal(output["shared"]) + amount)
            if not result.get("NextPageToken"):
                break
            args["NextPageToken"] = result["NextPageToken"]
        # Replace, never increment, refreshed days: reruns and AWS revisions are idempotent.
        saved.update(days)
        saved = {k:v for k,v in saved.items() if self.start <= k < self.end}
        self.put("state/billing-days.json", saved)
        return saved, page_number

    def token(self, repo):
        if repo not in self.tokens:
            result = self.lambdas.invoke(FunctionName=os.environ["TOKEN_ISSUER"], InvocationType="RequestResponse",
                                         Payload=json.dumps({"repo": repo}).encode())
            payload = json.loads(result["Payload"].read())
            if result.get("FunctionError"):
                raise RuntimeError("Read-only GitHub token issuer failed")
            expected={"actions":"read","metadata":"read"}
            if os.environ.get('GITHUB_PR_READ')=='true' and repo in activity_repos():expected['pull_requests']='read'
            if payload.get("permissions") != expected:
                raise RuntimeError("Unexpected GitHub permissions")
            self.tokens[repo] = payload["token"]
        return self.tokens[repo]

    def github(self, repo, path, data=None):
        self.api_calls += 1
        if self.bootstrap:
            args=["gh", "api", path]
            if data is not None:args += ["--input", "-"]
            process = subprocess.run(args,input=json.dumps(data) if data is not None else None, capture_output=True, text=True, timeout=60)
            if process.returncode:
                status=re.search(r'HTTP ([1-5][0-9]{2})',process.stderr)
                raise RuntimeError('GitHub metadata HTTP '+status.group(1) if status else 'GitHub bootstrap metadata request failed')
            return json.loads(process.stdout)
        request = urllib.request.Request("https://api.github.com/"+path, data=json.dumps(data).encode() if data is not None else None,
                    headers={"Authorization": "Bearer "+self.token(repo), "Accept": "application/vnd.github+json",
                             "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "superci-billing-readonly"})
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                remaining = int(response.headers.get("X-RateLimit-Remaining", "5000"))
                if remaining < GITHUB_RATE_RESERVE:
                    raise RuntimeError("GitHub rate reserve preserved for CI controller")
                return json.load(response)
        except urllib.error.HTTPError as error:
            raise RuntimeError("GitHub metadata HTTP "+str(error.code)) from None

    def metadata(self, owners, budget=DEFAULT_METADATA_BUDGET):
        cache = self.get("state/run-metadata.json", {})
        byrun = defaultdict(list)
        for owner in owners.values():
            if owner.get("run_id"):
                byrun[(owner["repo"], int(owner["run_id"]))].append(owner)
        pending, changed, attempted = 0, 0, 0
        self.metadata_pending_by_day = defaultdict(int)
        def mark_pending(jobs):
            touched=set()
            for job in jobs:
                first=datetime.fromtimestamp(job["at_ms"]/1000,timezone.utc).date()
                last=datetime.fromtimestamp((job.get("ended_ms") or job.get("started_ms") or job["at_ms"])/1000,timezone.utc).date()
                while first<=last:
                    touched.add(first.isoformat());first+=timedelta(days=1)
            for day in touched:self.metadata_pending_by_day[day]+=1
        def terminal(job):
            return job.get("status")=="completed" or bool(job.get("completed_at") and job.get("conclusion"))
        def fetched_pending_days(records, native):
            # A complete API page can contain an unrelated hosted job still
            # running, or a queued job that has never executed on AWS. Neither
            # can hide past AWS CPU time. Only uncertain AWS execution blocks
            # its affected days; unstarted work keeps the open day pending.
            requested={int(j["job_id"]):j for j in native}
            touched=set()
            for job in records:
                assigned=owner_of(job.get("runner_name"),self.plane)
                if job.get("runner_name") and assigned is None:continue
                target=assigned is not None or int(job["id"]) in requested or any(str(x).startswith("superci") for x in (job.get("labels") or []))
                if not target:continue
                if assigned is not None and terminal(job) and job.get("started_at") and job.get("completed_at"):continue
                # Native started_ms records VM lifecycle, not execution of this
                # Actions job. A terminal job with no assigned runner and zero
                # steps cannot hide AWS execution time. Its VM charges remain
                # visible; missing runner/step evidence still blocks allocation.
                if assigned is None and terminal(job) and job.get('runner_id')==0 and job.get('steps_count')==0:
                    continue
                source=owners.get(assigned) or requested.get(int(job["id"]),{})
                if assigned is not None or source.get("started_ms"):
                    first=(datetime.fromisoformat(job["started_at"].replace("Z","+00:00")) if job.get("started_at") else datetime.fromtimestamp((source.get("started_ms") or source.get("at_ms") or self.now.timestamp()*1000)/1000,timezone.utc)).date()
                    last=datetime.fromtimestamp((source.get("ended_ms") or self.now.timestamp()*1000)/1000,timezone.utc).date()
                    while first<=last:
                        touched.add(first.isoformat());first+=timedelta(days=1)
                elif not terminal(job):
                    touched.add(self.now.date().isoformat())
            return touched
        def mark_fetched_pending(records, native):
            touched=fetched_pending_days(records,native)
            for day in touched:self.metadata_pending_by_day[day]+=1
            return bool(touched)
        errors = []
        # Newest runs first, with a persisted cache; subsequent scheduled passes
        # finish the historical backlog without exhausting GitHub's CI quota.
        for (repo, rid), jobs in sorted(byrun.items(), key=lambda kv:max(j["at_ms"] for j in kv[1]), reverse=True):
            key = repo+":"+str(rid)
            fingerprint = hashlib.sha256(json.dumps(sorted((j["job_id"], j.get("attempt"), j["state"]) for j in jobs)).encode()).hexdigest()
            previous = cache.get(key)
            age = self.now.timestamp() - float(previous.get("checked_epoch", 0)) if previous else 1e20
            # Recovering a cancelled controller record changes the native
            # fingerprint without changing immutable, already fetched GitHub
            # facts. Reuse only a complete census covering EVERY requested job
            # and attempt, with no uncertain AWS execution. New/missing jobs or
            # attempts still require a fresh API read and remain pending.
            if previous and previous.get('complete') and previous.get('fingerprint')!=fingerprint:
                known={(int(j['id']),int(j.get('run_attempt') or 1)) for j in previous.get('jobs',[])}
                expected={(int(j['job_id']),int(j.get('attempt') or 1)) for j in jobs}
                if expected<=known and not fetched_pending_days(previous['jobs'],jobs):
                    previous=previous|{'fingerprint':fingerprint};cache[key]=previous
            if previous and previous.get("fingerprint") == fingerprint and previous.get("complete") and (age < 86400 or max(j["at_ms"] for j in jobs) < (self.now-timedelta(days=3)).timestamp()*1000):
                continue
            if attempted >= budget:
                if previous and previous.get("fingerprint")==fingerprint:
                    if not previous.get("complete") and mark_fetched_pending(previous["jobs"],jobs):pending+=1
                else:
                    pending += 1
                    mark_pending(jobs)
                continue
            attempted += 1
            try:
                records = read_job_census(self.github,repo,rid,max_pages=10)
                safe = []
                for job in records:
                    if int(job.get("run_id", 0)) != rid:
                        raise ValueError("Run metadata identity mismatch")
                    safe.append({k:job.get(k) for k in ("id", "run_id", "run_attempt", "name", "runner_id", "runner_name", "labels", "started_at", "completed_at", "status", "conclusion")}
                                 | {"repo":repo, "workflow":jobs[0].get("workflow") or "Workflow", "branch":jobs[0].get("branch") or "",
                                    "steps_count":len(job['steps']) if isinstance(job.get('steps'),list) else None,
                                    "run_created_at":datetime.fromtimestamp(min(j["at_ms"] for j in jobs)/1000, timezone.utc).isoformat()})
                aws_pending = mark_fetched_pending(safe,jobs)
                complete = bool(safe) and all(terminal(j) for j in safe) and not aws_pending
                cache[key] = {"fingerprint":fingerprint, "checked_epoch":self.now.timestamp(), "complete":complete, "jobs":safe}
                if aws_pending:
                    pending += 1
                changed += 1
            except (RuntimeError, ValueError) as error:
                http = re.search(r"GitHub metadata HTTP (\d{3})", str(error))
                reason = "github_http_"+http.group(1) if http else "rate_reserve" if "rate reserve" in str(error) else "metadata_incomplete"
                errors.append({"repo":repo, "run_id":rid, "kind":type(error).__name__, "reason":reason})
                pending += 1
                mark_pending(jobs)
                if "rate reserve" in str(error):
                    budget = attempted
        valid = {repo+":"+str(rid) for repo,rid in byrun}
        cache = {k:v for k,v in cache.items() if k in valid}
        self.put("state/run-metadata.json", cache)
        executions = [job for run in cache.values() for job in run["jobs"]]
        return executions, pending, changed, errors

    def run(self, *, full=False, budget=DEFAULT_METADATA_BUDGET):
        billing, pages = self.billing(full)
        billed_owners={int(owner) for day in billing.values() for owner in day.get('owners',{})}
        owners = self.native_owners(billed_owners)
        executions, pending, changed, errors = self.metadata(owners, budget)
        native=self.get('state/run-metadata.json',{})
        activity_start=(self.now.date()-timedelta(days=5)).isoformat()
        activity_end=self.now.date().isoformat()
        index,combined,diagnostics=Metadata(self,budget=DEFAULT_ACTIVITY_BUDGET).collect(
            max(self.start,(self.now.date()-timedelta(days=6)).isoformat()),self.end,native)
        # Keep native runs outside the activity scope; prefer the freshest
        # complete source without ever duplicating the same job executions.
        executions=[]
        for key,cached in combined.items():
            run=index['runs'].get(key,{})
            for job in cached.get('jobs',[]):
                extra={'workflow':run['name'],'branch':run.get('head_branch',''),'run_created_at':run['created_at'],
                       'run_conclusion':run.get('conclusion')} if run else {}
                executions.append(job|extra)
        snapshot = reconcile(owners, executions, billing, plane=self.plane, start=self.start,
                             end=self.end, generated_at=self.now.isoformat(), metadata_pending=pending,
                             metadata_pending_by_day=self.metadata_pending_by_day)
        for row in snapshot['runs']:
            meta=index['runs'].get(row['repo']+':'+str(row['run_id']))
            if meta:
                row['github']={k:meta.get(k) for k in ('event','head_sha','head_branch','pr_numbers','pr_association_source','created_at','run_started_at','run_attempt','status','conclusion')}
        snapshot['activity']=build_activity(index,combined,snapshot,activity_start,activity_end)
        snapshot["collection"] = {"ce_pages":pages, "github_requests":self.api_calls, "runs_refreshed":changed,
                                   "ddb_read_capacity_units":getattr(self,"ddb_read_units",0), "ddb_read_units_per_second_limit":DDB_READ_UNITS_PER_SECOND,
                                   "ddb_rows_by_partition":self.job_partition_counts,
                                   "metadata_errors":errors[:50], "activity_metadata":diagnostics,
                                   "metadata_pending_by_day":dict(self.metadata_pending_by_day), "cadence_hours":6}
        snapshot["credits"] = {"allocation":"not_assigned_to_runs", "note":"AWS account credits, refunds and taxes are separate from resource Usage; posted does not mean invoice-final"}
        snapshot["generated_at_epoch_ms"] = int(self.now.timestamp()*1000)
        snapshot["scope_description"] = "Tagged SuperCI resources plus account Cost Explorer API charges; credits/refunds/tax and unrelated account services excluded"
        # A refresh publishes only after all financial conservation checks pass.
        self.put("snapshots/"+self.now.strftime("%Y-%m-%d/%H%M%S")+".json", snapshot)
        self.put("latest.json", snapshot)
        self.put("health.json", {"status":"partial" if pending else "ok", "last_success_utc":self.now.isoformat(),
                                 "metadata_pending_runs":pending})
        return {"status":"partial" if pending else "ok", "run_rows":len(snapshot["runs"]),
                "metadata_pending_runs":pending, "ce_pages":pages, "github_requests":self.api_calls,
                "aws_posted_usage_usd":snapshot["totals"].get("aws_posted_usage_usd", "0")}


def parse_metadata_budget(value):
    budget = int(value)
    if not 0 <= budget <= MAX_METADATA_BUDGET:
        raise ValueError(f"Metadata budget must be between 0 and {MAX_METADATA_BUDGET}")
    return budget


def handler(event, context):
    collector = Collector()
    try:
        result = collector.run(full=event.get("full_refresh") is True, budget=parse_metadata_budget(event.get("metadata_budget", DEFAULT_METADATA_BUDGET)))
        print(json.dumps(result))
        return result
    except Exception as error:
        # The last valid snapshot is preserved. Never log credentials or request bodies.
        collector.put("health.json", {"status":"error", "checked_at_utc":utcnow().isoformat(), "error_kind":type(error).__name__})
        raise RuntimeError("Billing refresh failed: "+type(error).__name__) from None


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bootstrap", action="store_true")
    parser.add_argument("--metadata-budget", type=parse_metadata_budget, default=DEFAULT_METADATA_BUDGET)
    parser.add_argument("--full-refresh", action="store_true")
    args = parser.parse_args()
    print(json.dumps(Collector(bootstrap=args.bootstrap).run(full=args.full_refresh, budget=args.metadata_budget)))

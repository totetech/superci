"""Deterministic AWS billing allocation. No network or credentials in this module.

AWS Usage charges are recorded before credits. Shared allocation is an explicit
accounting policy, never represented as AWS measuring an individual run.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
import re
import math

VERSION = 1
POLICY = "daily-vcpu-execution-seconds-v1"
ZERO = Decimal(0)
QUANTUM = Decimal("0.000000000001")


def money(value):
    result = Decimal(str(value))
    if not result.is_finite() or result < 0:
        raise ValueError("Expected finite nonnegative Usage charge")
    return result


def text(value):
    return format(value, "f")


def epoch(value):
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def owner_of(runner_name, plane):
    match = re.fullmatch(r"superci-" + re.escape(plane) + r"-(\d+)(?:-[A-Za-z0-9]+)?", runner_name or "")
    return int(match.group(1)) if match else None


def portions(start, end, cpu):
    """Clip an executed job to UTC days, using integer vCPU milliseconds."""
    if start is None or end is None or end <= start or cpu <= 0:
        return {}
    begin = datetime.fromtimestamp(start, timezone.utc)
    stop = datetime.fromtimestamp(end, timezone.utc)
    result = {}
    while begin < stop:
        midnight = begin.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        until = min(midnight, stop)
        result[begin.date().isoformat()] = max(1, int(round((until - begin).total_seconds() * 1000))) * cpu
        begin = until
    return result


def allocate(pool, weights):
    """Exact conservation, deterministic last-member rounding; no silent loss."""
    pool = money(pool)
    weights = {key: int(v) for key, v in weights.items() if v > 0}
    total = sum(weights.values())
    if not total:
        return {}, pool
    keys = sorted(weights)
    result, used = {}, ZERO
    for key in keys[:-1]:
        value = (pool * weights[key] / total).quantize(QUANTUM, rounding=ROUND_DOWN)
        result[key] = value
        used += value
    result[keys[-1]] = pool - used
    assert sum(result.values(), ZERO) == pool
    return result, ZERO


def hosted_price(job):
    """List-price estimate only. Unknown/self-hosted labels never become free."""
    labels = {str(x).lower() for x in job.get("labels", [])}
    if any(x.startswith("superci") for x in labels) or "self-hosted" in labels:
        return None
    joined = " ".join(sorted(labels))
    if "arm" in joined or "gpu" in joined:
        return None  # Architecture/GPU variants need an explicit rate mapping.
    if "windows" in joined:
        if "16core" in joined or "16-core" in joined:
            return Decimal("0.082")
        if any(re.fullmatch(r"windows-(?:latest|2022|2025|2025-vs2026)", x) for x in labels):
            return Decimal("0.010")
        return None
    if "macos" in joined:
        return None
    match = re.search(r"(?:linux64large|linux)(\d+)(?:core|-core)", joined)
    if match:
        return {2: Decimal("0.006"), 4: Decimal("0.012"), 8: Decimal("0.022"),
                16: Decimal("0.042"), 32: Decimal("0.082"), 64: Decimal("0.162")}.get(int(match.group(1)))
    if any(re.fullmatch(r"ubuntu-(?:latest|20\.04|22\.04|24\.04|26\.04)", x) for x in labels):
        return Decimal("0.006")
    return None


def equivalent_price(job, cpu):
    """Same-duration GitHub reference for minimum actual CPU/requested RAM."""
    # SuperCI parses label keys case-insensitively. Keep the final setting of
    # a queue label visible even if GitHub lists other labels after it.
    labels='/'.join(job.get('labels') or []).lower()
    requested=re.search(r'(?:^|/)cpu=(\d+)(?:/|$)',labels)
    ram=re.search(r'(?:^|/)ram=(\d+)(?:/|$)',labels)
    cores=max(int(cpu or 0),int(requested.group(1)) if requested else 0,(int(ram.group(1))+3)//4 if ram else 0)
    if cores<=0 or '/gpu=' in labels or '/os=windows' in labels or '/os=macos' in labels:return None
    table=[(2,'.005'),(4,'.008'),(8,'.014'),(16,'.026'),(32,'.050'),(64,'.098')] if '/arch=arm64' in labels else [(2,'.006'),(4,'.012'),(8,'.022'),(16,'.042'),(32,'.082'),(64,'.162'),(96,'.252')]
    return next((Decimal(p) for n,p in table if n>=cores),None)


def reconcile(owners, executions, billing_days, *, plane, start, end, generated_at, metadata_pending=0, metadata_pending_by_day=None):
    """Join *actual runner owner names* to executions, not requested job IDs.

    executions contains sanitized GitHub job records, including run metadata.
    billing_days[date] contains {owners: {id: amount}, shared: amount,
    estimated: bool}. Absence from AWS is pending, never a zero invoice.
    """
    owners = {int(k): v for k, v in owners.items()}
    rows, candidates, weights = {}, defaultdict(set), defaultdict(lambda: defaultdict(int))
    intervals = defaultdict(set)
    owner_weights = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    attempt_weights = defaultdict(lambda:defaultdict(lambda:defaultdict(int)))
    interval_attempts = defaultdict(set)
    interval_jobs = {}
    daily_amounts = defaultdict(lambda:defaultdict(lambda:{'direct':ZERO,'shared':ZERO,'github':ZERO,'unpriced':0}))
    seen_hosted = set()
    incomplete_hosted = defaultdict(int)
    for job in executions:
        repo = job["repo"]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("Invalid repository identity")
        attempt = int(job.get("run_attempt") or 1)
        key = (repo, int(job["run_id"]), 0)  # One developer run, including every attempt.
        if key not in rows:
            rows[key] = {"repo": repo, "run_id": key[1], "attempt": 0, "attempts": set(),
                         "workflow": job.get("workflow", ""), "branch": job.get("branch", ""),
                         "created_at": job.get("run_created_at", ""), "conclusion": job.get("run_conclusion"),
                         "expected_owners": set(), "posted_owners": set(), "posted_direct": ZERO,
                         "shared": ZERO, "estimated_worker": ZERO, "estimate_missing": 0,
                         "hosted": ZERO, "days": set()}
        rows[key]["attempts"].add(attempt)
        owner = owner_of(job.get("runner_name"), plane)
        if owner is not None:
            candidates[owner].add(key)
            rows[key]["expected_owners"].add(owner)
            begin, stop = epoch(job.get("started_at")), epoch(job.get("completed_at"))
            if begin is not None and stop is not None and stop > begin:
                intervals[(owner, begin, stop)].add(key)
                interval_attempts[(owner,begin,stop,key)].add(attempt)
                interval_jobs.setdefault((owner,begin,stop),job)
        else:
            begin, stop = epoch(job.get("started_at")), epoch(job.get("completed_at"))
            if job.get("conclusion") == "skipped":
                continue
            rate = hosted_price(job)
            if begin is not None and stop is not None and stop >= begin and rate is not None:
                signature = (key, job.get("name"), job.get("runner_name"), begin, stop)
                if signature in seen_hosted:
                    continue
                seen_hosted.add(signature)
                minutes = max(1, int((stop - begin + 59.999999) // 60))
                rows[key]["hosted"] += rate * minutes
            elif job.get("status") != "queued":
                incomplete_hosted[key] += 1

    # Reused workers are split by actual execution time. Identical executions
    # attributed to different runs are ambiguous and must remain unmatched.
    ambiguous = {owner for (owner, _, _), keys in intervals.items() if len(keys) > 1}
    mapping = {owner: keys for owner, keys in candidates.items() if owner in owners and owner not in ambiguous}
    blocked_days = set()
    for (owner, begin, stop), keys in intervals.items():
        if owner is not None and (owner not in mapping or int(owners[owner].get("cpu") or 0) <= 0):
            blocked_days.update(portions(begin, stop, 1))
        if owner not in mapping:
            continue
        key = next(iter(keys))
        cpu = int(owners[owner].get("cpu") or 0)
        for day, weight in portions(begin, stop, cpu).items():
            if start <= day < end:
                weights[day][key] += weight
                owner_weights[owner][day][key] += weight
                rows[key]["days"].add(day)
                attempt_weights[day][key][min(interval_attempts[(owner,begin,stop,key)])]+=weight
        rate=equivalent_price(interval_jobs[(owner,begin,stop)],cpu)
        duration=portions(begin,stop,1)
        reference,_=allocate(rate*max(1,math.ceil((stop-begin)/60)),duration) if rate is not None else ({},ZERO)
        for day in duration:
            if start<=day<end:
                if rate is None:daily_amounts[day][key]['unpriced']+=1
                else:daily_amounts[day][key]['github']+=reference[day]

    lifetime_weights = {}
    for owner, keys in mapping.items():
        lifetime = defaultdict(int)
        for daily in owner_weights[owner].values():
            for key, weight in daily.items(): lifetime[key] += weight
        lifetime_weights[owner] = lifetime
        estimate = owners[owner].get("cost_usd")
        if estimate is None or not lifetime:
            for key in keys: rows[key]["estimate_missing"] += 1
        else:
            shares, _ = allocate(estimate, lifetime)
            for key, value in shares.items(): rows[key]["estimated_worker"] += value

    def allocation_ready(day):
        pending = metadata_pending if metadata_pending_by_day is None else metadata_pending_by_day.get(day, 0)
        return pending == 0 and day not in blocked_days
    totals = {key: ZERO for key in ["aws_posted_usage_usd", "posted_direct_worker_usd", "unmatched_direct_usd",
                                  "shared_pool_usd", "allocated_shared_usd", "unallocated_shared_usd"]}
    days = []
    for day, bill in sorted(billing_days.items()):
        if not start <= day < end:
            continue
        direct = unmatched = ZERO
        for owner, amount in bill.get("owners", {}).items():
            value = money(amount)
            direct += value
            owner_id = int(owner)
            if owner_id not in mapping or not lifetime_weights.get(owner_id):
                unmatched += value
                if owner_id in ambiguous:
                    blocked_days.add(day)
                continue
            shares, left = allocate(value, owner_weights[owner_id].get(day) or lifetime_weights[owner_id])
            assert left == 0
            for key, charge in shares.items():
                rows[key]["posted_direct"] += charge
                rows[key]["posted_owners"].add(owner_id)
                rows[key]["days"].add(day)
                daily_amounts[day][key]['direct']+=charge
        shared = money(bill.get("shared", 0))
        # If metadata is incomplete, allocating its entire shared pool to the
        # visible subset would overcharge them. Keep that pool explicitly pending.
        allocation, unallocated = allocate(shared, weights[day]) if allocation_ready(day) else ({}, shared)
        for key, amount in allocation.items():
            rows[key]["shared"] += amount
            daily_amounts[day][key]['shared']+=amount
        assigned = sum(allocation.values(), ZERO)
        observed = direct + shared
        accounted = direct - unmatched + unmatched + assigned + unallocated
        assert observed == accounted
        for label, amount in [("aws_posted_usage_usd", observed), ("posted_direct_worker_usd", direct - unmatched),
                              ("unmatched_direct_usd", unmatched), ("shared_pool_usd", shared),
                              ("allocated_shared_usd", assigned), ("unallocated_shared_usd", unallocated)]:
            totals[label] += amount
        by_repo=defaultdict(lambda:{'direct':ZERO,'shared':ZERO,'github':ZERO,'unpriced':0})
        for (repo,_,_),amounts in daily_amounts[day].items():
            for label in ('direct','shared','github','unpriced'):by_repo[repo][label]+=amounts[label]
        days.append({"date": day, "aws_posted_usage_usd": text(observed), "matched_direct_usd": text(direct-unmatched),
                     "unmatched_direct_usd": text(unmatched), "shared_pool_usd": text(shared),
                     "allocated_shared_usd": text(assigned), "unallocated_shared_usd": text(unallocated),
                     "aws_estimated": bool(bill.get("estimated", True)),
                     "repositories":[{'repo':repo,'aws_posted_direct_usd':text(v['direct']),'allocated_shared_known_usd':text(v['shared']),
                                      'aws_posted_known_total_usd':text(v['direct']+v['shared']),
                                      'github_equivalent_migrated_usd':text(v['github']) if not v['unpriced'] else None,
                                      'unpriced_executions':v['unpriced'],'shared_allocation_complete':allocation_ready(day)} for repo,v in sorted(by_repo.items())]})

    output = []
    for key, row in sorted(rows.items(), key=lambda item: item[0], reverse=True):
        expected = row["expected_owners"]
        if not expected:
            continue  # This ledger covers runs with SuperCI workers.
        posted = row["posted_owners"]
        mapped = sum(owner in mapping for owner in expected)
        has_posted = bool(posted)
        pending = len(expected - posted)
        complete = has_posted and pending == 0 and mapped == len(expected) and all(allocation_ready(d) for d in row["days"])
        if not has_posted:
            status = "pending"
        elif not complete:
            status = "partial"
        elif any(billing_days.get(d, {}).get("estimated", True) for d in row["days"]):
            status = "posted_provisional"
        else:
            status = "posted_final"
        output.append({k: row[k] for k in ["repo", "run_id", "attempt", "workflow", "branch", "created_at", "conclusion"]} | {
            "attempts": sorted(row["attempts"]), "attempt_scope": "all_attempts",
            "estimated_worker_usd": None if row["estimate_missing"] or mapped != len(expected) else text(row["estimated_worker"]),
            "aws_posted_direct_usd": text(row["posted_direct"]) if has_posted else None,
            "allocated_shared_known_usd": text(row["shared"]),
            "aws_posted_known_total_usd": text(row["posted_direct"]+row["shared"]) if has_posted else None,
            "allocated_shared_usd": text(row["shared"]) if has_posted and all(allocation_ready(d) for d in row["days"]) else None,
            "aws_posted_plus_allocated_usd": text(row["posted_direct"]+row["shared"]) if has_posted and all(allocation_ready(d) for d in row["days"]) else None,
            "github_hosted_list_estimate_usd": text(row["hosted"]) if not incomplete_hosted[key] else None,
            "aws_posted_status": status, "owners_expected": len(expected), "owners_mapped": mapped,
            "owners_with_posted_rows": len(posted), "billing_days": sorted(row["days"]),
            "allocation_policy": POLICY, "includes_github_hosted": False,
            "github_equivalent_migrated_usd":None if any(daily_amounts[d][key]['unpriced'] for d in row['days']) else text(sum((daily_amounts[d][key]['github'] for d in row['days']),ZERO)),
            "coverage_complete": complete,
            "cost_days":[{'date':day,'aws_posted_direct_usd':text(daily_amounts[day][key]['direct']),
                          'allocated_shared_known_usd':text(daily_amounts[day][key]['shared']),
                          'aws_posted_known_total_usd':text(daily_amounts[day][key]['direct']+daily_amounts[day][key]['shared']),
                          'shared_allocation_complete':allocation_ready(day)} for day in sorted(row['days'])],
        })
    assert sum((money(r["aws_posted_direct_usd"]) for r in output if r["aws_posted_direct_usd"] is not None), ZERO) == totals["posted_direct_worker_usd"]
    assert sum((money(r["allocated_shared_known_usd"]) for r in output), ZERO) == totals["allocated_shared_usd"]
    return {"schema_version": VERSION, "plane_id": plane, "generated_at_utc": generated_at,
            "start_date": start, "end_date_exclusive": end, "currency": "USD",
            "cost_basis": "AWS Usage before credits/refunds/tax; allocations are not per-run AWS measurements",
            "allocation_policy": POLICY, "allocation_description": "Shared daily AWS charges allocated by actual executed vCPU milliseconds; idle/unmapped costs remain visible",
            "coverage": {"worker_records": len(owners), "mapped_worker_owners": len(mapping),
                         "reused_worker_owners": sum(len(keys)>1 for keys in mapping.values()),
                         "ambiguous_worker_owners": len(ambiguous), "metadata_pending_runs": metadata_pending},
            "totals": {k: text(v) for k,v in totals.items()}, "days": days, "runs": output}

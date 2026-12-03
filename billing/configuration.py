"""Run-time configuration shared by the collector and installation token issuer."""

import json
import os
import re


def repository_set(variable):
    values = tuple(dict.fromkeys(value.strip() for value in os.environ.get(variable, "").split(",") if value.strip()))
    if any(not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value) for value in values):
        raise ValueError(f"Invalid repository in {variable}")
    return values


def activity_repos():
    repos = repository_set("GITHUB_ACTIVITY_REPOS")
    if not set(repos).issubset(repository_set("ALLOWED_REPOS")):
        raise ValueError("Activity repositories must be in ALLOWED_REPOS")
    return repos


CPU_EVIDENCE_SOURCE = "verified CloudTrail RunInstances"


def runner_cpu_evidence():
    """Load exact-run exceptions backed by operator-verified instance evidence."""
    configured = json.loads(os.environ.get("VERIFIED_RUNNER_CPUS", "[]"))
    if not isinstance(configured, list):
        raise ValueError("VERIFIED_RUNNER_CPUS must be a JSON array")
    entries = {}
    allowed = set(repository_set("ALLOWED_REPOS"))
    for item in configured:
        if not isinstance(item, dict) or set(item) != {"repo", "run_id", "job_id", "vcpu"}:
            raise ValueError("CPU evidence requires repo, run_id, job_id and vcpu")
        repo, run, job, cpu = (item[key] for key in ("repo", "run_id", "job_id", "vcpu"))
        if not isinstance(repo, str) or repo not in allowed:
            raise ValueError("CPU evidence repository must be in ALLOWED_REPOS")
        if any(type(value) is not int or value <= 0 for value in (run, job, cpu)):
            raise ValueError("CPU evidence identifiers and vCPU count must be positive integers")
        identity = (repo, run, job)
        if identity in entries:
            raise ValueError("Duplicate CPU evidence identity")
        entries[identity] = cpu
    return entries


def apply_runner_cpu_evidence(record, entries):
    # A retained override is valid only while the corresponding evidence is
    # configured. Native scheduler CPU values always take precedence.
    source = record.get("cpu_source")
    if isinstance(source, str) and source.startswith(CPU_EVIDENCE_SOURCE):
        record["cpu"] = None
        record.pop("cpu_source")
    identity = (record.get("repo"), record.get("run_id"), record.get("job_id"))
    if not record.get("cpu") and identity in entries:
        record["cpu"] = entries[identity]
        record["cpu_source"] = CPU_EVIDENCE_SOURCE

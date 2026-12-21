"""Build offline Lambda packages and reviewable billing configuration."""

import argparse
import json
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

from collector import DEFAULT_ACTIVITY_BUDGET, DEFAULT_METADATA_BUDGET, JOB_PARTITIONS


ROOT = Path(__file__).resolve().parent
COLLECTOR_MEMORY_MB = 4096
COLLECTOR_TIMEOUT_SECONDS = 900
SCHEDULE = "rate(6 hours)"


def policies(*, account, region, bucket, table, collector, issuer, parameter):
    def logs(name):
        return {
            "Effect": "Allow",
            "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
            "Resource": f"arn:aws:logs:{region}:{account}:log-group:/aws/lambda/{name}:*",
        }

    return {
        "collector": {"Version": "2012-10-17", "Statement": [
            logs(collector),
            {"Effect": "Allow", "Action": ["dynamodb:Query"],
             "Resource": f"arn:aws:dynamodb:{region}:{account}:table/{table}",
             "Condition": {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": list(JOB_PARTITIONS)}}},
            {"Effect": "Allow", "Action": ["ce:GetCostAndUsage"], "Resource": "*"},
            {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": f"arn:aws:s3:::{bucket}"},
            {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"],
             "Resource": [f"arn:aws:s3:::{bucket}/{key}" for key in ("state/*", "snapshots/*", "latest.json", "health.json")]},
            {"Effect": "Allow", "Action": ["lambda:InvokeFunction"],
             "Resource": f"arn:aws:lambda:{region}:{account}:function:{issuer}"},
        ]},
        "issuer": {"Version": "2012-10-17", "Statement": [
            logs(issuer),
            {"Effect": "Allow", "Action": ["ssm:GetParameter"],
             "Resource": f"arn:aws:ssm:{region}:{account}:parameter{parameter}"},
        ]},
    }


def package(output, dependencies=None):
    output.mkdir(parents=True, exist_ok=True)
    with ZipFile(output / "collector.zip", "w", ZIP_DEFLATED) as archive:
        for name in ("collector.py", "ledger.py", "github_metadata.py", "activity.py", "configuration.py"):
            archive.write(ROOT / name, name)
    if dependencies is not None:
        if not (dependencies / "jwt" / "__init__.py").is_file():
            raise ValueError("Install the token issuer dependencies into the build directory first")
        with ZipFile(output / "issuer.zip", "w", ZIP_DEFLATED) as archive:
            for name in ("github_issuer.py", "configuration.py"):
                archive.write(ROOT / name, name)
            for file in sorted(dependencies.rglob("*")):
                if file.is_file() and "__pycache__" not in file.parts:
                    archive.write(file, file.relative_to(dependencies))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--issuer-dependencies", type=Path)
    args = parser.parse_args()
    package(args.output, args.issuer_dependencies)
    settings = {
        "collector_handler": "collector.handler",
        "collector_memory_mib": COLLECTOR_MEMORY_MB,
        "collector_timeout_seconds": COLLECTOR_TIMEOUT_SECONDS,
        "schedule": SCHEDULE,
        "metadata_budget": DEFAULT_METADATA_BUDGET,
        "activity_request_budget": DEFAULT_ACTIVITY_BUDGET,
    }
    (args.output / "collector-settings.json").write_text(json.dumps(settings, indent=2) + "\n")


if __name__ == "__main__":
    main()

# AWS runner billing reconciliation

This optional collector joins tagged AWS Usage charges with the GitHub job that
actually used each runner. It publishes a private per-run ledger and, when
activity reporting is enabled, PR-cycle and retry measurements. It does not
modify runners, GitHub jobs, the controller, or CI workflows.

Shared AWS charges are allocated by observed execution vCPU time. Work with
missing job or machine-size evidence remains pending. Unmatched charges are
reported separately, and allocations conserve the AWS total. GitHub-hosted
comparisons are list-price estimates. AWS credits, refunds, taxes and license
charges are outside the run allocations.

## Configuration

Use dedicated Lambda functions and a private, encrypted, versioned S3 bucket.
The collector's source access is DynamoDB Query on the job partition and AWS
Cost Explorer reads. Its writes are confined to its billing bucket. A separate
issuer reads the GitHub App private key from SSM and returns read-only
installation tokens scoped to one allowlisted repository. Neither function
requires an HTTP endpoint.

| Setting | Value |
| --- | --- |
| Collector runtime and handler | Python 3.12, `collector.handler` |
| Memory and timeout | 4,096 MiB, 900 seconds |
| Trigger and concurrency | Every 6 hours, one collector invocation at a time |
| Background DynamoDB pacing | 100 consumed capacity units per second |
| Default GitHub budgets | 40 native run refresh attempts and 40 additional activity API calls per refresh |
| Issuer handler | `github_issuer.handler` |

Set `PLANE_ID`, `SOURCE_TABLE`, `BILLING_BUCKET`, `ACCOUNT_ID`, `AWS_REGION`,
`TOKEN_ISSUER`, and the comma-separated `ALLOWED_REPOS` on the collector.
Set `APP_PARAMETER` and the same `ALLOWED_REPOS` on the issuer. The parameter
holds an App identifier and PEM. Use `GITHUB_ACTIVITY_REPOS` for the subset
whose workflow families should be tracked. The current activity classifier
recognizes the backend and RN POS workflow patterns. Set `GITHUB_PR_READ=true`
on both functions only if the installation granted that read permission.
Optional settings include `LOOKBACK_DAYS`, `BILLING_START_DATE` and
`BILLING_PROJECT_TAG`.

`python deploy.py --output <build-directory>` builds the collector package
and writes its settings locally. To build the token issuer, supply
`--issuer-dependencies <directory>` containing `PyJWT[crypto]` and its
dependencies built for the Lambda architecture/runtime. The `policies`
function builds policy templates given your existing resource names.
Packaging makes no AWS changes.

## Closed-run recovery and machine-size evidence

Run the backfill against an existing private ledger after authenticating
locally with the AWS and GitHub CLI. Supply the explicit bucket, AWS account,
plane, region and exclusive UTC end date:

```sh
ALLOWED_REPOS=example/backend python backfill.py \
  --bucket '<private-billing-bucket>' --account '<owner-account-id>' \
  --plane '<plane-id>' --region '<aws-region>' --end '<YYYY-MM-DD>' \
  --max-requests 200
```

This recovers old job histories with a global API request budget, retains a
1,500-request reserve, and uses conditional writes to avoid overwriting
concurrent updates or newer entries. Only complete recoveries are merged.
The local GitHub credential stays on the machine running the command.

If AWS launch evidence and the GitHub runner hostname independently establish
an instance size for a job whose scheduler CPU field is missing, provide the
verified values through the collector's private `VERIFIED_RUNNER_CPUS`
environment variable as a JSON array. Each object requires `repo`, `run_id`,
`job_id` and `vcpu`. Match the exact repo, run and job, and record the source
evidence in the private operational log. Leave the variable unset when there
is no verified evidence. The collector will never override scheduler CPU data
or use the evidence entry to establish AWS ownership.

## Local dashboard mirror

Set `SUPERCI_BILLING_SNAPSHOT` to the path where the dashboard should read the
ledger JSON. With local AWS access to the private bucket:

```sh
BILLING_DASHBOARD_SNAPSHOT="$SUPERCI_BILLING_SNAPSHOT" python sync_dashboard.py
```

Supply `BILLING_BUCKET`, `PLANE_ID` and `ACCOUNT_ID` as above, and set the AWS
CLI profile and region via its normal environment. Use `--loop` for a
ten-minute refresh. The mirror keeps the last valid snapshot if the refresh
fails, and rejects an oversized snapshot or a mismatched plane. Keep local
ledger files private.

## Offline tests

```sh
python -m pip install -r requirements.txt
python -m unittest discover
```

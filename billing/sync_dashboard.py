"""Mirror a private billing snapshot without replacing the last valid copy on error."""

from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time


MAX_BYTES = 40_000_000


def once():
    dest = Path(os.environ["BILLING_DASHBOARD_SNAPSHOT"]).expanduser()
    bucket = os.environ["BILLING_BUCKET"]
    plane = os.environ["PLANE_ID"]
    account = os.environ["ACCOUNT_ID"]
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".billing-", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        result = subprocess.run(
            ["aws", "s3api", "get-object", "--bucket", bucket,
             "--expected-bucket-owner", account, "--key", "latest.json", str(temporary)],
            capture_output=True, timeout=60,
        )
        if result.returncode:
            raise RuntimeError("AWS billing snapshot refresh unavailable")
        if temporary.stat().st_size > MAX_BYTES:
            raise ValueError("Billing snapshot exceeds local size bound")
        with temporary.open("rb") as raw:
            gzip_header = raw.read(2) == b"\x1f\x8b"
            raw.seek(0)
            if gzip_header:
                with gzip.GzipFile(fileobj=raw) as compressed:
                    data = compressed.read(MAX_BYTES + 1)
            else:
                data = raw.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("Decompressed billing snapshot exceeds local size bound")
        snapshot = json.loads(data)
        if snapshot.get("schema_version") != 1 or snapshot.get("plane_id") != plane:
            raise ValueError("Unexpected ledger identity")
        temporary.write_bytes(data)
        temporary.chmod(0o600)
        temporary.replace(dest)
        print(datetime.now(timezone.utc).isoformat(), "billing snapshot synchronized", flush=True)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loop", action="store_true")
    args = parser.parse_args()
    while True:
        try:
            once()
        except Exception as error:
            print(datetime.now(timezone.utc).isoformat(), type(error).__name__, "last good billing snapshot retained", flush=True)
            if not args.loop:
                raise SystemExit(1) from None
        if not args.loop:
            break
        time.sleep(600)


if __name__ == "__main__":
    main()

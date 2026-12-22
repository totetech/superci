# Updating the Tote AWS controller

The Tote build uses the `single-job-partition` feature in `superci-plane-aws`. This keeps existing and new job records in the DynamoDB `job` partition. An earlier controller can still find live work during a rollback. Queue order, spending limits, private images, region rules, runner groups and the physical CPU limit stay in the existing configuration. Leave automatic placement off unless the team opts into it.

## Deploying a controller update

1. Confirm that the current table uses the `kinds` layout and that `job.0` through `job.15` are empty. A partially migrated table also needs a sharded controller. Verify the current code digest, saved rollback package, AWS region, private images and network ownership.
2. Run `cargo test --locked -p superci-plane-aws` and repeat with `--features single-job-partition`. Run the core, compatibility, billing and launcher checks on the same revision.
3. Build with `./build.sh` or use `cargo zigbuild --locked --release --target aarch64-unknown-linux-musl -p superci-plane-aws --features single-job-partition`. Package the executable as `bootstrap` with the existing converter utility and its license. Check the ARM64 architecture and package digest.
4. Update only the control plane function code with the revision ID from the preflight. Verify the resulting code digest, authenticated status, CPU reservations, queue age, new job starts and completions. Check that no settings, limits or routing changed.
5. If the new controller stops accepting jobs, restore the verified previous package using the new revision ID. Recheck the queue before retrying any work. Preserve live jobs and reservations.

## Keeping cache helpers available

The controller checks for a cache executable with its own version before it starts saving live job logs in S3. An upgrade that only replaces the controller can leave the new version without its helpers.

1. Before switching controller versions, publish the matching cache and layer executables from the same release to each active region. The current Linux x86 runners use `superci/cache-<version>-x86_64` and `superci/layers-<version>-x86_64`. Keep the previous version available for rollback.
2. Confirm the checksum and size of each uploaded object. A HEAD request for a helper must have no expiration date. Restrict the 32-day lifecycle rules to temporary data prefixes. Keep the one-day staging rule and the one-day cleanup for incomplete uploads. An older provisioning client may reinstall a bucket-wide expiration rule.
3. After provisioning, verify these rules in each region. Allow up to ten minutes for cached readiness checks to refresh. Compare new `glive` pointers with the timestamps and sizes of their S3 objects under `live/`. The controller selects the first ready log bucket across regions. A numbered inline chunk after the refresh period indicates fallback to DynamoDB.

## Checking Spot runners that did not start

Once a launch has had 90 seconds to start, a sweep can retry a queued job if AWS confirms that the exact tagged machine terminated. If GitHub still lists the Spot runner, its ID and name must match and it must be offline and idle. The controller checks the job under its launch lease, retires the stale registration, and checks that the job is still queued and unassigned. It leaves busy runners and uncertain results for a later check. A job can receive at most two replacement launches.

## Migrating the job table separately

The standard upstream AWS build starts writing to 16 partitions. Before enabling this layout, install the dual-read billing collector and grant its role query access to the legacy partition and the 16 exact shard keys. Verify its snapshot and AWS totals. Test migration and rollback on a copy, including concurrent work. Once any sharded job has been written, use a rollback version that can read both layouts. A single-partition build cannot safely operate on that table.

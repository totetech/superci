# Optional AWS runner policies

Set these keys as JSON in the control plane's runtime settings. They are optional. Without them, existing routing and organization runner group 1 remain the defaults.

- `GITHUB_RUNNER_GROUPS` binds an additional label to a GitHub repository name, numeric repository ID, and organization runner group ID. A different repository cannot register using that label. Set `require_pinned_image` to require a matching AWS image for the repository. Jobs with that requirement stay on AWS even if an external launcher is available.
- `AWS_IMAGE_PINS` and optional additional `AWS_IMAGE_PINS_*` keys pin an AWS image per region for one GitHub repository and OS. Linux pins apply to non-GPU x64 jobs that request `image=ubuntu22`. Windows pins apply to non-GPU Windows x64 jobs and require `"os":"windows"`. Required or applicable pins that are missing for a region do not fall back to a public image. Ubuntu 22.04 on AWS always requires an explicit pin.
- `AWS_JOB_REGION_RULES` can narrow the existing pool regions for a named workflow and list of jobs on a non-default branch with a specified prefix. The repository name and ID must both match.
- `AWS_LABEL_REGION_PREFERENCES` tries a region first for a matching GitHub repository name, ID, and full runner label. It cannot expand any region restriction. If the first region has no capacity, the other enabled regions remain available. Job status records the preference and the region actually used.

Example settings with fictional repository, ID and AMI values:

```text
GITHUB_RUNNER_GROUPS=[{"repository":"example/app","repository_id":77,"label":"superciapp","group_id":8,"require_pinned_image":true}]
AWS_IMAGE_PINS={"repository":"example/app","os":"linux","regions":{"us-east-1":{"id":"ami-00000000000000001","disk_gb":60}}}
AWS_IMAGE_PINS_WINDOWS={"repository":"example/app","os":"windows","regions":{"us-east-1":{"id":"ami-00000000000000002","disk_gb":100}}}
AWS_JOB_REGION_RULES=[{"repo":"example/app","repo_id":77,"workflow":"CI","branch_prefix":"pilot/","jobs":["test"],"regions":["us-east-1"]}]
AWS_LABEL_REGION_PREFERENCES=[{"repo":"example/app","repo_id":77,"label":"superciapp/cpu=4/ram=16/image=ubuntu22","preferred_region":"us-east-1"}]
```

Use a GitHub runner group whose access rules allow the intended repository. Configure an AMI for each region that should serve a job requiring a pinned image.

"""Isolated issuer. Collector never receives the App signing key.

Only one-repository, read-only installation tokens are issued.
No HTTP endpoint; invocation is granted only to the dedicated collector role.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request

import boto3
import jwt

from configuration import activity_repos, repository_set


def api(path, bearer, data=None):
    request = urllib.request.Request("https://api.github.com" + path,
        data=None if data is None else json.dumps(data).encode(),
        headers={"Authorization": "Bearer " + bearer, "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "superci-billing-readonly"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        # Do not serialize request/response bodies containing authentication material.
        raise RuntimeError("GitHub token issuer HTTP " + str(error.code)) from None


def handler(event, context):
    repo = event.get("repo", "")
    allowed = set(repository_set("ALLOWED_REPOS"))
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or repo not in allowed:
        raise ValueError("Repository is outside the billing allowlist")
    if set(event) != {"repo"}:
        raise ValueError("Only a repository can be requested")
    parameter = boto3.client("ssm").get_parameter(Name=os.environ["APP_PARAMETER"], WithDecryption=True)
    app = json.loads(parameter["Parameter"]["Value"])
    now = int(time.time())
    bearer = jwt.encode({"iat": now-30, "exp": now+300, "iss": str(app["id"])}, app["pem"], algorithm="RS256")
    installation = api("/repos/"+repo+"/installation", bearer)
    permissions={"actions":"read","metadata":"read"}
    if os.environ.get('GITHUB_PR_READ')=='true' and repo in activity_repos():
        permissions['pull_requests']='read'
    token = api("/app/installations/"+str(int(installation["id"]))+"/access_tokens", bearer,
                {"repositories": [repo.split("/",1)[1]], "permissions": permissions})
    if token.get("permissions") != permissions:
        raise RuntimeError("GitHub returned unexpected installation permissions")
    return {"token": token["token"], "expires_at": token["expires_at"], "permissions": token["permissions"]}

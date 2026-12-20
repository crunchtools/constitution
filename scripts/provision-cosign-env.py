#!/usr/bin/env python3
"""Provision the fleet cosign key into each signing repo's `cosign-signing` environment.

The key and its password live as secrets of each signing
repo's `cosign-signing` environment, which deploys only from the default branch
and `v*.*.*` release tags. They are never organization or repository secrets:
those reach every job on every branch, and the environment is the only thing
keeping a pull request branch away from the key. The repos are `cosign_signers`
in fleet.toml; this script is how the one operator-held copy of
the key reaches all of them, and how it is rotated.

The environment is only as tight as the refs it trusts, so the gate has three
parts, and the secrets are set only once all three read back correctly:

- the environment: custom deployment policies, exactly the default branch and
  the `v*.*.*` tag pattern;
- a tag ruleset on `refs/tags/v*.*.*` restricting creation, update and
  deletion, bypassed only by the release App (`cosign_release_app`, which tags
  merged release pull requests). Not organization admins: seats push and call
  create_release as an org admin, so that bypass would let any seat tag. Without
  the ruleset, anyone who can push could tag a pull request's commit and run its
  workflow with the key;
- the default branch's effective rules (organization rulesets included): no
  force-push, no deletion, a pull request required, each from a ruleset that
  only the release App, or no one, can bypass. This one is verified, not
  written: branch rules are the organization ruleset's to set.

It also refuses while any existing `v*.*.*` tag names a commit the default
branch does not carry: the ruleset stops new tags, not ones made before it.

Before any call to GitHub, it derives the piped key's public half with
`cosign public-key` and refuses, writing nothing, unless it is
keys/crunchtools-bootc.pub: images signed with any other key fail every
verification against the fleet's key.

Running it again changes nothing but the two secret values. The key (the PEM
block) and then the password, on one line, arrive on stdin; neither is echoed,
written or passed in argv.

`--check` reads only names and settings: which repos are provisioned, and which
COSIGN_* secrets still exist outside the environments, in a repo or anywhere in
the organization, stale copies some branch's jobs can read. It cannot compare a
stored key with the fleet's: GitHub never returns a secret's value.

The gh token needs admin on every repo it touches (environments and their
secrets, rulesets) and, for `--check`, read access to organization secrets
(`admin:org`); a fine-grained token needs Administration, Environments and
Secrets read and write, and organization Secrets read.

Usage:
    { cat cosign.key; pass show crunchtools/cosign-password; } | provision-cosign-env.py
    provision-cosign-env.py --only rhel10-bootc-server < key-and-password
    provision-cosign-env.py --check [--only ashigaru,developer]
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from functools import partial
from pathlib import Path

ORG = "crunchtools"
ENV = "cosign-signing"
SECRETS = ("COSIGN_PRIVATE_KEY", "COSIGN_PASSWORD")
TAG = "v*.*.*"
RULESET = "cosign release tags"
TAG_RULES = ("creation", "deletion", "update")
BRANCH_RULES = ("deletion", "non_fast_forward", "pull_request")
# TAG as GitHub matches it (fnmatch, `*` never crossing `/`).
RELEASE_TAG = re.compile(r"^v[^/]*\.[^/]*\.[^/]*$")
FLEET = Path(__file__).resolve().parents[1] / "fleet.toml"
FLEET_PUB = Path(__file__).resolve().parents[1] / "keys" / "crunchtools-bootc.pub"
PEM_END = re.compile(r"^-----END [A-Z0-9 ]*PRIVATE KEY-----$")

# subprocess.run, or a test's stand-in with the same keywords.
Runner = Callable[..., subprocess.CompletedProcess]
USAGE = 2


class Refused(Exception):
    pass


def fleet() -> dict:
    return tomllib.loads(FLEET.read_text())["fleet"]


def signers(only: str | None) -> list[str]:
    """`cosign_signers`, or the comma-separated subset in `only`; nothing outside the list."""
    listed = fleet()["cosign_signers"]
    if not only:
        return list(listed)
    wanted = only.split(",")
    unknown = [name for name in wanted if name not in listed]
    if unknown:
        raise Refused(f"not in cosign_signers (fleet.toml): {', '.join(unknown)}")
    return wanted


def read_secrets(text: str) -> tuple[str, str]:
    """The PEM private key, then a single line holding its password. Errors never quote either."""
    lines = text.splitlines()
    end = next((i for i, line in enumerate(lines) if PEM_END.match(line)), None)
    if end is None or not lines[0].startswith("-----BEGIN "):
        raise Refused("stdin does not start with a PEM private key block")
    rest = lines[end + 1 :]
    if len(rest) != 1 or not rest[0]:
        raise Refused("expected exactly one non-empty password line after the key")
    return "\n".join(lines[: end + 1]) + "\n", rest[0]


def pem_body(pem: str) -> str:
    """A PEM block's base64, whitespace dropped, so line wrapping never matters."""
    return "".join(line.strip() for line in pem.splitlines() if not line.startswith("-----"))


def fleet_key(key: str, password: str, runner: Runner) -> None:
    """Refuse unless the key's public half is keys/crunchtools-bootc.pub.

    Neither secret goes in argv or an environment: cosign reads the key from an
    inherited pipe and, with no COSIGN_PASSWORD set and stdin not a terminal, the
    password verbatim from stdin. Its stderr is not quoted.
    """
    env = {name: value for name, value in os.environ.items() if not name.startswith("COSIGN_")}
    read, write = os.pipe()
    try:
        # A key is a few hundred bytes, far under a pipe's buffer: this never blocks.
        os.write(write, key.encode())
        os.close(write)
        cmd = ["cosign", "public-key", "--key", f"/dev/fd/{read}"]
        res = runner(
            cmd,
            env=env,
            pass_fds=(read,),
            input=password,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        raise Refused("cosign is not installed; it derives the key's public half") from None
    finally:
        os.close(read)
    if res.returncode != 0:
        raise Refused(f"cosign could not open the key with that password (exit {res.returncode})")
    if pem_body(res.stdout) != pem_body(FLEET_PUB.read_text()):
        raise Refused(f"the key's public half is not {FLEET_PUB.name}: not the fleet key")


class Gh:
    def __init__(self, runner: Runner):
        self.runner = runner
        self.error = ""

    def api(self, path: str, method: str = "GET", body: dict | None = None) -> dict | None:
        """Parsed JSON, or None when GitHub refuses (404, no admin)."""
        cmd = ["gh", "api", "-X", method, path]
        if body is not None:
            cmd += ["--input", "-"]
        stdin = json.dumps(body) if body is not None else None
        self.error = ""
        res = self.runner(cmd, input=stdin, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            # gh's own message (HTTP status and GitHub's reason); request bodies hold no secret.
            self.error = res.stderr.strip()
            return None
        return json.loads(res.stdout) if res.stdout.strip() else {}

    def must(self, path: str, method: str = "GET", body: dict | None = None) -> dict:
        found = self.api(path, method, body)
        if found is None:
            raise Refused(f"{method} {path} failed: {self.error or 'no reason given'}")
        return found

    def listed(self, path: str, key: str | None = None) -> list[dict]:
        """Every page's items (a page is a list, or an object holding `key`).

        A refused page is an error, never an empty list.
        """
        sep = "&" if "?" in path else "?"
        cmd = ["gh", "api", "--paginate", "--slurp", f"{path}{sep}per_page=100"]
        res = self.runner(cmd, input=None, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise Refused(f"GET {path} failed: {res.stderr.strip() or 'no reason given'}")
        pages = json.loads(res.stdout)
        return [item for page in pages for item in (page if key is None else page.get(key) or [])]

    def set_secret(self, repo: str, name: str, value: str) -> None:
        cmd = ["gh", "secret", "set", name, "--env", ENV, "--repo", repo]
        res = self.runner(cmd, input=value, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            # gh echoes nothing of the value it read from stdin.
            raise Refused(f"setting {name} in {ENV} failed: {res.stderr.strip()}")


def names(gh: Gh, path: str) -> set[str]:
    return {item["name"] for item in gh.listed(path, "secrets")}


def bypass_actors(gh: Gh) -> list[dict]:
    """The release App alone: never org admins, whose token every seat's create_release holds."""
    app = gh.must(f"apps/{fleet()['cosign_release_app']}")["id"]
    return [{"actor_type": "Integration", "actor_id": app, "bypass_mode": "always"}]


def actor_keys(actors: list[dict]) -> set[tuple]:
    return {(a["actor_type"], a["actor_id"], a.get("bypass_mode", "always")) for a in actors}


def ruleset_body(actors: list[dict]) -> dict:
    return {
        "name": RULESET,
        "target": "tag",
        "enforcement": "active",
        "bypass_actors": actors,
        "conditions": {"ref_name": {"include": [f"refs/tags/{TAG}"], "exclude": []}},
        "rules": [{"type": rule} for rule in TAG_RULES],
    }


def policies(gh: Gh, repo: str) -> dict[tuple[str, str], int]:
    found = gh.listed(
        f"repos/{repo}/environments/{ENV}/deployment-branch-policies", "branch_policies"
    )
    return {(p["name"], p.get("type") or "branch"): p["id"] for p in found}


def find_ruleset(gh: Gh, repo: str) -> dict | None:
    """This repo's own tag ruleset of that name, in full, or None."""
    summaries = gh.listed(f"repos/{repo}/rulesets?includes_parents=false&targets=tag")
    ours = [s for s in summaries if s["name"] == RULESET]
    return gh.must(f"repos/{repo}/rulesets/{ours[0]['id']}") if ours else None


def environment(gh: Gh, repo: str) -> dict | None:
    """The environment, or None when it does not exist; any other refusal is an error."""
    env = gh.api(f"repos/{repo}/environments/{ENV}")
    if env is None and "HTTP 404" not in gh.error:
        raise Refused(
            f"GET repos/{repo}/environments/{ENV} failed: {gh.error or 'no reason given'}"
        )
    return env


def environment_problems(gh: Gh, repo: str, default: str, env: dict) -> list[str]:
    rule = env.get("deployment_branch_policy") or {}
    if (
        rule.get("protected_branches") is not False
        or rule.get("custom_branch_policies") is not True
    ):
        return [f"{ENV} is not limited to custom branch policies"]
    have, want = set(policies(gh, repo)), {(default, "branch"), (TAG, "tag")}
    return [] if have == want else [f"{ENV} deploys from {sorted(have)}, not {sorted(want)}"]


def ruleset_problems(ruleset: dict, actors: list[dict]) -> list[str]:
    ref = (ruleset.get("conditions") or {}).get("ref_name") or {}
    rules = {rule["type"] for rule in ruleset.get("rules") or []}
    problems = []
    if ruleset.get("target") != "tag" or ruleset.get("enforcement") != "active":
        problems.append(f"'{RULESET}' is not an active tag ruleset")
    if ref.get("include") != [f"refs/tags/{TAG}"] or ref.get("exclude"):
        problems.append(f"'{RULESET}' does not cover exactly refs/tags/{TAG}")
    if not set(TAG_RULES) <= rules:
        problems.append(f"'{RULESET}' lacks {sorted(set(TAG_RULES) - rules)}")
    if actor_keys(ruleset.get("bypass_actors") or []) != actor_keys(actors):
        problems.append(f"'{RULESET}' bypass is not exactly the release App")
    return problems


def tag_problems(ruleset: dict | None, actors: list[dict]) -> list[str]:
    return [f"no '{RULESET}' tag ruleset"] if ruleset is None else ruleset_problems(ruleset, actors)


def tight(gh: Gh, repo: str, ruleset_id: int, actors: list[dict]) -> bool:
    """Whether no one but the release App can bypass this ruleset (no one at all is tight).

    A bypass list the token cannot read counts as loose.
    """
    path = f"repos/{repo}/rulesets/{ruleset_id}?includes_parents=true"
    ruleset = gh.must(path)
    return "bypass_actors" in ruleset and actor_keys(ruleset["bypass_actors"]) <= actor_keys(actors)


def branch_problems(gh: Gh, repo: str, default: str, actors: list[dict]) -> list[str]:
    """Each required rule on the default branch, from a ruleset few can bypass.

    The rules come from every active ruleset, organization ones included. A rule
    holds if at least one ruleset enforcing it is bypassed by no one but the
    release App: bypassing one ruleset leaves the others.
    """
    rules = gh.listed(f"repos/{repo}/rules/branches/{default}")
    seen: dict[int, bool] = {}
    problems = []
    for kind in BRANCH_RULES:
        ids = sorted({rule["ruleset_id"] for rule in rules if rule["type"] == kind})
        for ruleset_id in ids:
            if ruleset_id not in seen:
                seen[ruleset_id] = tight(gh, repo, ruleset_id, actors)
        if not ids:
            problems.append(f"{default} has no '{kind}' rule")
        elif not any(seen[i] for i in ids):
            problems.append(f"{default}'s '{kind}' rule can be bypassed by others (or unreadable)")
    return problems


def tag_commit(gh: Gh, repo: str, ref: dict) -> str:
    """The commit a tag ref names, through any annotated tag objects."""
    target = ref["object"]
    while target["type"] == "tag":
        target = gh.must(f"repos/{repo}/git/tags/{target['sha']}")["object"]
    return str(target["sha"])


def stray_tags(gh: Gh, repo: str, default: str) -> list[str]:
    """Release tags whose commit the default branch does not carry.

    The ruleset stops new ones; a tag made before it could still name a pull
    request's commit, and the environment would deploy it.
    """
    problems = []
    for ref in gh.listed(f"repos/{repo}/git/matching-refs/tags/v"):
        name = ref["ref"].removeprefix("refs/tags/")
        if not RELEASE_TAG.match(name):
            continue
        sha = tag_commit(gh, repo, ref)
        status = gh.must(f"repos/{repo}/compare/{default}...{sha}").get("status")
        if status not in ("identical", "behind"):
            problems.append(f"tag {name} is not on {default}")
    return problems


def gate_problems(
    gh: Gh, repo: str, default: str, actors: list[dict], env: dict | None
) -> list[str]:
    missing = [f"no {ENV} environment"]
    return (
        (missing if env is None else environment_problems(gh, repo, default, env))
        + tag_problems(find_ruleset(gh, repo), actors)
        + branch_problems(gh, repo, default, actors)
        + stray_tags(gh, repo, default)
    )


def stale(gh: Gh, repo: str) -> list[str]:
    """COSIGN_* outside the environment that this repo's jobs, on any branch, can read.

    Both lists must be read: a refused read is an error, never "none found".
    actions/organization-secrets lists the org secrets this repo can read.
    """
    found = []
    for scope, path in (("repo", "actions/secrets"), ("org", "actions/organization-secrets")):
        for name in sorted(names(gh, f"repos/{repo}/{path}")):
            if name.startswith("COSIGN_"):
                found.append(f"stale {scope} secret {name}")
    return found


def org_stale(gh: Gh) -> list[str]:
    """Every COSIGN_* organization secret, whichever repos it is scoped to."""
    # Names and scopes only: GitHub never returns a secret's value.
    entries = gh.listed(f"orgs/{ORG}/actions/secrets", "secrets")
    return [
        f"stale org secret {e['name']} (visibility {e.get('visibility', 'unknown')})"
        for e in sorted(entries, key=lambda e: e["name"])
        if e["name"].startswith("COSIGN_")
    ]


def check(gh: Gh, repo: str, actors: list[dict]) -> list[str]:
    default = gh.must(f"repos/{repo}")["default_branch"]
    env = environment(gh, repo)
    problems = gate_problems(gh, repo, default, actors, env)
    # A missing environment has no secrets to list (GitHub answers 404).
    if env is not None:
        missing = set(SECRETS) - names(gh, f"repos/{repo}/environments/{ENV}/secrets")
        problems += [f"{ENV} lacks {name}" for name in sorted(missing)]
    return problems + stale(gh, repo)


def provision_gate(gh: Gh, repo: str, default: str, actors: list[dict]) -> None:
    rule = {"protected_branches": False, "custom_branch_policies": True}
    gh.must(f"repos/{repo}/environments/{ENV}", "PUT", {"deployment_branch_policy": rule})
    have, want = policies(gh, repo), {(default, "branch"), (TAG, "tag")}
    path = f"repos/{repo}/environments/{ENV}/deployment-branch-policies"
    for extra in set(have) - want:
        gh.must(f"{path}/{have[extra]}", "DELETE")
    for name, kind in sorted(want - set(have)):
        gh.must(path, "POST", {"name": name, "type": kind})
    ruleset = find_ruleset(gh, repo)
    if ruleset is None:
        gh.must(f"repos/{repo}/rulesets", "POST", ruleset_body(actors))
    elif ruleset_problems(ruleset, actors):
        gh.must(f"repos/{repo}/rulesets/{ruleset['id']}", "PUT", ruleset_body(actors))


def provision(gh: Gh, repo: str, key: str, password: str, actors: list[dict]) -> list[str]:
    """Gate first, read back, then the secrets. Returns stale copies to delete."""
    default = gh.must(f"repos/{repo}")["default_branch"]
    provision_gate(gh, repo, default, actors)
    problems = gate_problems(gh, repo, default, actors, environment(gh, repo))
    if problems:
        raise Refused(f"gate not in place, no secret set: {'; '.join(problems)}")
    # Two writes, not one: if the second fails, the pair is mismatched and
    # promote's key check fails closed; rerunning the script repairs it.
    gh.set_secret(repo, "COSIGN_PRIVATE_KEY", key)
    gh.set_secret(repo, "COSIGN_PASSWORD", password)
    return stale(gh, repo)


def run_repo(gh: Gh, repo: str, secrets: tuple[str, str] | None, actors: list[dict]) -> bool:
    """One repo; True when it is provisioned and clean."""
    if secrets is None:
        problems = check(gh, repo, actors)
        print(f"{repo}: {'; '.join(problems) or 'provisioned'}")
        return not problems
    notes = provision(gh, repo, *secrets, actors)
    print(f"{repo}: key and password set in {ENV} (default branch and {TAG} tags only)")
    for note in notes:
        print(f"{repo}: {note}: delete it, every branch can read it", file=sys.stderr)
    return True


def guarded(label: str, step: Callable[[], bool]) -> bool:
    """Run one step; a failure is reported and the next step still runs.

    Refused carries our own text (paths, secret names, gh's HTTP error). Any
    other exception is reported by type alone: its message could quote data.
    """
    try:
        return step()
    except Refused as err:
        reason = str(err)
    except Exception as err:
        reason = f"failed with {type(err).__name__}"
    print(f"{label}: {reason}", file=sys.stderr)
    return False


def org_report(gh: Gh) -> bool:
    found = org_stale(gh)
    for note in found:
        print(f"{ORG} (org): {note}")
    return not found


def main(argv: list[str] | None = None, runner: Runner = subprocess.run) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--only", help="comma-separated repo names from cosign_signers")
    parser.add_argument(
        "--check", action="store_true", help="report; read and change nothing secret"
    )
    args = parser.parse_args(argv)
    gh = Gh(runner)
    try:
        repos = [f"{ORG}/{name}" for name in signers(args.only)]
        secrets = None if args.check else read_secrets(sys.stdin.read())
        if secrets is not None:
            fleet_key(*secrets, runner)
    except Refused as err:
        print(f"error: {err}", file=sys.stderr)
        return USAGE
    actors: list[dict] = []

    def load_actors() -> bool:
        actors.extend(bypass_actors(gh))
        return True

    if not guarded("release App", load_actors):
        return 1
    ok = guarded(f"{ORG} (org)", lambda: org_report(gh)) if secrets is None else True
    for repo in repos:
        ok = guarded(repo, partial(run_repo, gh, repo, secrets, actors)) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

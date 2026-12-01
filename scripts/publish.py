"""Publish upstream Windows DB bundles to this repository's per-commit releases."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

SOURCE = "ATTWoWAddon/AllTheThings"
DESTINATION = "ATTWoWAddon/AllTheThings-DB"
WORKFLOW = ".github/workflows/ParserDistribution.yml"
WORKFLOW_ID = 437414375
SHA = re.compile(r"[0-9a-f]{40}")
HASH = re.compile(r"[0-9a-f]{64}")
TRUSTED_BRANCHES = ("master", "CI-test")


def gh(*args, optional=False, **kwargs):
    result = subprocess.run(["gh", *args], capture_output=True, **kwargs)
    if result.returncode:
        detail = result.stderr.decode().strip()
        if optional and ("HTTP 404" in detail or "release not found" in detail.lower()):
            return None
        raise RuntimeError(detail or f"gh {args[0]} failed")
    return result.stdout


def source_api(path):
    endpoint = f"repos/{SOURCE}/{path}"
    try:
        return json.loads(gh("api", endpoint))
    except RuntimeError as error:
        # A token issued to the DB repository may lack access to a public
        # Actions endpoint. The same official read-only metadata is public.
        if not re.search(r"HTTP (403|404)", str(error)):
            raise
        with urllib.request.urlopen(f"https://api.github.com/{endpoint}", timeout=30) as response:
            return json.load(response)


def release_info(sha):
    data = gh("release", "view", f"db-{sha}", "--repo", DESTINATION, "--json",
              "tagName,name,isDraft,isPrerelease,assets,url", optional=True)
    return json.loads(data) if data is not None else None


def trusted_run(run, sha):
    if (not SHA.fullmatch(sha) or run["path"] != WORKFLOW or run["workflow_id"] != WORKFLOW_ID or
        any(run[key]["full_name"] != SOURCE for key in ("repository", "head_repository"))):
        raise ValueError("Unexpected source commit, workflow path, or repository")
    branch = run["head_branch"]
    if run["event"] == "push" and branch in TRUSTED_BRANCHES and run["head_sha"] == sha:
        return
    if run["event"] == "workflow_dispatch" and branch == "master":
        status = source_api(f"compare/{sha}...{run['head_sha']}?per_page=1")["status"]
        if status in ("identical", "ahead"):
            return
    raise ValueError("Only upstream master or CI-test pushes and verified master rebuilds qualify")


def source_bundle(sha, run_id):
    if not SHA.fullmatch(sha) or not re.fullmatch(r"[1-9][0-9]*", run_id):
        raise ValueError("Expected a full lowercase source SHA and a positive run ID")
    run = source_api(f"actions/runs/{run_id}")
    trusted_run(run, sha)
    jobs = source_api(f"actions/runs/{run_id}/jobs?filter=latest&per_page=100")["jobs"]
    builds = [job for job in jobs if job["name"] == "build" and job["conclusion"] == "success"
              and "windows-latest" in job["labels"]]
    if len(builds) != 1:
        raise ValueError(f"Run {run_id} needs one successful Windows DB build")
    name = f"db-bundle-sha1-{sha}"
    response = source_api(f"actions/runs/{run_id}/artifacts?per_page=100")
    artifacts = response["artifacts"]
    if len(artifacts) != response["total_count"]:
        raise ValueError("Unexpected source artifact pagination")
    matches = [a for a in artifacts if a["name"] == name and not a["expired"]
               and str(a["workflow_run"]["id"]) == run_id
               and a["workflow_run"]["head_sha"] == run["head_sha"]]
    if len(matches) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", matches[0]["digest"] or ""):
        raise ValueError(f"Missing or ambiguous verified Actions artifact {name}")
    prefix = f"db-proof-sha1-{sha}-"
    receipts = [a for a in artifacts if a["name"].startswith(prefix)]
    receipt = None
    if receipts:
        if len(receipts) != 1 or receipts[0]["expired"] or receipts[0]["workflow_run"] != matches[0]["workflow_run"]:
            raise ValueError("Ambiguous or expired source build receipt")
        fields = receipts[0]["name"][len(prefix):].split("-")
        if len(fields) != 2 or not all(HASH.fullmatch(d) for d in fields):
            raise ValueError("Malformed source build receipt")
        receipt = {name: "sha256:" + value for name, value in zip(pair_names(sha), fields)}
    return run, matches[0], receipt


def pair_names(sha):
    return [f"db-sha1-{sha}.{ext}" for ext in ("zip", "sha256")]


def file_digest(path):
    with path.open("rb") as f:
        return "sha256:" + hashlib.file_digest(f, "sha256").hexdigest()


def download(artifact, target):
    path = f"repos/{SOURCE}/actions/artifacts/{artifact['id']}/zip"
    with target.open("wb") as output:
        result = subprocess.run(["gh", "api", path], stdout=output, stderr=subprocess.PIPE)
    if result.returncode:
        detail = result.stderr.decode().strip()
        if re.search(r"HTTP (401|403|404)", detail):
            print(f"Upstream Actions download unavailable to the DB token: {detail}")
            return False
        raise RuntimeError(f"Official Actions download failed: {detail}")
    if file_digest(target) != artifact["digest"] or target.stat().st_size != artifact["size_in_bytes"]:
        raise ValueError("Downloaded ZIP differs from the source GitHub Actions artifact digest")
    return True


def verify_pair(archive, manifest):
    expected = {}
    for line in manifest.read_text(encoding="utf-8-sig").splitlines():
        digest, sep, name = line.partition("  ")
        path = PurePosixPath(name)
        if (not sep or not HASH.fullmatch(digest) or name in expected or not path.parts or
            path.is_absolute() or ".." in path.parts or path.as_posix() != name or "\\" in name):
            raise ValueError("Invalid or duplicate DB checksum entry")
        expected[name] = digest
    with zipfile.ZipFile(archive) as db:
        members = db.infolist()
        if not expected or len(members) != len(expected) or set(db.namelist()) != expected.keys():
            raise ValueError("DB ZIP contents differ from the SHA-256 manifest")
        for member in members:
            with db.open(member) as data:
                if member.is_dir() or hashlib.file_digest(data, "sha256").hexdigest() != expected[member.filename]:
                    raise ValueError(f"Checksum mismatch: {member.filename}")
    print(f"Verified {len(expected)} DB files.")
    return expected


def unpack_pair(outer, sha, temp):
    names = pair_names(sha)
    with zipfile.ZipFile(outer) as bundle:
        if sorted(bundle.namelist()) != sorted(names):
            raise ValueError("Actions artifact must contain exactly the two source-SHA assets")
        files = [temp / name for name in names]
        for path in files:
            with bundle.open(path.name) as src, path.open("wb") as dst:
                shutil.copyfileobj(src, dst)
    return verify_pair(*files)


def verify_release(info, sha, expected, partial=False):
    if info["tagName"] != f"db-{sha}" or info["name"] != sha:
        raise ValueError("Release title/tag differs from source SHA")
    remote = {asset["name"]: asset["digest"] for asset in info["assets"]}
    if any(name not in expected or digest != expected[name] for name, digest in remote.items()):
        raise ValueError("Existing release asset differs; refusing to overwrite")
    if not partial and remote != expected:
        raise ValueError("Published assets differ from the verified Actions pair")
    return set(remote)


def tracked_paths(sha, checkout):
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip()
    if head != sha:
        raise ValueError("Source checkout does not match the upstream commit")
    tracked = subprocess.check_output(["git", "ls-files", "-z", "--", "db"], cwd=checkout)
    return sorted(p.decode("utf-8")[3:] for p in tracked.split(b"\0") if p)


def reproduce(sha, checkout, output):
    # The receipt independently verifies the bytes of both reconstructed files.
    paths = tracked_paths(sha, checkout)
    archive, manifest = [output / name for name in pair_names(sha)]
    checksums = []
    with zipfile.ZipFile(archive, "w") as bundle:
        for name in paths:
            data = (checkout / "db" / name).read_bytes()
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            bundle.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED)
            checksums.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")
    manifest.write_bytes("".join(checksums).encode("utf-8"))


def prepare(sha, run_id, output, checkout):
    _, artifact, receipt = source_bundle(sha, run_id)
    output.mkdir(parents=True, exist_ok=True)
    files = [output / name for name in pair_names(sha)]
    with tempfile.TemporaryDirectory() as directory:
        outer = Path(directory) / "upstream.zip"
        if download(artifact, outer):
            expected = unpack_pair(outer, sha, output)
            if not receipt:
                # Older runs can contain a valid bundle that predates the Git parity gate.
                tracked = {name: file_digest(checkout / "db" / name).split(":", 1)[1]
                           for name in tracked_paths(sha, checkout)}
                if tracked != expected:
                    raise ValueError("Historical artifact differs from its tracked Git snapshot")
        elif receipt:
            reproduce(sha, checkout, output)
            verify_pair(*files)
        else:
            raise ValueError("Cannot download the verified source artifact, and this build has no public receipt. "
                             "Rebuild the source commit using the receipt-producing workflow.")
    digests = {f.name: file_digest(f) for f in files}
    if receipt and receipt != digests:
        raise ValueError("Prepared assets differ from the original Windows build receipt")
    record = {"commit": sha, "run_id": run_id, "artifact_digest": artifact["digest"], "assets": digests}
    (output / "verification.json").write_text(json.dumps(record), encoding="utf-8")


def verify_public_assets(tag, expected):
    for name, expected_digest in expected.items():
        url = f"https://github.com/{DESTINATION}/releases/download/{tag}/{name}"
        with urllib.request.urlopen(url, timeout=60) as data:
            actual = "sha256:" + hashlib.file_digest(data, "sha256").hexdigest()
        if actual != expected_digest:
            raise ValueError(f"Public asset differs from the verified build: {name}")


def publish(sha, run_id, output):
    run, artifact, receipt = source_bundle(sha, run_id)
    files = [output / name for name in pair_names(sha)]
    verify_pair(*files)
    expected = {f.name: file_digest(f) for f in files}
    record = json.loads((output / "verification.json").read_text(encoding="utf-8"))
    if record != {"commit": sha, "run_id": run_id, "artifact_digest": artifact["digest"], "assets": expected}:
        raise ValueError("Release inputs differ from the verified read-only preparation")
    if receipt and expected != receipt:
        raise ValueError("Release inputs differ from the upstream build receipt")
    tag = f"db-{sha}"
    repo_args = ["--repo", DESTINATION]
    info = release_info(sha)
    prerelease = run["head_branch"] == "CI-test"
    if info is None:
        notes = output / "notes.md"
        notes.write_text(f"Built from [AllTheThings commit {sha}](https://github.com/{SOURCE}/commit/{sha}) "
                         f"by [Parser Distribution run {run_id}](https://github.com/{SOURCE}/actions/runs/{run_id}).\n",
                         encoding="utf-8")
        args = ["release", "create", tag, *repo_args, "--title", sha, "--draft",
                "--notes-file", str(notes), "--target", os.getenv("GITHUB_SHA", "main"), "--latest=false"]
        if prerelease:
            args.append("--prerelease")
        gh(*args)
        info = release_info(sha)
    if info["isDraft"] and info["isPrerelease"] != prerelease:
        raise ValueError("Existing draft publication channel differs from the source branch")
    existing = verify_release(info, sha, expected, partial=info["isDraft"])
    if info["isDraft"]:
        missing = [str(f) for f in files if f.name not in existing]
        if missing:
            gh("release", "upload", tag, *missing, *repo_args)
        verify_release(release_info(sha), sha, expected)
        gh("release", "edit", tag, *repo_args, "--draft=false", "--latest=false")
    elif info["isPrerelease"] and not prerelease:
        # The same immutable pair can land on master after the CI-test preview.
        gh("release", "edit", tag, *repo_args, "--prerelease=false", "--latest=false")
    result = release_info(sha)
    verify_release(result, sha, expected)
    if result["isDraft"] or (not prerelease and result["isPrerelease"]):
        raise ValueError("Release did not reach the requested publication channel")
    print(result["url"])
    verify_public_assets(tag, expected)


def recent_receipts():
    # GitHub lists repository artifacts newest first. Stop after the source
    # workflow's seven-day retention window instead of scanning its full history.
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    page = 1
    by_commit = {}
    pattern = re.compile(r"db-proof-sha1-([0-9a-f]{40})-([0-9a-f]{64})-([0-9a-f]{64})")
    while True:
        artifacts = source_api(f"actions/artifacts?per_page=100&page={page}")["artifacts"]
        if not artifacts:
            break
        old_page = True
        for artifact in artifacts:
            if datetime.fromisoformat(artifact["created_at"].replace("Z", "+00:00")) < cutoff:
                continue
            old_page = False
            match = pattern.fullmatch(artifact["name"])
            run = artifact.get("workflow_run") or {}
            if (not match or artifact["expired"] or run.get("head_branch") not in TRUSTED_BRANCHES
                or run.get("repository_id") != run.get("head_repository_id")):
                continue
            sha = match[1]
            by_commit.setdefault(sha, []).append((str(run["id"]), run["head_branch"]))
        if old_page or len(artifacts) < 100:
            break
        page += 1

    # Process the oldest pending SHA first. One malformed/untrusted receipt
    # cannot starve a newer legitimate build or consume a publication slot.
    count = 0
    for sha, ids in reversed(by_commit.items()):
        release = release_info(sha)
        if release and not release["isDraft"]:
            names = pair_names(sha)
            if (release["name"] == sha and len(release["assets"]) == 2 and
                {a["name"] for a in release["assets"]} == set(names) and
                all(re.fullmatch(r"sha256:[0-9a-f]{64}", a["digest"] or "") for a in release["assets"])):
                if not release["isPrerelease"] or not any(branch == "master" for _, branch in ids):
                    continue
                ids = [(i, branch) for i, branch in ids if branch == "master"]
            else:
                print(f"Existing incomplete or conflicting public release for {sha}; skipping.")
                continue
        selected = None
        receipts = set()
        for run_id, branch in dict.fromkeys(ids):
            try:
                _, _, receipt = source_bundle(sha, run_id)
            except ValueError as error:
                print(f"Skipping ineligible run {run_id}: {error}")
                continue
            if receipt:
                receipts.add(tuple(sorted(receipt.items())))
                selected = run_id if branch == "master" else selected or run_id
        if len(receipts) > 1:
            print(f"Trusted runs disagree on the bundle for {sha}; skipping.")
        elif selected:
            yield sha, selected
            count += 1
            if count == 12:
                break


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("discover", "prepare", "publish"))
    parser.add_argument("--source", type=Path, default=Path("source"))
    parser.add_argument("--output", type=Path, default=Path("assets"))
    args = parser.parse_args()
    sha, run_id = os.getenv("SOURCE_SHA", ""), os.getenv("SOURCE_RUN_ID", "")
    if args.command == "discover":
        if sha or run_id or os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch":
            source_bundle(sha, run_id)
            candidates = [(sha, run_id)]
        else:
            candidates = recent_receipts()
        builds = [{"sha": s, "run_id": r} for s, r in candidates]
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("builds=" + json.dumps(builds), file=output)
    elif args.command == "prepare":
        prepare(sha, run_id, args.output, args.source)
    else:
        publish(sha, run_id, args.output)


if __name__ == "__main__":
    main()

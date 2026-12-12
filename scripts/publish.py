"""Publish upstream Windows DB bundles to this repository's weekly releases."""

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
from functools import lru_cache
from pathlib import Path, PurePosixPath

SOURCE = "ATTWoWAddon/AllTheThings"
DESTINATION = "ATTWoWAddon/AllTheThings-DB"
WORKFLOW = ".github/workflows/ParserDistribution.yml"
OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
ASSET_LIMIT = 1000
WEEKLY_NOTES = (
    "Windows-built AllTheThings databases for source commits with committer dates in this UTC ISO week. "
    "Bundles can come from master or CI-test. Each asset label identifies its source branch and "
    "[Parser Distribution](https://github.com/ATTWoWAddon/AllTheThings/actions/workflows/ParserDistribution.yml) "
    "run. Asset filenames include the Git object format and the "
    "[source commit](https://github.com/ATTWoWAddon/AllTheThings/commits)."
)
LABEL = re.compile(r"(?:master|CI-test) https://github\.com/ATTWoWAddon/AllTheThings/actions/runs/[1-9][0-9]*")
# GitHub's asset digests and the two build receipt digests stay SHA-256.
# The per-file algorithm is carried by the manifest suffix and new receipts.
ASSET_HASH = re.compile(r"[0-9a-f]{64}")
LEGACY_FILE_HASH = "sha256"
FILE_HASHES = {"sha256": hashlib.sha256}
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


def object_format(sha):
    if not OID.fullmatch(sha):
        raise ValueError("Expected a full lowercase Git SHA-1 or SHA-256 object ID")
    return "sha1" if len(sha) == 40 else "sha256"


def asset_key(sha):
    return f"{object_format(sha)}-{sha}"


def weekly_tag(sha):
    commit = source_api(f"git/commits/{sha}")
    if commit["sha"] != sha:
        raise ValueError("Upstream returned a different source commit")
    timestamp = datetime.fromisoformat(commit["committer"]["date"].replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        raise ValueError("The source commit has no time zone")
    year, week, _ = timestamp.astimezone(timezone.utc).isocalendar()
    return f"db-{year:04d}-W{week:02d}"


def release_info(tag):
    # gh release view also finds our drafts before the tag is public.
    data = gh("release", "view", tag, "--repo", DESTINATION, "--json",
              "tagName,name,isDraft,isPrerelease,isImmutable,databaseId,url", optional=True)
    if data is None:
        return None
    info = json.loads(data)
    endpoint = f"repos/{DESTINATION}/releases/{info['databaseId']}/assets?per_page=100"
    pages = json.loads(gh("api", endpoint, "--paginate", "--slurp"))
    info["assets"] = [asset for page in pages for asset in page]
    return info


@lru_cache(maxsize=1)
def workflow_id():
    workflow = source_api("actions/workflows/" + WORKFLOW.rsplit("/", 1)[1])
    if workflow["path"] != WORKFLOW:
        raise ValueError("GitHub returned an unexpected source workflow")
    return workflow["id"]


def trusted_run(run, sha):
    if (not OID.fullmatch(sha) or run["path"] != WORKFLOW or run["workflow_id"] != workflow_id() or
        any((run.get(key) or {}).get("full_name") != SOURCE for key in ("repository", "head_repository"))):
        raise ValueError("Unexpected source commit, workflow path, or repository")
    branch = run["head_branch"]
    if run["event"] == "push" and branch in TRUSTED_BRANCHES and run["head_sha"] == sha:
        return
    if (run["event"] == "workflow_dispatch" and branch == "master" and
        OID.fullmatch(run["head_sha"]) and len(run["head_sha"]) == len(sha)):
        status = source_api(f"compare/{sha}...{run['head_sha']}?per_page=1")["status"]
        if status in ("identical", "ahead"):
            return
    raise ValueError("Only upstream master or CI-test pushes and verified master rebuilds qualify")


def eligible_for_schedule(run, sha):
    # A manual master backfill already passed the ancestry check in trusted_run.
    if run["event"] != "push":
        return True
    branch = run["head_branch"]
    try:
        comparison = source_api(f"compare/{sha}...{branch}?per_page=1")
    except (urllib.error.HTTPError, RuntimeError) as error:
        if getattr(error, "code", None) != 404 and not re.search(r"HTTP 404\b", str(error)):
            raise
        if isinstance(error, urllib.error.HTTPError):
            error.close()
        print(f"Skipping {sha}: no comparison available with {branch}")
        return False
    status = comparison["status"]
    if status in ("identical", "ahead"):
        return True
    if status not in ("behind", "diverged"):
        raise RuntimeError(f"Unexpected comparison status for {sha} and {branch}: {status}")
    print(f"Skipping {sha}: no longer reachable from {branch}")
    return False


def source_bundle(sha, run_id):
    if not OID.fullmatch(sha) or not re.fullmatch(r"[1-9][0-9]*", run_id):
        raise ValueError("Expected a full lowercase source SHA and a positive run ID")
    run = source_api(f"actions/runs/{run_id}")
    trusted_run(run, sha)
    jobs = source_api(f"actions/runs/{run_id}/jobs?filter=latest&per_page=100")["jobs"]
    builds = [job for job in jobs if job["name"] == "build" and job["conclusion"] == "success"
              and "windows-latest" in job["labels"]]
    if len(builds) != 1:
        raise ValueError(f"Run {run_id} needs one successful Windows DB build")
    name = f"db-bundle-{asset_key(sha)}"
    response = source_api(f"actions/runs/{run_id}/artifacts?per_page=100")
    artifacts = response["artifacts"]
    if len(artifacts) != response["total_count"]:
        raise ValueError("Unexpected source artifact pagination")
    matches = [a for a in artifacts if a["name"] == name and not a["expired"]
               and str(a["workflow_run"]["id"]) == run_id
               and a["workflow_run"]["head_sha"] == run["head_sha"]]
    if len(matches) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", matches[0]["digest"] or ""):
        raise ValueError(f"Missing or ambiguous verified Actions artifact {name}")
    prefix = f"db-proof-{asset_key(sha)}-"
    receipts = [a for a in artifacts if a["name"].startswith(prefix)]
    receipt = None
    if receipts:
        if len(receipts) != 1 or receipts[0]["expired"] or receipts[0]["workflow_run"] != matches[0]["workflow_run"]:
            raise ValueError("Ambiguous or expired source build receipt")
        receipt = parse_receipt(sha, receipts[0]["name"][len(prefix):])
    return run, matches[0], receipt


def pair_names(sha, algorithm=LEGACY_FILE_HASH):
    if algorithm not in FILE_HASHES:
        raise ValueError("Unsupported file hash algorithm")
    return [f"db-{asset_key(sha)}.{ext}" for ext in ("zip", algorithm)]


def parse_receipt(sha, payload):
    # Algorithm names can contain hyphens (e.g. sha3-256). Only the final
    # two fields are fixed-width digests of the ZIP and manifest.
    fields = payload.rsplit("-", 2)
    # Older receipts carried only the ZIP and manifest digests.
    algorithm = fields.pop(0) if len(fields) == 3 else LEGACY_FILE_HASH
    if len(fields) != 2 or not all(ASSET_HASH.fullmatch(d) for d in fields):
        raise ValueError("Malformed source build receipt")
    return {name: "sha256:" + value for name, value in zip(pair_names(sha, algorithm), fields)}


def manifest_hash(manifest):
    algorithm = manifest.suffix[1:]
    if algorithm not in FILE_HASHES:
        raise ValueError("Unsupported file hash algorithm")
    return FILE_HASHES[algorithm]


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
    new_hash = manifest_hash(manifest)
    width = new_hash().digest_size * 2
    checksum = re.compile(rf"[0-9a-f]{{{width}}}")
    expected = {}
    for line in manifest.read_text(encoding="utf-8-sig").splitlines():
        digest, sep, name = line.partition("  ")
        path = PurePosixPath(name)
        if (not sep or not checksum.fullmatch(digest) or name in expected or not path.parts or
            path.is_absolute() or ".." in path.parts or path.as_posix() != name or "\\" in name):
            raise ValueError("Invalid or duplicate DB checksum entry")
        expected[name] = digest
    with zipfile.ZipFile(archive) as db:
        members = db.infolist()
        if not expected or len(members) != len(expected) or set(db.namelist()) != expected.keys():
            raise ValueError("DB ZIP contents differ from the checksum manifest")
        for member in members:
            with db.open(member) as data:
                if member.is_dir() or hashlib.file_digest(data, new_hash).hexdigest() != expected[member.filename]:
                    raise ValueError(f"Checksum mismatch: {member.filename}")
    print(f"Verified {len(expected)} DB files.")
    return expected


def unpack_pair(outer, files):
    names = [path.name for path in files]
    with zipfile.ZipFile(outer) as bundle:
        if sorted(bundle.namelist()) != sorted(names):
            raise ValueError("Actions artifact must contain exactly the two source-SHA assets")
        for path in files:
            with bundle.open(path.name) as src, path.open("wb") as dst:
                shutil.copyfileobj(src, dst)
    return verify_pair(*files)


def verify_legacy(info, sha, expected):
    if info["tagName"] != f"db-{sha}" or info["name"] != sha:
        raise ValueError("Release title/tag differs from source SHA")
    remote = {asset["name"]: asset["digest"] for asset in info["assets"]}
    if any(name not in expected or digest != expected[name] for name, digest in remote.items()):
        raise ValueError("Existing release asset differs; refusing to overwrite")
    if info["isDraft"] or remote != expected:
        raise ValueError("Published assets differ from the verified Actions pair")
    return set(remote)


def tracked_paths(sha, checkout):
    fmt = object_format(sha)
    actual_format = subprocess.check_output(["git", "rev-parse", "--show-object-format"],
                                            cwd=checkout, text=True).strip()
    if actual_format != fmt:
        raise ValueError("Source checkout object format differs from the requested commit")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip()
    if head != sha:
        raise ValueError("Source checkout does not match the upstream commit")
    tracked = subprocess.check_output(["git", "ls-files", "-z", "--", "db"], cwd=checkout)
    return sorted(p.decode("utf-8")[3:] for p in tracked.split(b"\0") if p)


def reproduce(sha, checkout, archive, manifest):
    # The receipt independently verifies the bytes of both reconstructed files.
    paths = tracked_paths(sha, checkout)
    new_hash = manifest_hash(manifest)
    checksums = []
    with zipfile.ZipFile(archive, "w") as bundle:
        for name in paths:
            data = (checkout / "db" / name).read_bytes()
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            bundle.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED)
            checksums.append(f"{new_hash(data).hexdigest()}  {name}\n")
    manifest.write_bytes("".join(checksums).encode("utf-8"))


def prepare(sha, run_id, output, checkout):
    _, artifact, receipt = source_bundle(sha, run_id)
    output.mkdir(parents=True, exist_ok=True)
    files = [output / name for name in (receipt or pair_names(sha))]
    with tempfile.TemporaryDirectory() as directory:
        outer = Path(directory) / "upstream.zip"
        if download(artifact, outer):
            expected = unpack_pair(outer, files)
            if not receipt:
                # Older runs can contain a valid bundle that predates the Git parity gate.
                new_hash = manifest_hash(files[1])
                tracked = {name: new_hash((checkout / "db" / name).read_bytes()).hexdigest()
                           for name in tracked_paths(sha, checkout)}
                if tracked != expected:
                    raise ValueError("Historical artifact differs from its tracked Git snapshot")
        elif receipt:
            reproduce(sha, checkout, *files)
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
    files = [output / name for name in (receipt or pair_names(sha))]
    verify_pair(*files)
    expected = {f.name: file_digest(f) for f in files}
    record = json.loads((output / "verification.json").read_text(encoding="utf-8"))
    if record != {"commit": sha, "run_id": run_id, "artifact_digest": artifact["digest"], "assets": expected}:
        raise ValueError("Release inputs differ from the verified read-only preparation")
    if receipt and expected != receipt:
        raise ValueError("Release inputs differ from the upstream build receipt")
    legacy = release_info(f"db-{sha}")
    if legacy is not None:
        verify_legacy(legacy, sha, expected)
        verify_public_assets(legacy["tagName"], expected)
        print(f"Verified existing per-commit release: {legacy['url']}")
        return
    tag = weekly_tag(sha)
    origin = f"{run['head_branch']} https://github.com/{SOURCE}/actions/runs/{run_id}"
    # The branch can move while a scheduled build is preparing or waiting to write.
    if os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch" and not eligible_for_schedule(run, sha):
        return
    publish_week(tag, files, expected, origin)


def weekly_pair(info, tag, expected):
    if info["tagName"] != tag or info["name"] != tag or info["isPrerelease"]:
        raise ValueError(f"Unexpected weekly release identity or channel: {tag}")
    matches = {a["name"]: a for a in info["assets"] if a["name"] in expected}
    labels = set()
    for name, asset in matches.items():
        if asset["digest"] != expected[name] or asset.get("state") != "uploaded":
            raise ValueError(f"Existing asset differs from this build: {name}")
        prefix = name + " | "
        label = asset.get("label") or ""
        if not label.startswith(prefix) or not LABEL.fullmatch(label[len(prefix):]):
            raise ValueError(f"Missing filename or build provenance on existing asset: {name}")
        labels.add(label[len(prefix):])
    if len(labels) > 1:
        raise ValueError("Weekly pair has inconsistent source build labels")
    return matches


def publish_week(tag, files, expected, origin):
    repo = ["--repo", DESTINATION]
    info = release_info(tag)
    if info is None:
        gh("release", "create", tag, *repo, "--title", tag, "--draft",
           "--notes", WEEKLY_NOTES, "--target", os.getenv("GITHUB_SHA", "main"), "--latest=false")
        info = release_info(tag)
    existing = weekly_pair(info, tag, expected)
    missing = [path for path in files if path.name not in existing]
    if missing and info.get("isImmutable") and not info["isDraft"]:
        raise ValueError(f"{tag} is immutable and cannot accept new assets")
    if len(info["assets"]) + len(missing) > ASSET_LIMIT:
        raise ValueError(f"Adding this pair would exceed {tag}'s {ASSET_LIMIT}-asset limit")
    # Resume an interrupted pair with its original run label. ZIP first, then
    # the manifest: consumers verify both before replacing their local DB.
    if existing:
        name, asset = next(iter(existing.items()))
        origin = asset["label"][len(name + " | "):]
    for path in missing:
        gh("release", "upload", tag, f"{path}#{path.name} | {origin}", *repo)
    after = release_info(tag)
    if set(weekly_pair(after, tag, expected)) != set(expected):
        raise ValueError("Weekly release does not contain the verified pair")
    if after["isDraft"]:
        gh("release", "edit", tag, *repo, "--draft=false", "--latest=false")
    result = release_info(tag)
    if result["isDraft"] or set(weekly_pair(result, tag, expected)) != set(expected):
        raise ValueError("Weekly release did not publish the verified pair")
    verify_public_assets(tag, expected)
    print(result["url"])


def published_pair(weekly, tag, expected):
    if weekly is None or weekly["isDraft"]:
        return False
    return set(weekly_pair(weekly, tag, expected)) == set(expected)


def recent_receipts():
    # GitHub lists repository artifacts newest first. Stop after the source
    # workflow's seven-day retention window instead of scanning its full history.
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    page = 1
    by_commit = {}
    pattern = re.compile(r"db-proof-(sha1|sha256)-([0-9a-f]+)-(.+)")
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
            sha = match[2]
            if not OID.fullmatch(sha) or match[1] != object_format(sha):
                continue
            try:
                receipt = parse_receipt(sha, match[3])
            except ValueError:
                continue
            by_commit.setdefault(sha, []).append((str(run["id"]), run["head_branch"], tuple(receipt.items())))
        if old_page or len(artifacts) < 100:
            break
        page += 1

    # Process the oldest pending SHA first. One malformed/untrusted receipt
    # cannot starve a newer legitimate build or consume a publication slot.
    count = 0
    weeks = {}
    for sha, candidates in reversed(by_commit.items()):
        # A receipt from a PR is untrusted. Its name can only skip work when
        # every advertised digest already matches the verified, published pair.
        try:
            tag = weekly_tag(sha)
        except (urllib.error.HTTPError, RuntimeError) as error:
            status = getattr(error, "code", None)
            if status not in (404, 422) and not re.search(r"HTTP (404|422)\b", str(error)):
                raise
            print(f"Skipping receipt for unknown source commit {sha}")
            continue
        if tag not in weeks:
            weeks[tag] = release_info(tag)
        active = weeks[tag]
        advertised = {receipt for _, _, receipt in candidates}
        if len(advertised) == 1:
            claimed = dict(next(iter(advertised)))
            try:
                if published_pair(active, tag, claimed):
                    continue
            except ValueError:
                pass  # Resolve conflicting claims against the trusted build below.
        legacy = release_info(f"db-{sha}")
        if len(advertised) == 1 and legacy is not None:
            try:
                verify_legacy(legacy, sha, claimed)
                continue
            except ValueError:
                pass
        selected = None
        receipts = set()
        for run_id, branch in dict.fromkeys((i, b) for i, b, _ in candidates):
            try:
                run, _, receipt = source_bundle(sha, run_id)
            except ValueError as error:
                print(f"Skipping ineligible run {run_id}: {error}")
                continue
            if receipt and eligible_for_schedule(run, sha):
                receipts.add(tuple(sorted(receipt.items())))
                selected = run_id if branch == "master" else selected or run_id
        if len(receipts) > 1:
            print(f"Trusted runs disagree on the bundle for {sha}; skipping.")
        elif selected:
            expected = dict(next(iter(receipts)))
            try:
                if legacy is not None:
                    verify_legacy(legacy, sha, expected)
                    continue
                if published_pair(active, tag, expected):
                    continue
                if active:
                    missing = set(expected) - weekly_pair(active, tag, expected).keys()
                    if len(active["assets"]) + len(missing) > ASSET_LIMIT:
                        raise ValueError(f"{tag} has insufficient asset slots for the pair")
            except ValueError as error:
                print(f"Skipping conflicting release for {sha}: {error}")
                continue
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

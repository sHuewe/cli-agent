"""Record and verify the identity of the same-run release distributions.

The CI workflow downloads immutable GitHub artifacts by artifact ID. This
module independently checks the bytes, source revision, lockfile and contract
evidence. It does not build, upload or publish anything.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

IDENTITY_FILE = "distribution-identity.json"
CHECKSUM_FILE = "SHA256SUMS.txt"
SBOM_FILE = "cli-agent-python311-windows.cdx.json"
CONTRACT_FILE = "wheel-identity.json"
JUNIT_FILE = "wheel-trust-contracts.xml"
INVENTORY_FILE = "wheel-dependency-inventory.txt"
RUNTIME_FILE = "wheel-runtime.txt"


def sha256(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Expected a regular file: {path.name}")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _distribution(directory: Path, pattern: str) -> dict:
    paths = list(directory.glob(pattern))
    if len(paths) != 1:
        raise ValueError(f"Expected exactly one {pattern} in {directory.name}")
    path = paths[0]
    return {"filename": path.name, "sha256": sha256(path)}


def distribution_identity(directory: Path, *, commit: str, lockfile: Path) -> dict:
    return {
        "schema": "cli-agent.distribution-identity.v1",
        "commit": commit,
        "lockfile_sha256": sha256(lockfile),
        "wheel": _distribution(directory, "*.whl"),
        "sdist": _distribution(directory, "*.tar.gz"),
    }


def _require_files(directory: Path, names: set[str]) -> None:
    if {path.name for path in directory.iterdir()} != names:
        raise ValueError(f"Unexpected or missing files in {directory.name}")
    for name in names:
        if (directory / name).is_symlink() or not (directory / name).is_file():
            raise ValueError(f"Expected a regular file: {name}")


def verify_distributions(directory: Path, *, commit: str, lockfile: Path) -> dict:
    actual = distribution_identity(directory, commit=commit, lockfile=lockfile)
    identity_file = directory / IDENTITY_FILE
    sha256(identity_file)
    reported = json.loads(identity_file.read_text(encoding="utf-8"))
    if reported != actual:
        raise ValueError("Distribution identity differs from actual bytes, revision or lockfile")
    return actual


def _candidate_names(identity: dict) -> set[str]:
    return {IDENTITY_FILE, identity["wheel"]["filename"], identity["sdist"]["filename"]}


def verify_candidate(directory: Path, *, commit: str, lockfile: Path) -> dict:
    identity = verify_distributions(directory, commit=commit, lockfile=lockfile)
    _require_files(directory, _candidate_names(identity))
    return identity


def verify_artifact_id(artifact_id: str) -> None:
    if not isinstance(artifact_id, str) or not artifact_id.isascii() or not artifact_id.isdecimal() or int(artifact_id) <= 0:
        raise ValueError("Missing or invalid immutable GitHub artifact ID")


def contract_identity(
    identity: dict, evidence: Path, *, platform: str, artifact_id: str,
) -> dict:
    verify_artifact_id(artifact_id)
    if platform not in {"ubuntu-latest", "windows-latest"}:
        raise ValueError("Unexpected wheel contract platform")
    for filename in (INVENTORY_FILE, RUNTIME_FILE):
        path = evidence / filename
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"Missing or empty wheel contract evidence: {filename}")
    return {
        "schema": "cli-agent.wheel-contract-identity.v1",
        "platform": platform,
        "build_artifact_id": artifact_id,
        "distribution": identity,
        "junit_sha256": sha256(evidence / JUNIT_FILE),
        "inventory_sha256": sha256(evidence / INVENTORY_FILE),
        "runtime_sha256": sha256(evidence / RUNTIME_FILE),
    }


def verify_contract(
    evidence: Path, identity: dict, *, platform: str, artifact_id: str,
) -> dict:
    actual = contract_identity(identity, evidence, platform=platform, artifact_id=artifact_id)
    record = evidence / CONTRACT_FILE
    sha256(record)
    if json.loads(record.read_text(encoding="utf-8")) != actual:
        raise ValueError("Wheel contract identity does not match the selected build or evidence")
    return actual


def _checksum_text(directory: Path, identity: dict) -> str:
    names = _candidate_names(identity) | {SBOM_FILE}
    return "".join(f"{sha256(directory / name)}  {name}\n" for name in sorted(names))


def write_package_checksums(directory: Path, *, commit: str, lockfile: Path) -> None:
    identity = verify_distributions(directory, commit=commit, lockfile=lockfile)
    _require_files(directory, _candidate_names(identity) | {SBOM_FILE})
    (directory / CHECKSUM_FILE).write_text(
        _checksum_text(directory, identity), encoding="utf-8", newline="\n",
    )


def verify_package(directory: Path, *, commit: str, lockfile: Path, candidate: dict) -> dict:
    identity = verify_distributions(directory, commit=commit, lockfile=lockfile)
    if identity != candidate:
        raise ValueError("Release distributions differ from the tested build")
    _require_files(directory, _candidate_names(identity) | {SBOM_FILE, CHECKSUM_FILE})
    if (directory / CHECKSUM_FILE).read_text(encoding="utf-8") != _checksum_text(directory, identity):
        raise ValueError("Package SHA-256 checksums do not match the release artifact")
    return identity


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("record-build", "verify-build", "record-contract", "package-checksums"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--platform")
    parser.add_argument("--artifact-id")
    parser.add_argument("--evidence", type=Path, default=Path("."))
    args = parser.parse_args()
    directory = args.directory
    kwargs = {"commit": os.environ["GITHUB_SHA"], "lockfile": Path("uv.lock")}
    if args.operation == "record-build":
        identity = distribution_identity(directory, **kwargs)
        _require_files(directory, _candidate_names(identity) - {IDENTITY_FILE})
        write_json(directory / IDENTITY_FILE, identity)
    elif args.operation == "package-checksums":
        write_package_checksums(directory, **kwargs)
        return
    else:
        identity = verify_candidate(directory, **kwargs)
        if args.operation == "record-contract":
            record = contract_identity(
                identity, args.evidence, platform=args.platform, artifact_id=args.artifact_id,
            )
            write_json(args.evidence / CONTRACT_FILE, record)
    print(json.dumps(identity, sort_keys=True))


if __name__ == "__main__":
    main()

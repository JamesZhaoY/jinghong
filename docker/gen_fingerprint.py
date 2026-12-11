#!/usr/bin/env python3
"""Compute canonical SHA-256 fingerprint of Docker & dependency files at image build time."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

DOCKER_CONFIG_FILES = (
    "compose.yaml",
    "docker/Dockerfile.web",
    "docker/Dockerfile.gateway",
    "docker/Dockerfile.sandbox",
    "docker/requirements-web.txt",
    "docker/requirements-gateway.txt",
    "docker/requirements-sandbox.txt",
    "docker/entrypoint-sandbox.sh",
    "docker/run-service.sh",
    "docker/gen_fingerprint.py",
)


def compute_fingerprint(root: Path) -> dict[str, object]:
    files: dict[str, str] = {}
    compose_fp = root / "compose.yaml"
    if compose_fp.is_file():
        files["compose.yaml"] = hashlib.sha256(compose_fp.read_bytes()).hexdigest()
    docker_dir = root / "docker"
    if docker_dir.is_dir():
        for fp in sorted(docker_dir.rglob("*")):
            if not fp.is_file():
                continue
            rel = fp.relative_to(root).as_posix()
            if "__pycache__" in rel or rel.endswith(".pyc") or fp.name == ".DS_Store":
                continue
            files[rel] = hashlib.sha256(fp.read_bytes()).hexdigest()
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "files": files,
        "overall_sha256": hashlib.sha256(canonical).hexdigest(),
    }


def main() -> None:
    src = Path(sys.argv[1]).resolve()
    out = Path(sys.argv[2]).resolve()
    doc = compute_fingerprint(src)
    out.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

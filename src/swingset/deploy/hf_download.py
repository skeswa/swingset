"""Isolated untimed SDK reads for the enrolled Stage 2 rehearsal operator."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path, PurePosixPath

from huggingface_hub import constants, file_download, hf_hub_download
from huggingface_hub.errors import EntryNotFoundError

from .rehearsal import Policy
from .security import load, require_authorization


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(8193)
        if not 0 < len(raw) <= 8192:
            raise ValueError("invalid private download request")
        request = json.loads(raw)
        if set(request) != {
            "database",
            "dataset",
            "branch",
            "name",
            "commit",
            "token",
            "network",
            "authorization",
        }:
            raise ValueError("unexpected private download request")
        name = PurePosixPath(request["name"])
        if (
            name.is_absolute()
            or ".." in name.parts
            or name.as_posix() != request["name"]
            or name == PurePosixPath(".")
            or not re.fullmatch("[a-f0-9]{40}", request["commit"])
            or not isinstance(request["token"], str)
            or not request["token"]
        ):
            raise ValueError("invalid private download member")
        network_path = Path(request["network"])
        authorization = Path(request["authorization"])
        network = load(network_path)
        proof = require_authorization(network_path, authorization)
        policy = Policy.load()
        policy.require_database(request["database"])
        if (
            not re.fullmatch(r"swingset-stage2-app-[0-9a-f]{12}", network["deployment"])
            or proof["role"] not in {"operator", "release-maintain"}
            or (request["dataset"], request["branch"]) != (policy.dataset, policy.branch)
        ):
            raise ValueError("unauthorized private download route")
        # These are SDK internals, and this process handles just one guarded file.
        vars(constants)["HF_HUB_DOWNLOAD_TIMEOUT"] = None
        vars(constants)["HF_HUB_ETAG_TIMEOUT"] = None
        vars(file_download)["_ETAG_RETRY_TIMEOUT"] = None
        try:
            path = hf_hub_download(
                repo_id=policy.dataset,
                repo_type="dataset",
                filename=name.as_posix(),
                revision=request["commit"],
                token=request["token"],
            )
        except EntryNotFoundError:
            path = None
        if require_authorization(network_path, authorization) != proof or Policy.load() != policy:
            raise ValueError("private download authorization changed")
    except Exception:
        return 1
    if path is None:
        return 2
    print(json.dumps(path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

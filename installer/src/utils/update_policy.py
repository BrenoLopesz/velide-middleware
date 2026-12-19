"""Authenticate release policy before offering to skip or fetching an installer."""
import base64
import hashlib
import json
import os
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from packaging.version import Version

from utils.bundle_dir import BUNDLE_DIR
from utils.cryptography import load_public_key


KEY = Path(BUNDLE_DIR) / "resources" / "private_public.pem"
CACHE = Path(BUNDLE_DIR).parent / "output" / "required-update.json"


def verified_manifest(raw, signature):
    key = load_public_key(str(KEY))
    if not key:
        raise ValueError("Missing release key")
    key.verify(
        base64.b64decode(signature.strip(), validate=True),
        hashlib.sha256(raw).digest(),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH),
        hashes.SHA256(),
    )
    data = json.loads(raw)
    if data.get("manifest_version") != "1.0" or data.get("hash_algorithm") != "sha256":
        raise ValueError("Unknown release format")
    minimum = data.get("minimum_version")
    if minimum is not None and Version(minimum) > Version(data["release_version"]):
        raise ValueError("Invalid required version")
    return data


def required_version():
    if not CACHE.is_file():
        return None
    raw, signature = json.loads(CACHE.read_bytes())
    return Version(verified_manifest(base64.b64decode(raw), signature)["minimum_version"])


def check_release(client, manifest_url, signature_url, version, filename):
    manifest = client.get(manifest_url, follow_redirects=True)
    manifest.raise_for_status()
    signature = client.get(signature_url, follow_redirects=True)
    signature.raise_for_status()
    data = verified_manifest(manifest.content, signature.text)
    target = Version(version)
    if "release_version" in data and Version(data["release_version"]) != target:
        raise ValueError("Release tag and signed version differ")
    minimum = required_version()
    if minimum and target < minimum:
        raise ValueError("Release below required version")
    if data.get("minimum_version"):
        floor = Version(data["minimum_version"])
        if minimum is None or floor > minimum:
            # Keep the signed evidence together across failed downloads and
            # offline restarts. A failed check cannot create a requirement.
            CACHE.parent.mkdir(exist_ok=True, parents=True)
            temporary = CACHE.with_suffix(".tmp")
            temporary.write_text(json.dumps([
                base64.b64encode(manifest.content).decode("ascii"), signature.text
            ]), encoding="utf-8")
            os.replace(temporary, CACHE)
    matches = [item["hash"] for item in data["files"] if item["filename"] == filename]
    if len(matches) != 1 or not matches[0]:
        raise ValueError("Missing or ambiguous installer in signed release")
    return matches[0]

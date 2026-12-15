"""Bootstrap for Function mode: fetch the code bundle, install requirements, load the function.

Driven by environment variables so the same image serves every function:

* ``ZY_ENTRY``          — ``module:function`` to serve (required)
* ``ZY_BUNDLE_URL``     — URL of a ``.tar.gz`` code bundle (optional; if unset code is already in /app)
* ``ZY_BUNDLE_SHA256``  — expected hex digest of the bundle (optional, verified when set)
* ``ZY_APP_DIR``        — where the bundle is extracted (default ``/app``)
* ``PIP_CACHE_DIR``     — shared wheel cache (default ``/var/cache/zy-pip`` if it exists)

Every phase is reported through ``RunnerState`` so ``/healthz`` and the logs show where a
cold start is (``downloading`` → ``installing`` → ``importing`` → ``ready``).
"""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

from zy_runner.server import BootstrapError, RunnerState, load_user_function

MAX_BUNDLE_BYTES = 512 * 1024 * 1024


def log(message: str) -> None:
    print(f"[zy-runner] {message}", file=sys.stderr, flush=True)


def download_bundle(url: str, expected_sha256: str | None) -> bytes:
    log("downloading code bundle")
    req = urllib.request.Request(url, headers={"User-Agent": "zy-runner"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 - URL comes from the engine
            data = resp.read(MAX_BUNDLE_BYTES + 1)
    except Exception as exc:  # noqa: BLE001
        raise BootstrapError(f"Failed to download the code bundle: {exc}") from exc
    if len(data) > MAX_BUNDLE_BYTES:
        raise BootstrapError("Code bundle exceeds the size limit")
    if expected_sha256:
        digest = hashlib.sha256(data).hexdigest()
        if digest != expected_sha256.lower():
            raise BootstrapError("Code bundle checksum does not match")
    return data


def safe_extract(data: bytes, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
            for member in tar.getmembers():
                target = (dest / member.name).resolve()
                if root != target and root not in target.parents:
                    raise BootstrapError(f"Unsafe path in bundle: {member.name}")
                if member.issym() or member.islnk() or member.isdev():
                    raise BootstrapError(f"Unsupported entry type in bundle: {member.name}")
            tar.extractall(dest)  # noqa: S202 - members validated above
    except tarfile.TarError as exc:
        raise BootstrapError(f"Code bundle is not a valid tar archive: {exc}") from exc


def install_requirements(app_dir: Path) -> None:
    """Install ``ZY_PIP_PACKAGES`` (newline separated, from the engine) or the bundle's requirements.txt."""
    packages = os.environ.get("ZY_PIP_PACKAGES", "")
    if packages.strip():
        req = Path(os.environ.get("ZY_REQUIREMENTS_FILE", "/tmp/zy-requirements.txt"))  # noqa: S108
        req.write_text(packages.strip() + "\n", encoding="utf-8")
    else:
        req = app_dir / "requirements.txt"
        if not req.is_file():
            return
    log("installing python packages")
    env = dict(os.environ)
    cache = env.get("PIP_CACHE_DIR") or ("/var/cache/zy-pip" if Path("/var/cache/zy-pip").exists() else "")
    if cache:
        env["PIP_CACHE_DIR"] = cache
    cmd = [sys.executable, "-m", "pip", "install", "--no-input", "--disable-pip-version-check", "-r", str(req)]
    if os.environ.get("ZY_PIP_BREAK_SYSTEM", "0") == "1":
        cmd.append("--break-system-packages")
    proc = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)  # noqa: S603
    sys.stderr.write(proc.stdout)
    sys.stderr.flush()
    if proc.returncode != 0:
        tail = "\n".join(proc.stdout.strip().splitlines()[-15:])
        raise BootstrapError(f"pip install failed (exit {proc.returncode}):\n{tail}")


def run_bootstrap(state: RunnerState, entry: str) -> None:
    """Populate ``state``; never raises (failures are stored on the state)."""
    try:
        if ":" not in entry:
            raise BootstrapError(f"ZY_ENTRY must be module:function, got '{entry}'")
        module_name, func_name = entry.rsplit(":", 1)
        app_dir = Path(os.environ.get("ZY_APP_DIR", "/app"))
        url = os.environ.get("ZY_BUNDLE_URL")
        if url:
            state.phase = "downloading"
            data = download_bundle(url, os.environ.get("ZY_BUNDLE_SHA256"))
            safe_extract(data, app_dir)
        if str(app_dir) not in sys.path:
            sys.path.insert(0, str(app_dir))
        state.phase = "installing"
        install_requirements(app_dir)
        state.phase = "importing"
        log(f"importing {entry}")
        state.set_ready(load_user_function(module_name, func_name))
        log("ready")
    except BootstrapError as exc:
        log(f"bootstrap failed: {exc}")
        state.set_failed(str(exc))
    except Exception as exc:  # noqa: BLE001
        log(f"bootstrap crashed: {exc!r}")
        state.set_failed(f"Unexpected bootstrap error: {exc.__class__.__name__}: {exc}")

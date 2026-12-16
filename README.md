# zylora-runner

The small server that runs inside every Zylora **Function mode** container. It downloads the
function bundle, installs its requirements, loads the entry point and serves:

- `GET /healthz` — `loading` / `healthy` / `failed` (with the reason)
- `POST /invoke` — runs the function (bearer token from `ZY_RUNTIME_TOKEN`)

Configured by environment variables (`ZY_BUNDLE_URL`, `ZY_BUNDLE_SHA`, `ZY_ENTRY`, `ZY_RUNTIME_TOKEN`,
`ZY_PIP_PACKAGES`, ...). See `zy_runner/bootstrap.py`.

## Image

```
ghcr.io/zylora-dev/zylora-runner:base
```

Published by CI on every push to `main`. Zylora's GCP boot image embeds its own build of the same
source; providers that pull images (RunPod) use the published one.

## Develop

```
pip install -e . pytest uvicorn msgpack
python -m pytest tests
docker build -t zylora/runner:base .
```

MIT licensed.

## Models

When `ZYLORA_MODEL_FILES` is set (a function that names a model), the files are downloaded into
`ZYLORA_MODEL_DIR` (default `/models`) and checked against their SHA-256 before your code is imported.

# Zylora runner base image — Function mode runs on this image.
#   docker build -t zylora/runner:base .
#
# The function bundle and requirements are installed at container start by
# `python -m zy_runner` (see zy_runner/bootstrap.py), driven by ZY_* env vars.
FROM nvidia/cuda:12.6.3-runtime-ubuntu24.04

# Links the published package to this public repository (so it is public too).
LABEL org.opencontainers.image.source="https://github.com/zylora-dev/zylora-runner" \
      org.opencontainers.image.description="Zylora function runner" \
      org.opencontainers.image.licenses="MIT"

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_INPUT=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_CACHE_DIR=/var/cache/zy-pip \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH

RUN apt-get update && \
    apt-get install -y --no-install-recommends python3 python3-venv python3-pip curl ca-certificates git && \
    rm -rf /var/lib/apt/lists/* && \
    python3 -m venv /opt/venv && \
    mkdir -p /var/cache/zy-pip /app

COPY pyproject.toml /opt/zy-runner/pyproject.toml
COPY zy_runner /opt/zy-runner/zy_runner
RUN pip install --no-cache-dir /opt/zy-runner

WORKDIR /app
EXPOSE 8080
ENTRYPOINT ["python", "-m", "zy_runner"]

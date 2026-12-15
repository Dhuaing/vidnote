FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=120 \
    DVA_ROOT=/var/lib/dva \
    DVA_MEDIA_ROOT=/var/lib/dva/private_media \
    HOME=/var/cache/dva \
    XDG_CACHE_HOME=/var/cache/dva \
    HF_HOME=/var/cache/dva/huggingface

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        ffmpeg \
        libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 dva \
    && useradd --uid 10001 --gid 10001 --home-dir /var/cache/dva --no-create-home --shell /usr/sbin/nologin dva \
    && install -d -m 0700 -o 10001 -g 10001 \
        /var/lib/dva \
        /var/lib/dva/data \
        /var/lib/dva/private_media \
        /var/cache/dva \
        /var/cache/dva/huggingface

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN pip install ".[ui,hosted]"

USER 10001:10001

CMD ["python", "-m", "dva.web", "--host", "0.0.0.0", "--port", "8001", "--use-local-workspace"]

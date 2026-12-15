FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=120 \
    VIDNOTE_ROOT=/var/lib/vidnote \
    VIDNOTE_MEDIA_ROOT=/var/lib/vidnote/private_media \
    HOME=/var/cache/vidnote \
    XDG_CACHE_HOME=/var/cache/vidnote \
    HF_HOME=/var/cache/vidnote/huggingface

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        ffmpeg \
        libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 vidnote \
    && useradd --uid 10001 --gid 10001 --home-dir /var/cache/vidnote --no-create-home --shell /usr/sbin/nologin vidnote \
    && install -d -m 0700 -o 10001 -g 10001 \
        /var/lib/vidnote \
        /var/lib/vidnote/data \
        /var/lib/vidnote/private_media \
        /var/cache/vidnote \
        /var/cache/vidnote/huggingface

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN pip install ".[ui,hosted]"

USER 10001:10001

CMD ["python", "-m", "vidnote.web", "--host", "0.0.0.0", "--port", "8001", "--use-local-workspace"]

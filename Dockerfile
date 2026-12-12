# Production image: FastAPI dashboard + the existing CLI pipeline + Agent-Reach.
# One container, one port. DATA_DIR holds all generated files (mount a volume).
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    PORT=8000 \
    PATH="/root/.local/bin:${PATH}"

# Node, git, ffmpeg, chromium and yt-dlp are what Agent-Reach's channels use.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl git ffmpeg nodejs npm chromium unzip \
 && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp \
      -o /usr/local/bin/yt-dlp \
 && chmod +x /usr/local/bin/yt-dlp

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Agent-Reach is a uv tool, not a PyPI package. The pinned release keeps builds
# repeatable; `agent-reach` lands on PATH and the scripts call it directly.
# Agent-Reach drives X through cloakbrowser, a separate pip tool. Install it
# into the same venv so the browser watcher can import it (sys.executable).
RUN curl -LsSf https://astral.sh/uv/install.sh | sh \
 && uv tool install "https://github.com/Panniantong/Agent-Reach/archive/refs/tags/v1.6.1.zip" \
 && uv pip install --python "$(uv tool dir)/agent-reach/bin/python" \
      "cloakbrowser==0.6.3" "playwright==1.53.0" \
 && agent-reach version || true

COPY app ./app
COPY scripts ./scripts
COPY skills ./skills

RUN mkdir -p /data/data/raw /data/data/context /data/outputs /data/logs

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import os,urllib.request;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/health', timeout=4)"

# startup.py hydrates ~/.agent-reach and the DATA_DIR tree, then Uvicorn serves.
CMD ["sh", "-c", "python app/startup.py && exec uvicorn app.server:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]

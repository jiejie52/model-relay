FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MALLOC_ARENA_MAX=2 \
    MALLOC_MMAP_THRESHOLD_=131072 \
    MPLCONFIGDIR=/tmp/matplotlib

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    fonts-wqy-microhei \
    fontconfig \
 && fc-cache -fv \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
 && python -c "import matplotlib.font_manager as fm; fm._load_fontmanager(try_read_cache=False)"

COPY app ./app
# Keep the governed Excel authoring input and versioned published snapshots.
COPY config ./config

# Railway relay-api uses this default command.
# Railway relay-worker overrides Start Command with: python -m app.worker
CMD ["sh", "-c", "uvicorn app.api:app --host 0.0.0.0 --port ${PORT:-8000}"]

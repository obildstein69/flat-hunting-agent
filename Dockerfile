FROM python:3.12-slim

ARG INSTALL_PLAYWRIGHT=false
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=Europe/London

RUN apt-get update && apt-get install -y --no-install-recommends tzdata sqlite3 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".[ai,calendar]" \
    && if [ "$INSTALL_PLAYWRIGHT" = "true" ]; then pip install --no-cache-dir playwright && playwright install --with-deps chromium; fi

COPY config ./config
RUN useradd --create-home flathunt && mkdir -p /app/data && chown -R flathunt /app/data
USER flathunt

CMD ["flathunt", "serve"]

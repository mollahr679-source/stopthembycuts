FROM python:3.11-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg curl wget unzip aria2 ca-certificates \
    libicu-dev libssl-dev zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

# Bento4 (mp4decrypt)
RUN wget -q https://www.bok.net/Bento4/binaries/Bento4-SDK-1-6-0-641.x86_64-unknown-linux.zip \
    && unzip -q Bento4-SDK*.zip \
    && cp Bento4-SDK*/bin/mp4decrypt /usr/local/bin/ \
    && chmod +x /usr/local/bin/mp4decrypt \
    && rm -rf Bento4-SDK*

# Shaka Packager
RUN wget -q https://github.com/shaka-project/shaka-packager/releases/download/v3.2.0/packager-linux-x64 -O /usr/local/bin/shaka-packager \
    && chmod +x /usr/local/bin/shaka-packager

# N_m3u8DL-RE (API + fallback)
RUN set -e; \
    LATEST_URL=$(curl -fsSL -H "User-Agent: docker-build" https://api.github.com/repos/nilaoda/N_m3u8DL-RE/releases/latest \
      | grep -oE 'https://[^"]+linux-x64[^"]*' | head -n 1 || true); \
    if [ -z "$LATEST_URL" ]; then \
      LATEST_URL="https://github.com/nilaoda/N_m3u8DL-RE/releases/download/v0.2.0-beta/N_m3u8DL-RE_beta_linux-x64_20230628.tar.gz"; \
    fi; \
    echo "Downloading: $LATEST_URL"; \
    wget -q "$LATEST_URL" -O n3u8_pkg; \
    if file n3u8_pkg | grep -qi "gzip"; then \
      tar -xzf n3u8_pkg; \
    elif file n3u8_pkg | grep -qi "zip"; then \
      unzip -q n3u8_pkg; \
    fi; \
    BIN_PATH=$(find . -maxdepth 3 -name "N_m3u8DL-RE" -type f | head -n 1); \
    [ -n "$BIN_PATH" ]; \
    cp "$BIN_PATH" /app/N_m3u8DL-RE; \
    chmod +x /app/N_m3u8DL-RE; \
    rm -rf n3u8_pkg N_m3u8DL-RE_*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["python", "bot.py"]

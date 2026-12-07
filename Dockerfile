FROM python:3.11-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg curl wget unzip aria2 ca-certificates \
    libicu-dev libssl-dev zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

RUN wget -q https://www.bok.net/Bento4/binaries/Bento4-SDK-1-6-0-641.x86_64-unknown-linux.zip \
    && unzip -q Bento4-SDK*.zip \
    && cp Bento4-SDK*/bin/mp4decrypt /usr/local/bin/ \
    && chmod +x /usr/local/bin/mp4decrypt \
    && rm -rf Bento4-SDK*

RUN wget -q https://github.com/shaka-project/shaka-packager/releases/download/v3.2.0/packager-linux-x64 -O /usr/local/bin/shaka-packager \
    && chmod +x /usr/local/bin/shaka-packager

RUN LATEST_URL=$(curl -s https://api.github.com/repos/nilaoda/N_m3u8DL-RE/releases/latest \
    | grep "browser_download_url.*linux-x64" | cut -d '"' -f 4) \
    && wget -q "$LATEST_URL" -O N_m3u8DL-RE.tar.gz \
    && tar -xzf N_m3u8DL-RE.tar.gz \
    && BIN_PATH=$(find . -name "N_m3u8DL-RE" -type f | head -n 1) \
    && cp "$BIN_PATH" /app/N_m3u8DL-RE \
    && chmod +x /app/N_m3u8DL-RE \
    && rm -rf N_m3u8DL-RE.tar.gz

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["python", "bot.py"]

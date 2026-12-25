FROM debian:bookworm-slim

# Chromium(ページ描画) + Xvfb(仮想画面) + PulseAudio(音声キャプチャ) + ffmpeg(VAAPIエンコード+RTMP)
RUN apt-get update && apt-get install -y --no-install-recommends \
      chromium ffmpeg xvfb pulseaudio pulseaudio-utils tzdata \
      fonts-noto-cjk fonts-noto-color-emoji \
      intel-media-va-driver vainfo \
      python3 ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# PulseAudio を root で動かすための設定（コンテナ内専用なので割り切る）
RUN mkdir -p /root/.config/pulse && \
    printf '.include /etc/pulse/default.pa\nload-module module-null-sink sink_name=live sink_properties=device.description=Live\nset-default-sink live\n' \
      > /root/.config/pulse/default.pa

WORKDIR /app
COPY page/ /app/page/
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

ENV DISPLAY=:99 \
    TZ=Asia/Tokyo \
    WIDTH=1280 HEIGHT=720 FPS=30 \
    ENCODER=vaapi \
    VIDEO_BITRATE=3000k AUDIO_BITRATE=160k \
    PAGE_URL="http://127.0.0.1:8931/" \
    RTMP_URL="rtmp://a.rtmp.youtube.com/live2"

ENTRYPOINT ["/app/entrypoint.sh"]

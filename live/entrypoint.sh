#!/bin/bash
# Neruru Live: キャラページ(Chromium) → Xvfbキャプチャ + PulseAudio → ffmpeg → YouTube RTMP
set -u

if [ "${TEST_RECORD:-0}" != "1" ]; then
  : "${YT_STREAM_KEY:?YT_STREAM_KEY が未設定です（YouTubeライブのストリームキー）}"
fi
WIDTH="${WIDTH:-1280}"; HEIGHT="${HEIGHT:-720}"; FPS="${FPS:-30}"
ENCODER="${ENCODER:-vaapi}"
PAGE_URL="${PAGE_URL:-http://127.0.0.1:8931/}"
RTMP_URL="${RTMP_URL:-rtmp://a.rtmp.youtube.com/live2}"

echo "[live] ${WIDTH}x${HEIGHT}@${FPS} encoder=${ENCODER} page=${PAGE_URL}"

# --- 仮想画面 ---
Xvfb :99 -screen 0 "${WIDTH}x${HEIGHT}x24" -nolisten tcp &
sleep 1

# --- ページ配信（同梱の page/ をイントラ公開。外部URL指定時は不要だが常時立てておく） ---
python3 -m http.server 8931 --bind 127.0.0.1 --directory /app/page >/dev/null 2>&1 &

# --- 音声: null sink にページの再生音を流し、monitor を ffmpeg で拾う（口パクと完全同期） ---
pulseaudio --start --exit-idle-time=-1 --log-target=stderr 2>/dev/null || true
sleep 1
pactl load-module module-null-sink sink_name=live >/dev/null 2>&1 || true
pactl set-default-sink live >/dev/null 2>&1 || true

start_chromium() {
  chromium \
    --no-sandbox --disable-dev-shm-usage --disable-gpu-sandbox \
    --kiosk --window-size="${WIDTH},${HEIGHT}" --window-position=0,0 \
    --autoplay-policy=no-user-gesture-required \
    --hide-scrollbars --no-first-run --disable-extensions \
    --user-data-dir=/tmp/chromium-profile \
    "$PAGE_URL" >/dev/null 2>&1 &
  CHROME_PID=$!
}

# --- エンコーダ選択 ---
if [ "$ENCODER" = "vaapi" ]; then
  VENC=(-vaapi_device /dev/dri/renderD128 -vf "format=nv12,hwupload"
        -c:v h264_vaapi -b:v "${VIDEO_BITRATE:-3000k}" -maxrate "${VIDEO_BITRATE:-3000k}" -bufsize 6000k)
else
  VENC=(-c:v libx264 -preset veryfast -pix_fmt yuv420p
        -b:v "${VIDEO_BITRATE:-3000k}" -maxrate "${VIDEO_BITRATE:-3000k}" -bufsize 6000k)
fi

start_chromium
sleep 6   # ページ読み込み＋ストリーム再生開始待ち

# --- テスト録画モード: YouTubeへ送らず mp4 に録って終了（映像・音声・口パクの確認用） ---
if [ "${TEST_RECORD:-0}" = "1" ]; then
  mkdir -p /data
  OUT="/data/test-$(date '+%Y%m%d-%H%M%S').mp4"
  echo "[live] テスト録画 ${TEST_SECONDS:-60}秒 → ${OUT}"
  ffmpeg -hide_banner -loglevel warning -y \
    -f x11grab -video_size "${WIDTH}x${HEIGHT}" -framerate "$FPS" -i :99 \
    -f pulse -i live.monitor \
    "${VENC[@]}" -g $((FPS * 2)) -r "$FPS" \
    -c:a aac -b:a "${AUDIO_BITRATE:-160k}" -ar 44100 -ac 2 \
    -t "${TEST_SECONDS:-60}" -movflags +faststart "$OUT"
  echo "[live] テスト録画完了: ${OUT}（ホスト側 data/ フォルダを確認）"
  echo "[live] 本番配信に切り替えるには TEST_RECORD を外して再デプロイ"
  sleep infinity
fi

# --- 配信ループ（落ちたら自動再起動。Chromiumも死んでたら立て直す） ---
while true; do
  if ! kill -0 "$CHROME_PID" 2>/dev/null; then
    echo "[live] chromium 再起動"
    start_chromium
    sleep 6
  fi
  echo "[live] ffmpeg 開始 $(date '+%F %T')"
  ffmpeg -hide_banner -loglevel warning \
    -f x11grab -video_size "${WIDTH}x${HEIGHT}" -framerate "$FPS" -i :99 \
    -f pulse -i live.monitor \
    "${VENC[@]}" -g $((FPS * 2)) -r "$FPS" \
    -c:a aac -b:a "${AUDIO_BITRATE:-160k}" -ar 44100 -ac 2 \
    -f flv "${RTMP_URL}/${YT_STREAM_KEY}"
  echo "[live] ffmpeg 終了 code=$? 5秒後に再試行"
  sleep 5
done

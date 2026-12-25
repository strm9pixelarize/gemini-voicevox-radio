#!/bin/bash
# Neruru Live: キャラページ(Chromium) → Xvfbキャプチャ + PulseAudio → ffmpeg → YouTube RTMP
set -u
export TZ="${TZ:-Asia/Tokyo}"  # 時計・次番組表示は日本時間（未設定だとUTCになる）

# TEST_RECORD は 1/true/yes/on（大文字小文字・前後空白無視）を有効とみなす
TEST_RECORD_NORM="$(printf '%s' "${TEST_RECORD:-0}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
case "$TEST_RECORD_NORM" in
  1|true|yes|on) TEST_RECORD=1 ;;
  *) TEST_RECORD=0 ;;
esac
export TEST_RECORD
echo "[live] mode: TEST_RECORD=${TEST_RECORD} YT_STREAM_KEY=$([ -n "${YT_STREAM_KEY:-}" ] && echo 設定済み || echo 未設定)"
if [ "$TEST_RECORD" != "1" ] && [ -z "${YT_STREAM_KEY:-}" ]; then
  # 本番モードでキー未設定: 即死→再起動ループでログを埋めないよう、
  # ページだけ立てて待機する（キーを入れて再デプロイすれば配信開始）
  echo "[live] YT_STREAM_KEY が未設定です（YouTubeライブのストリームキー）。配信せず待機します。テスト録画は TEST_RECORD=1 を設定してください"
  python3 -m http.server 8931 --bind 0.0.0.0 --directory /app/page >/dev/null 2>&1 &
  while true; do sleep 3600; done
fi
WIDTH="${WIDTH:-1280}"; HEIGHT="${HEIGHT:-720}"; FPS="${FPS:-30}"
ENCODER="${ENCODER:-vaapi}"
PAGE_URL="${PAGE_URL:-http://127.0.0.1:8931/}"
RTMP_URL="${RTMP_URL:-rtmp://a.rtmp.youtube.com/live2}"

echo "[live] ${WIDTH}x${HEIGHT}@${FPS} encoder=${ENCODER} page=${PAGE_URL}"

# --- 仮想画面 ---
# コンテナ再起動時に前回のXvfbロックが残っていると
# "Server is already active for display 99" で起動失敗し、以降全て落ちるため掃除する
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99
Xvfb :99 -screen 0 "${WIDTH}x${HEIGHT}x24" -nolisten tcp -nocursor &
# ディスプレイのソケットが出るまで待つ（最大5秒）
for i in $(seq 1 10); do [ -S /tmp/.X11-unix/X99 ] && break; sleep 0.5; done
if [ ! -S /tmp/.X11-unix/X99 ]; then
  echo "[live] 失敗: Xvfbが起動しません（display :99）"
fi

# --- ページ配信（同梱の page/ をイントラ公開。外部URL指定時は不要だが常時立てておく） ---
python3 -m http.server 8931 --bind 0.0.0.0 --directory /app/page >/dev/null 2>&1 &

# --- 音声: null sink にページの再生音を流し、monitor を ffmpeg で拾う（口パクと完全同期） ---
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/runtime-root}"
mkdir -p "$XDG_RUNTIME_DIR" && chmod 700 "$XDG_RUNTIME_DIR"
if ! pulseaudio --start --exit-idle-time=-1 --log-target=file:/tmp/pulseaudio.log; then
  echo "[live] pulseaudio 起動失敗（ログ末尾）:"
  tail -n 20 /tmp/pulseaudio.log 2>/dev/null
fi
# 起動完了待ち（pactl が繋がるまで最大15秒）
for i in $(seq 1 30); do pactl info >/dev/null 2>&1 && break; sleep 0.5; done
if ! pactl info >/dev/null 2>&1; then
  echo "[live] 失敗: PulseAudioに接続できません。ログ末尾:"
  tail -n 30 /tmp/pulseaudio.log 2>/dev/null
fi
# null sink が無ければ作る（default.pa でも作るが、念のため二重に保証する）
if ! pactl list short sinks 2>/dev/null | grep -qw live; then
  pactl load-module module-null-sink sink_name=live sink_properties=device.description=Live || \
    echo "[live] module-null-sink のロードに失敗"
fi
pactl set-default-sink live || echo "[live] set-default-sink に失敗"
echo "[live] sinks: $(pactl list short sinks 2>/dev/null | awk '{print $2}' | tr '\n' ' ')"
echo "[live] sources: $(pactl list short sources 2>/dev/null | awk '{print $2}' | tr '\n' ' ')"
if ! pactl list short sources 2>/dev/null | grep -qw live.monitor; then
  echo "[live] 失敗: live.monitor が存在しません（音声キャプチャ不可）"
fi

start_chromium() {
  # 前回プロセスの残骸ロックがあると起動直後に終了するため掃除する
  rm -f /tmp/chromium-profile/SingletonLock /tmp/chromium-profile/SingletonCookie /tmp/chromium-profile/SingletonSocket
  PULSE_SINK=live chromium \
    --no-sandbox --disable-dev-shm-usage --disable-gpu-sandbox \
    --kiosk --window-size="${WIDTH},${HEIGHT}" --window-position=0,0 \
    --autoplay-policy=no-user-gesture-required \
    --hide-scrollbars --no-first-run --disable-extensions \
    --disable-features=Translate,TranslateUI --lang=ja \
    --user-data-dir=/tmp/chromium-profile \
    "$PAGE_URL" >/dev/null 2>&1 &
  CHROME_PID=$!
}

# --- エンコーダ選択 ---
if [ "$ENCODER" = "vaapi" ]; then
  # i5-8500T内蔵GPUのドライバはCQPモードのみ対応と申告するため、
  # ビットレート指定(-b:v/-maxrate)は初期化失敗になる。qp固定で送出する
  # （qp 23 ≒ 720p30で3000kbps相当の画質感。VAAPI_QPで調整可）
  VENC=(-vaapi_device /dev/dri/renderD128 -vf "format=nv12,hwupload"
        -c:v h264_vaapi -rc_mode CQP -qp "${VAAPI_QP:-23}")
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
    -f x11grab -draw_mouse 0 -video_size "${WIDTH}x${HEIGHT}" -framerate "$FPS" -i :99 \
    -f pulse -i live.monitor \
    "${VENC[@]}" -g $((FPS * 2)) -r "$FPS" \
    -c:a aac -b:a "${AUDIO_BITRATE:-160k}" -ar 44100 -ac 2 \
    -t "${TEST_SECONDS:-60}" -movflags +faststart "$OUT" 2>/tmp/ffmpeg.log
  FF_CODE=$?
  if [ "$FF_CODE" -eq 0 ] && [ -s "$OUT" ]; then
    echo "[live] テスト録画完了: ${OUT}（$(stat -c%s "$OUT") bytes、ホスト側 data/ フォルダを確認）"
  else
    echo "[live] テスト録画失敗: ffmpeg code=${FF_CODE} 出力ファイルなし/空。ffmpegログ末尾:"
    tail -n 30 /tmp/ffmpeg.log
  fi
  echo "[live] 本番配信に切り替えるには TEST_RECORD を外して再デプロイ"
  # テスト録画は1回だけ。ここで待機し、再録画ループに入らない
  # （sleep infinity が環境により即終了しても抜けないようループで待つ）
  while true; do sleep 3600; done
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
    -f x11grab -draw_mouse 0 -video_size "${WIDTH}x${HEIGHT}" -framerate "$FPS" -i :99 \
    -f pulse -i live.monitor \
    "${VENC[@]}" -g $((FPS * 2)) -r "$FPS" \
    -c:a aac -b:a "${AUDIO_BITRATE:-160k}" -ar 44100 -ac 2 \
    -f flv "${RTMP_URL}/${YT_STREAM_KEY}" 2>/tmp/ffmpeg.log
  FF_CODE=$?
  echo "[live] ffmpeg 終了 code=${FF_CODE}。ログ末尾:"
  tail -n 20 /tmp/ffmpeg.log
  echo "[live] 5秒後に再試行"
  sleep 5
done

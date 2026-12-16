FROM python:3.12-slim

# ffmpeg: MP3 化とジングル変換用。tzdata: TZ=Asia/Tokyo を効かせるため
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/*

# PyYAML: 曜日別の番組表 (schedule/*.yaml) を scheduler が読むため
# (2026-11-20 追加)。
# kokoro-onnx: 英語番組 Neruru's Gadget Lab のローカル英語TTS
# (Kokoro-82M、モデルは実行時に /data/state/kokoro へ自動取得、
# 2026-12-16 追加)。
RUN pip install --no-cache-dir pyyaml kokoro-onnx==0.6.1

WORKDIR /app
COPY py/ /app/py/
COPY prompts/ /app/prompts/
COPY schedule/ /app/schedule/

CMD ["python", "/app/py/tools/run_scheduler.py"]

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tzdata \
 && rm -rf /var/lib/apt/lists/*
ENV TZ=Asia/Tokyo
# 再生成ランナー実行用 (radio-schedulerと同じ依存。kokoro-onnxはGadget Lab用)
RUN pip install --no-cache-dir pyyaml kokoro-onnx==0.6.1
WORKDIR /app/admin
COPY admin.py index.html ./
CMD ["python3", "admin.py"]

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tzdata \
 && rm -rf /var/lib/apt/lists/*
ENV TZ=Asia/Tokyo
WORKDIR /app/admin
COPY admin.py index.html ./
CMD ["python3", "admin.py"]

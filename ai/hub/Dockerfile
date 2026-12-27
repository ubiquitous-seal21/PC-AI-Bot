FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg openssh-client ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY engine.py app.py jobqueue.py jobkinds.py paperless.py safe_ytdlp.py index.html ./
CMD ["python", "-u", "app.py"]

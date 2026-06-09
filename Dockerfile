# Baraaem Render Backend — FastAPI + FFmpeg + خط عربي
FROM python:3.11-slim

# FFmpeg (أساسي) + خطوط لاتيني، ثم خطوط عربية بشكل مرن (لو خط ناقص مايوقفش البناء)
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
 && (apt-get install -y --no-install-recommends fonts-noto-core || true) \
 && (apt-get install -y --no-install-recommends fonts-hosny-amiri || true) \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

ENV PORT=8000
EXPOSE 8000

CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]

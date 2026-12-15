FROM python:3.11
RUN apt-get update && apt-get install -y ffmpeg curl unzip && rm -rf /var/lib/apt/lists/*
# Deno: runtime JS exigido pelo yt-dlp (EJS) p/ resolver o n-challenge do
# YouTube. Sem ele os formatos vem sem URL (SABR) e todo download falha com
# "Requested format is not available" (incidente 14/dez/2026).
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN mkdir -p /data && chmod 777 /data
EXPOSE 8000
ENV BUILD_REF=20261215v4
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 CMD curl -f http://localhost:8000/test-health || exit 1
CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-keep-alive", "300"]

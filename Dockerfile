FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash appuser

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY aqi_api.py chart.py keyboards.py admin.py bot.py storage.py stats.py cloud_sync.py scheduler.py ai_chat.py monitor.py ./

RUN mkdir -p /tmp/matplotlib && chown -R appuser:appuser /app /tmp/matplotlib

USER appuser

ENV PYTHONUNBUFFERED=1
ENV PORT=7860
ENV MPLCONFIGDIR=/tmp/matplotlib

EXPOSE 7860

CMD ["python", "bot.py"]

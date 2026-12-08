FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY aqi_api.py chart.py bot.py storage.py stats.py cloud_sync.py scheduler.py ai_chat.py monitor.py analyze.py ./
RUN chmod 777 /app

ENV PYTHONUNBUFFERED=1
ENV PORT=7860
ENV MPLCONFIGDIR=/tmp/matplotlib
EXPOSE 7860

CMD ["python", "bot.py"]

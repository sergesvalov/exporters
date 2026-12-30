FROM python:3.15-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY weather_exporter.py weather_engine.py ./

# Fixed uid, like the other exporters of this repository.
RUN adduser -D -H -u 10001 exporter && mkdir /data && chown exporter /data
USER exporter

EXPOSE 9878
# /health answers 200 while the forecast (Open-Meteo) was read successfully recently.
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT', '9878'), timeout=3)"

CMD ["python", "weather_exporter.py"]

FROM python:3.15-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY cyprus_dams_exporter.py .

# Fixed uid, like the other exporters of this repository.
RUN adduser -D -H -u 10001 exporter
USER exporter

EXPOSE 9877
# /health answers 200 while the last refresh from the API succeeded.
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT', '9877'), timeout=3)"

CMD ["python", "cyprus_dams_exporter.py"]

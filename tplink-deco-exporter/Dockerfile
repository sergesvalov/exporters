FROM python:3.13-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY tplink_deco_exporter.py .

# Fixed uid, so a credentials file on the host can be made readable to it alone (chown 10001).
RUN adduser -D -H -u 10001 exporter
USER exporter

EXPOSE 9872
# /health answers 200 only after a successful poll. The first poll, with login, can take a minute.
HEALTHCHECK --interval=60s --timeout=5s --start-period=120s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT', '9872'), timeout=3)"

CMD ["python", "tplink_deco_exporter.py"]

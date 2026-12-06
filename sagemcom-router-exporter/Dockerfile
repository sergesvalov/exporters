FROM python:3.13-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY sagemcom_router_exporter.py .

# Fixed uid, so a credentials file on the host can be made readable to it alone (chown 10001).
RUN adduser -D -H -u 10001 exporter && mkdir /data && chown exporter /data
USER exporter
VOLUME /data

EXPOSE 9871
# /health answers 200 only after a successful poll of the router.
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT', '9871'), timeout=3)"

CMD ["python", "sagemcom_router_exporter.py"]

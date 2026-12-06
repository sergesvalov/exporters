FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=9877

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY cyprus_dams_exporter.py .

RUN useradd --system --no-create-home exporter
USER exporter

EXPOSE 9877
HEALTHCHECK --interval=60s --timeout=10s --start-period=20s \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/metrics' % os.environ.get('PORT', '9877'), timeout=8)"

CMD ["python", "cyprus_dams_exporter.py"]

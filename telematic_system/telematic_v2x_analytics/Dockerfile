FROM python:3.15.2-slim

COPY requirements.txt /tmp/requirements.txt
RUN pip3 install --no-cache-dir -r /tmp/requirements.txt

WORKDIR /app
COPY v2x_analytics v2x_analytics

RUN useradd --create-home --shell /bin/bash app && mkdir -p /state && chown app:app /state
USER app

CMD ["python", "-u", "-m", "v2x_analytics.ingest"]

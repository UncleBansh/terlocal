FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --user-group terlocal \
    && install -d -o terlocal -g terlocal /data
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY config.py run.py docker-entrypoint.sh ./
COPY app/ app/

ENTRYPOINT ["/bin/sh", "/app/docker-entrypoint.sh"]
CMD ["python", "/app/run.py"]

FROM python:3.11-slim

WORKDIR /app

ARG APP_VERSION=v1.0.0
LABEL org.opencontainers.image.version=${APP_VERSION}
ENV PYTHONUNBUFFERED=1
ENV APP_VERSION=${APP_VERSION}
ENV TZ=UTC
ENV PUID=1000
ENV PGID=1000

RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata gosu tini \
 && rm -rf /var/lib/apt/lists/*

RUN groupadd -g 1000 appgroup \
 && useradd -u 1000 -g 1000 -M -d /nonexistent -s /usr/sbin/nologin appuser

COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py cli.py downloads.py library_state.py logging_setup.py migration.py outcome_notes.py /app/
COPY progress_report.py recovery_worker.py release_policy.py reporting.py scan_state.py scheduler.py /app/
COPY progress.css /app/progress.css
COPY entrypoint.sh /app/entrypoint.sh

RUN chmod +x /app/entrypoint.sh

ENTRYPOINT ["/usr/bin/tini", "--", "/app/entrypoint.sh"]
EXPOSE 9898
CMD ["python", "/app/scheduler.py"]

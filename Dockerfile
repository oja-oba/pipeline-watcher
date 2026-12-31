# One image for the handler, the worker and the CI proxy (Stage 6).
# Secrets are never baked in: .env and .env.ci are excluded by .dockerignore and arrive at run time.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH=/opt/venv/bin:$PATH

# A virtual environment, because the worker refuses to run on a system Python (check_python).
RUN python -m venv /opt/venv
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

RUN useradd --create-home --uid 10001 watcher && mkdir -p /data && chown watcher /data
WORKDIR /app
COPY --chown=watcher . /app
USER watcher

# The command is set per service in deploy/docker-compose.yml.
CMD ["python", "-m", "inbox.worker"]

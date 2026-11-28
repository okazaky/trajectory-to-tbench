# Minimal image used only to grade untrusted sandboxes (see docker_verifier.py).
FROM python:3.12-slim

RUN pip install --no-cache-dir pytest==8.3.4 \
    && mkdir -p /app /tests \
    && chmod 0777 /app \
    && chmod 0755 /tests

WORKDIR /tests

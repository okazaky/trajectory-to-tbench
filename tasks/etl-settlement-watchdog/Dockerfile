FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir pytest==8.3.4

COPY environment/ /app/

RUN chmod +x /app/run_daily.sh \
    && python3 /app/seed_broken_db.py \
    && rm -f /app/seed_broken_db.py

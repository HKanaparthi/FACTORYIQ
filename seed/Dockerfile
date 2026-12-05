FROM python:3.11-slim

WORKDIR /app

COPY seed/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Build context is the repo root (context: . in docker-compose.yml).
# Paths below are relative to that root.
COPY seed/seed_baseline.py .
COPY simulator/tag_model.py .

CMD ["python", "seed_baseline.py"]

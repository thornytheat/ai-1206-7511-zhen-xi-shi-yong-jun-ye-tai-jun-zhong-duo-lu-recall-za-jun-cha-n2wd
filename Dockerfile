FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    MYCELIUM_HOST=0.0.0.0 \
    MYCELIUM_PORT=8000 \
    MYCELIUM_DB_PATH=/app/data/mycelium_sterile.sqlite \
    MYCELIUM_POLICY_PATH=/app/configs/sterile_policy.json \
    MYCELIUM_SEED_PATH=/app/configs/spawn_lots_seed.json

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY docs ./docs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data

EXPOSE 8000

CMD ["python3", "-m", "mycelium_spawn_recall.server"]

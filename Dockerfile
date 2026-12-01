FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY pyproject.toml ./
COPY game_review_radar ./game_review_radar
COPY alembic.ini ./
COPY migrations ./migrations
RUN pip install --no-cache-dir . && useradd --system --uid 10001 radar
USER radar
EXPOSE 8000
CMD ["uvicorn", "game_review_radar.web:app", "--host", "0.0.0.0", "--port", "8000"]

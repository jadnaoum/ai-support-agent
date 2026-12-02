# Railway build (railway.toml → builder = "DOCKERFILE").
# Python 3.9 to match the pinned deps; the React app is built in its own stage
# and only frontend/dist is copied into the final image.

FROM node:22-slim AS frontend
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.9-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt
COPY alembic.ini ./
COPY backend/ backend/
COPY prompts/ prompts/
COPY docs/kb/ docs/kb/
COPY scripts/ scripts/
COPY --from=frontend /app/frontend/dist frontend/dist
RUN useradd --create-home app && chown -R app /app
USER app
CMD ["sh", "-c", "alembic upgrade head && uvicorn backend.main:app --host 0.0.0.0 --port ${PORT:-8000}"]

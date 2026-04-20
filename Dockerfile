FROM node:20-bookworm-slim AS frontend-builder

WORKDIR /app

COPY frontend/package.json frontend/package-lock.json ./frontend/
RUN cd frontend && npm ci

COPY . .
RUN cd frontend && npm run build


FROM python:3.11-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt pyproject.toml ./
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src
COPY wsgi.py ./
COPY --from=frontend-builder /app/src/polyclaw/web/static/app ./src/polyclaw/web/static/app

EXPOSE 10000

CMD ["/bin/sh", "-c", "gunicorn --workers=2 --threads=4 --timeout=300 --bind 0.0.0.0:${PORT:-10000} wsgi:app"]

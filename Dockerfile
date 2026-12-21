# syntax=docker/dockerfile:1
# Stages: base -> test (CI runs the suite inside the image) -> runtime (default, last).
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src ./src
COPY config ./config
COPY dashboard ./dashboard
RUN useradd --uid 10001 --no-create-home app && mkdir -p /app/data && chown app /app/data

# docker build --target test -t hcit:test . && docker run --rm hcit:test
FROM base AS test
COPY requirements-dev.txt pyproject.toml ./
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY tests ./tests
COPY logs/sample_logs ./logs/sample_logs
USER app
CMD ["pytest", "-q", "-p", "no:cacheprovider"]

# Default target: what docker compose builds and runs.
FROM base AS runtime
USER app
EXPOSE 8000
HEALTHCHECK CMD python -c "import urllib.request;urllib.request.urlopen('http://localhost:8000/health')"
CMD ["uvicorn", "--factory", "src.api:create_app", "--host", "0.0.0.0", "--port", "8000"]

# Dockerfile for Daphne
FROM python:3.11-slim

WORKDIR /app

# Build-time commit for version display in webapp (e.g. docker build --build-arg GIT_COMMIT=$(git rev-parse --short HEAD) ...)
ARG GIT_COMMIT=unknown
ENV GIT_COMMIT=${GIT_COMMIT}

# Install uv for fast dependency management
RUN pip install uv

# Copy dependency files and package source (for better caching)
COPY pyproject.toml uv.lock* README.md ./
COPY daphne/ ./daphne/

# Install dependencies (include sms extra for daphne-sms: FastAPI, uvicorn)
RUN uv pip install --system ".[sms]"

# Default: daphne-sms for deployment. Override for CLI: docker run ... daphne
CMD ["daphne-sms"]

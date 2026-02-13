# Dockerfile for Daphne
FROM python:3.11-slim

WORKDIR /app

# Install uv for fast dependency management
RUN pip install uv

# Copy dependency files and package source (for better caching)
COPY pyproject.toml uv.lock* README.md ./
COPY daphne/ ./daphne/

# Install dependencies (include sms extra for daphne-sms: FastAPI, uvicorn)
RUN uv pip install --system ".[sms]"

# Default: daphne-sms for deployment. Override for CLI: docker run ... daphne
CMD ["daphne-sms"]

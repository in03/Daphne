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

# Persistent data: daphne.db (reminders, onboarding, working_memory, local_chunks) + local_store.faiss
ENV DATA_DIR=/data
RUN mkdir -p /data
VOLUME /data

# Default: daphne-sms for deployment. Override for CLI: docker run ... daphne
CMD ["daphne-sms"]

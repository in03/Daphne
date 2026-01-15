# Dockerfile for Daphne
FROM python:3.11-slim

WORKDIR /app

# Install uv for fast dependency management
RUN pip install uv

# Copy dependency files first (better caching)
COPY pyproject.toml uv.lock* ./

# Install dependencies
RUN uv pip install --system -e .

# Copy application code
COPY src/ ./src/

# Default command (can be overridden)
CMD ["daphne"]

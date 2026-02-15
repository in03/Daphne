# Dockerfile for Daphne
FROM python:3.11-slim

WORKDIR /app

# 1. Install dependencies first (stays cached)
RUN pip install uv
COPY pyproject.toml uv.lock* README.md ./

# Create dummy directory to allow editable/local install if needed
RUN mkdir daphne && touch daphne/__init__.py
RUN uv pip install --system ".[sms]"

# 2. Copy source code (invalidates only if files change)
COPY daphne/ ./daphne/

# 3. THE CACHE BUSTER
# This MUST stay at the bottom. When Dokploy passes a new SHA, 
# only the layers below this line will re-run.
ARG GIT_COMMIT=unknown
ENV GIT_COMMIT=${GIT_COMMIT}

# Default: daphne-sms for deployment
CMD ["daphne-sms"]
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

# THE FORCE MOVE
ARG GIT_COMMIT=unknown
RUN echo "DEBUG: The commit is ${GIT_COMMIT}"
ENV GIT_COMMIT=${GIT_COMMIT}

CMD ["daphne-sms"]
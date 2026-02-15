# Dockerfile for Daphne
FROM python:3.11-slim

WORKDIR /app

# Build-time commit for version display (e.g. --build-arg GIT_COMMIT=$(git rev-parse --short HEAD))
ARG GIT_COMMIT=unknown
ENV GIT_COMMIT=${GIT_COMMIT}

RUN pip install uv

# Copy deps and source (install needs real daphne/ to build the package)
COPY pyproject.toml uv.lock* README.md ./
COPY daphne/ ./daphne/

RUN uv pip install --system ".[sms]"

CMD ["daphne-sms"]
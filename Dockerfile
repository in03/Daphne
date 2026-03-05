# Dockerfile for Daphne (multi-stage: extract commit SHA without git in final image)
# -------------------------------------------------------------------------------
# Stage 1: Extract Git short SHA from .git (Dokploy sends full repo including .git)
FROM alpine/git AS extractor
COPY .git /repo/.git
WORKDIR /repo
RUN git rev-parse --short HEAD > commit_sha && test -s commit_sha || exit 1

# Stage 2: Production Python image (no git, no .git)
FROM python:3.11-slim

WORKDIR /app

# Commit SHA from extractor stage (slim final image)
COPY --from=extractor /repo/commit_sha /app/commit_sha
ENV GIT_COMMIT_FILE=/app/commit_sha

RUN pip install uv

# Copy deps and source (install needs real daphne/ to build the package)
COPY pyproject.toml uv.lock* README.md ./
COPY daphne/ ./daphne/

RUN uv pip install --system ".[sms]"

CMD ["daphne-sms"]
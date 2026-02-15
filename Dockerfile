# Dockerfile for Daphne (multi-stage: extract commit SHA without git in final image)
# -------------------------------------------------------------------------------
# Stage 1: Extract Git short SHA from .git (Dokploy sends full repo including .git)
FROM alpine/git AS extractor
COPY .git /repo/.git
WORKDIR /repo
RUN git rev-parse --short HEAD > commit_sha 2> git_err.txt || true; \
    if [ ! -s commit_sha ]; then \
      echo "ERROR: Git commit extraction failed (.git missing or invalid)" >&2; \
      [ -s git_err.txt ] && echo "git stderr:" >&2 && cat git_err.txt >&2; \
      exit 1; \
    fi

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
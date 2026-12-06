FROM python:3.12-slim

LABEL maintainer="arunrajiah"
LABEL description="cctvQL — Conversational query layer for CCTV systems"

WORKDIR /app

# Install system deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Copy source first: installing before the package exists leaves an empty
# install and the cctvql command fails with ModuleNotFoundError (issue #9)
COPY pyproject.toml README.md ./
COPY cctvql/ ./cctvql/
RUN pip install --no-cache-dir ".[mqtt,onvif]"
COPY config/example.yaml ./config/config.yaml

ENV PYTHONUNBUFFERED=1

EXPOSE 8000

CMD ["cctvql", "serve", "--host", "0.0.0.0", "--port", "8000"]

FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    procps \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -s /bin/bash user \
    && mkdir -p /space \
    && chown user:user /space

USER user
WORKDIR /space
CMD ["sleep", "infinity"]
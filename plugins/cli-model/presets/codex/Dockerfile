FROM node:22-bookworm-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && npm install --global --no-audit --no-fund @openai/codex@0.166.0-alpha.6 \
    && npm cache clean --force \
    && apt-get clean \
    && install -d -o node -g node -m 0700 /home/codex /home/codex/.codex
ENV HOME=/home/codex
USER node
WORKDIR /work
CMD ["codex", "--version"]

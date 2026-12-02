FROM node:24-bookworm-slim@sha256:d6aa754f16b3197301076f047b5def2f02ea1dbbc2ca920407d46d7ec7f87b20
RUN apt-get update && apt-get install -y --no-install-recommends bash g++ python3 python3-matplotlib fonts-dejavu-core poppler-utils ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/agent
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts && npm cache clean --force
COPY proxy.mjs tools.ts entrypoint.mjs package-files.mjs attachment-files.mjs command-limits.mjs resource-limits.mjs manager.mjs control-client.mjs snapshot.py ./
ENV PI_OFFLINE=1 PI_TELEMETRY=0 PI_CODING_AGENT_DIR=/state HOME=/tmp
ENV MPLBACKEND=Agg MPLCONFIGDIR=/tmp/matplotlib
WORKDIR /workspace
USER root
ENTRYPOINT ["node", "/opt/agent/manager.mjs"]

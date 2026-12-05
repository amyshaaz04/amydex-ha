FROM node:24-bookworm-slim AS frp
ARG TARGETARCH
COPY download-frpc.mjs /tmp/download-frpc.mjs
RUN cd /tmp && node download-frpc.mjs && tar -xzf frp.tar.gz && install -m 755 /tmp/frp_*_linux_*/frpc /usr/local/bin/frpc

FROM node:24-bookworm-slim
WORKDIR /app
COPY --from=frp /usr/local/bin/frpc /usr/local/bin/frpc
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts
COPY start.mjs connector-installer.mjs managed-agent.mjs bridges.mjs home-assistant.mjs supervisor-http.mjs discovery.mjs classic-ai.mjs install-classic.mjs classic-backup.mjs classic-backup-panel.css classic-backup-panel.js ./
COPY homzia_classic_ai/ ./homzia_classic_ai/
ENTRYPOINT ["node", "/app/start.mjs"]

FROM node:24-bookworm-slim AS dependencies
ARG TARGETARCH
WORKDIR /tmp
COPY verify-build-assets.mjs ./
COPY vendor/ ./vendor/
RUN --network=none set -eu; \
    archive="$(node verify-build-assets.mjs)"; \
    tar -xzf "vendor/$archive.tar.gz" "$archive/frpc" "$archive/LICENSE"; \
    install -D -m 755 "$archive/frpc" /out/bin/frpc; \
    install -D -m 644 "$archive/LICENSE" /out/licenses/frp; \
    mkdir -p /out/node_modules/yaml; \
    tar -xzf vendor/yaml-2.9.1.tgz -C /out/node_modules/yaml --strip-components=1

FROM node:24-bookworm-slim
WORKDIR /app
COPY --from=dependencies /out/bin/frpc /usr/local/bin/frpc
COPY --from=dependencies /out/licenses/frp /usr/local/share/licenses/frp
COPY --from=dependencies /out/node_modules/ ./node_modules/
COPY package.json package-lock.json ./
COPY start.mjs connector-installer.mjs managed-agent.mjs bridges.mjs home-assistant.mjs supervisor-http.mjs discovery.mjs classic-ai.mjs install-classic.mjs classic-backup.mjs classic-backup-panel.css classic-backup-panel.js classic-migration.mjs classic-firebase-config.json ./
COPY app-updates.mjs controller-management.mjs ./
COPY homzia_classic_ai/ ./homzia_classic_ai/
ENTRYPOINT ["node", "/app/start.mjs"]

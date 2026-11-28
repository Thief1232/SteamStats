# Caddy with the Caddyfile baked into the image. A bind mount of the file doesn't survive
# Dokploy's redeploys (it re-clones the repo into a new folder and keeps the old container),
# so every change to the Caddyfile rebuilds this image and the container gets recreated.
# Locally docker-compose.override.yml mounts the file over this one for live edits.
FROM caddy:2.10-alpine
COPY Caddyfile /etc/caddy/Caddyfile

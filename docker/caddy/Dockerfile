# Caddy with the Cloudflare DNS plugin (for HELPDESK_TLS_MODE=cloudflare), plus the start
# script that picks the certificate mode. Bump both versions together and rebuild:
# docker compose build proxy
ARG CADDY_VERSION=2.11.8
# Built on the build machine's own platform and cross-compiled (Go does that), so an arm64
# image doesn't compile Caddy under emulation.
FROM --platform=$BUILDPLATFORM docker.io/library/caddy:${CADDY_VERSION}-builder AS build
ARG TARGETOS TARGETARCH
RUN if [ -n "$TARGETARCH" ]; then export GOOS="$TARGETOS" GOARCH="$TARGETARCH"; fi; \
    xcaddy build --with github.com/caddy-dns/cloudflare@a8737d095ad5a48ca031cea6ab704057dbc2d250

FROM docker.io/library/caddy:${CADDY_VERSION}
COPY --from=build /usr/bin/caddy /usr/bin/caddy
COPY modes/ /etc/caddy/modes/
COPY entrypoint.sh /usr/local/bin/helpdesk-proxy
ENTRYPOINT ["/usr/local/bin/helpdesk-proxy"]
CMD ["caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"]

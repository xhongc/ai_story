ARG ALPINE_IMAGE=alpine:3.20

FROM ${ALPINE_IMAGE} AS builder

ARG TARGETARCH
ENV OPENCODE_VERSION=2.6.4

COPY vendor/opencode/${OPENCODE_VERSION}/ /tmp/
RUN set -eu; \
    case "${TARGETARCH:-$(uname -m)}" in \
      amd64|x86_64) arch=x64-baseline ;; \
      arm64|aarch64) arch=arm64 ;; \
      *) echo "Unsupported TARGETARCH: ${TARGETARCH:-$(uname -m)}" >&2; exit 1 ;; \
    esac; \
    asset="opencode-linux-${arch}-musl.tar.gz"; \
    cd /tmp; \
    grep "  $asset$" SHA256SUMS | sha256sum -c -; \
    tar -xzf "$asset"; \
    chmod +x opencode

FROM ${ALPINE_IMAGE}

ARG OPENCODE_UID=100

ENV OPENCODE_PORT=9002 \
    OPENCODE_HOSTNAME=0.0.0.0

RUN apk add --no-cache ca-certificates libgcc libstdc++ python3 py3-pip \
    && addgroup -S opencode \
    && adduser -S -u "${OPENCODE_UID}" -G opencode -h /home/opencode opencode \
    && mkdir -p /home/opencode/app /home/opencode/.config/opencode \
    && chown -R opencode:opencode /home/opencode

COPY --from=builder --chmod=755 /tmp/opencode /usr/local/bin/opencode
COPY --chmod=755 start-opencode-serve.sh /usr/local/bin/start-opencode-serve.sh
COPY --chown=opencode:opencode .opencode/skills /home/opencode/.config/opencode/skills

WORKDIR /home/opencode/app
USER opencode

EXPOSE 9002

CMD ["/usr/local/bin/start-opencode-serve.sh"]

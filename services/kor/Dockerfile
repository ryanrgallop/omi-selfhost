# syntax=docker/dockerfile:1.7
ARG GO_BASE_IMAGE=golang:1.26-alpine
ARG ALPINE_BASE_IMAGE=alpine:3.21
ARG KOR_UPSTREAM_REPO=https://github.com/omelas-tech/kor.git
ARG KOR_UPSTREAM_SHA=376abea79931c0d68893b9b699674ac092344b80

FROM --platform=$BUILDPLATFORM ${GO_BASE_IMAGE} AS builder

ARG KOR_UPSTREAM_REPO
ARG KOR_UPSTREAM_SHA
ARG TARGETOS
ARG TARGETARCH

RUN apk add --no-cache git ca-certificates

WORKDIR /src/kor
RUN git init . && \
    git remote add origin "${KOR_UPSTREAM_REPO}" && \
    git fetch --depth 1 origin "${KOR_UPSTREAM_SHA}" && \
    git checkout --detach FETCH_HEAD

COPY patches/ /tmp/patches/
RUN for patch in /tmp/patches/*.patch; do \
      [ -e "$patch" ] || continue; \
      git apply --check "$patch"; \
      git apply "$patch"; \
    done

RUN go mod download && \
    ARCH="${TARGETARCH:-$(go env GOARCH)}" && \
    CGO_ENABLED=0 GOOS="${TARGETOS:-linux}" GOARCH="${ARCH}" \
      go build -trimpath -ldflags="-s -w" -o /out/kord ./cmd/kord && \
    CGO_ENABLED=0 GOOS="${TARGETOS:-linux}" GOARCH="${ARCH}" \
      go build -trimpath -ldflags="-s -w" -o /out/kor ./cmd/kor

FROM ${ALPINE_BASE_IMAGE}

RUN apk add --no-cache ca-certificates && \
    addgroup -S -g 10001 kor && \
    adduser -S -u 10001 -G kor -H kor

COPY --from=builder /out/kord /usr/local/bin/kord
COPY --from=builder /out/kor /usr/local/bin/kor
COPY firestore.indexes.json /etc/kor/firestore.indexes.json
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 755 /usr/local/bin/entrypoint.sh

ENV KORD_LISTEN=0.0.0.0:6565 \
    KORD_METRICS=127.0.0.1:6566 \
    KORD_ALLOW_PUBLIC_BIND=1 \
    KORD_LOG=info \
    KOR_INDEX_FILE=/etc/kor/firestore.indexes.json \
    KOR_APPLY_INDEXES=true

USER kor

EXPOSE 6565
HEALTHCHECK --interval=5s --timeout=3s --start-period=15s --retries=6 \
  CMD nc -z 127.0.0.1 "${KORD_LISTEN##*:}" || exit 1

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]

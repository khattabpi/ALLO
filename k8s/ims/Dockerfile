# ims-node: Kamailio, RTPEngine and Python for the IMS pods and the telecom exporter.
# Build: sudo podman build -t ims-node:latest k8s/ims
FROM debian:12-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    kamailio kamailio-sqlite-modules kamailio-extra-modules \
    kamailio-utils-modules kamailio-presence-modules \
    rtpengine python3 bash iproute2 iptables procps ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

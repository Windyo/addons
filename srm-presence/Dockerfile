# SRM Presence add-on for HAOS (amd64).
FROM python:3.13-slim-bookworm

ARG BUILD_VERSION=dev

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    BUILD_VERSION=${BUILD_VERSION}

# arping and ping for the recheck, ip for the interface/route lookup.
RUN apt-get update \
    && apt-get install -y --no-install-recommends iputils-arping iputils-ping iproute2 \
    && rm -rf /var/lib/apt/lists/*

COPY rootfs/app/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY rootfs/ /

LABEL io.hass.type="addon" \
      io.hass.arch="amd64" \
      io.hass.version="${BUILD_VERSION}" \
      io.hass.name="SRM Presence" \
      org.opencontainers.image.source="https://github.com/windyo/addons"

WORKDIR /app
CMD ["python3", "-m", "srm_presence"]

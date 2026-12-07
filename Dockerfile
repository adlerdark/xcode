# syntax=docker/dockerfile:1
# Ubuntu 24.04 base. ffmpeg is jellyfin-ffmpeg 8 (Jellyfin's build), not Ubuntu's 6.1: it bundles the Intel (iHD, i965)
# and AMD (radeonsi) VAAPI drivers and NVENC, GPU tone-mapping (tonemap_opencl), the fast CPU tonemapx, and it can
# tone-map Dolby Vision 5. Which GPU (if any) is used is detected at startup (app/hw.py); the LIBVA driver is per GPU.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CONFIG_DIR=/config \
    NVIDIA_VISIBLE_DEVICES=all \
    NVIDIA_DRIVER_CAPABILITIES=compute,video,utility \
    XDG_RUNTIME_DIR=/tmp \
    PATH=/opt/venv/bin:$PATH

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      intel-media-va-driver-non-free vainfo intel-opencl-icd ocl-icd-libopencl1 \
      python3 python3-venv ca-certificates curl tini tzdata mkvtoolnix \
 && curl -fsSL https://repo.jellyfin.org/jellyfin_team.gpg.key -o /etc/apt/keyrings/jellyfin.asc \
 && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/jellyfin.asc] https://repo.jellyfin.org/ubuntu noble main" \
      > /etc/apt/sources.list.d/jellyfin.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends jellyfin-ffmpeg8 \
 && ln -s /usr/lib/jellyfin-ffmpeg/ffmpeg /usr/local/bin/ffmpeg \
 && ln -s /usr/lib/jellyfin-ffmpeg/ffprobe /usr/local/bin/ffprobe \
 && rm -rf /var/lib/apt/lists/* \
 && ffmpeg -hide_banner -version | head -1

# dovi_tool re-injects Dolby Vision metadata into re-encoded video (mkvmerge then muxes it).
ARG DOVI_TOOL_VERSION=2.3.0
ARG DOVI_TOOL_SHA256=6aa166dbdcedb5c09bac99b832aa0013f6bc95aeb6db44d62d79b41c8abf0d98
RUN curl -fsSL -o /tmp/dovi.tgz "https://github.com/quietvoid/dovi_tool/releases/download/${DOVI_TOOL_VERSION}/dovi_tool-${DOVI_TOOL_VERSION}-x86_64-unknown-linux-musl.tar.gz" \
 && echo "${DOVI_TOOL_SHA256}  /tmp/dovi.tgz" | sha256sum -c - \
 && tar xzf /tmp/dovi.tgz -C /usr/local/bin ./dovi_tool \
 && rm /tmp/dovi.tgz && dovi_tool --version

COPY requirements.txt /tmp/requirements.txt
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt

COPY app /app
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

WORKDIR /app
EXPOSE 8484
VOLUME ["/config"]
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s CMD curl -fsS http://127.0.0.1:8484/healthz || exit 1
ENTRYPOINT ["/usr/bin/tini", "--", "/entrypoint.sh"]

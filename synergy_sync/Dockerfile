ARG BUILD_FROM=ghcr.io/home-assistant/amd64-base-debian:bookworm
FROM ${BUILD_FROM}

ENV PYTHONUNBUFFERED=1 \
    DISPLAY=:99 \
    NOVNC_DIR=/usr/share/novnc

# Virtual display + VNC server + noVNC web client (served by the panel)
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-venv python3-gi gir1.2-webkit2-4.1 xvfb x11vnc novnc fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /tmp/requirements.txt
RUN python3 -m venv --system-site-packages /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt

COPY synergy_sync /app/synergy_sync
COPY run.sh /run.sh
RUN chmod a+x /run.sh
WORKDIR /app

CMD ["/run.sh"]

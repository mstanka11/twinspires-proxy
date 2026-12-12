FROM mcr.microsoft.com/playwright/python:v1.49.0-jammy
RUN DEBIAN_FRONTEND=noninteractive TZ=Etc/UTC apt-get update \
 && DEBIAN_FRONTEND=noninteractive TZ=Etc/UTC apt-get install -y --no-install-recommends \
      ffmpeg fonts-dejavu-core xvfb x11vnc novnc websockify tzdata tini procps \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN playwright install chrome
COPY app ./app
COPY start.sh /srv/start.sh
RUN chmod +x /srv/start.sh
ENV DATA_DIR=/data
EXPOSE 8080 6080
# Docker (and Portainer) mark the container unhealthy if the web server stops answering.
HEALTHCHECK --interval=60s --timeout=10s --start-period=90s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/ping', timeout=8).status == 200 else 1)"
# tini is process 1: it cleans up the Chrome and ffmpeg processes that end, so they never pile up
# (a pile-up eventually stops Chrome from starting, which showed up as "cannot sign in").
ENTRYPOINT ["/usr/bin/tini", "-g", "--"]
CMD ["/srv/start.sh"]

FROM python:3.15-slim
# nsenter (util-linux) is how actions run the setup-*.sh scripts on the host itself.
RUN apt-get update \
 && apt-get install -y --no-install-recommends util-linux \
 && rm -rf /var/lib/apt/lists/* \
 && nsenter --version
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
COPY web web
# The version this image was built from, so the panel reports what's running, not what's on disk.
COPY VERSION .
ENV PYTHONUNBUFFERED=1
# Linux's C library keeps memory the panel is done with, up to tens of MB for each of its threads, and
# keeps more after each big download. These make it give that back, which matters on a small server:
# release checks used to add up to 200 MB. The underscore at the end of the last two belongs there.
# One of three parts that work together: see the note above _hand_back in app/releases.py.
ENV MALLOC_ARENA_MAX=2 MALLOC_MMAP_THRESHOLD_=131072 MALLOC_TRIM_THRESHOLD_=131072
EXPOSE 8080
# No port is published to the host; only Caddy reaches this over the shared Docker network.
# Forwarded headers are read by app/proxy.py, from Caddy only, so uvicorn's own handling is off.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers", "--no-server-header"]

# Pinned to the exact patch tag: a floating tag would move the interpreter on an
# unrelated rebuild. Matches the Python the tests run on.
FROM python:3.13.18-slim-bookworm

# HOME=/tmp because the root filesystem is read-only at runtime. FastMCP keeps its
# OAuth proxy state (client registrations, keys) under XDG_DATA_HOME, so pointing it
# at the /data volume keeps the connector signed in across restarts.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp XDG_DATA_HOME=/data/xdg BIND_HOST=0.0.0.0

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY mail_mcp ./mail_mcp

# Code stays root-owned so the service can't rewrite itself. The compose file sets
# the real service account; this default only keeps a bare `docker run` off root.
USER 65534:65534

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT', '45620'), timeout=4)"

CMD ["python", "-m", "mail_mcp.server"]

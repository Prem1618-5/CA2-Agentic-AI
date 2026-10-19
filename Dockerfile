# ---- build stage: install dependencies into a virtualenv -------------------
FROM python:3.13-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /venv
COPY requirements.txt .
RUN /venv/bin/pip install -r requirements.txt

# ---- runtime stage: minimal image, non-root user ----------------------------
FROM python:3.13-slim
ENV PATH=/venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    MINE_DB_PATH=/data/mine_agent.db MINE_ENV=production
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin mine \
 && mkdir -p /data && chown mine:mine /data
COPY --from=build /venv /venv
WORKDIR /app
COPY --chown=root:root mine_agent ./mine_agent
COPY --chown=root:root knowledge ./knowledge
COPY --chown=root:root site ./site
USER mine
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=3).status == 200 else 1)"
# The container is reachable only from the reverse proxy on the internal network,
# so X-Forwarded-For is trusted for client IPs (used by the rate limiter).
CMD ["uvicorn", "mine_agent.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*", "--no-server-header"]

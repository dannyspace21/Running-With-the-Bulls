# Claude Code, exactly as Anthropic publishes it.
FROM node:22-slim AS claude
RUN npm install -g @anthropic-ai/claude-code@2.1.358 \
 && cp -L "$(npm root -g)/@anthropic-ai/claude-code/bin/claude.exe" /claude && /claude --version

FROM python:3.13-slim
RUN useradd --uid 10001 --create-home bull && mkdir /data && chown bull:bull /data
COPY --from=claude /claude /usr/local/bin/claude
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
USER bull
ENV DATA_DIR=/data CLAUDE_CONFIG_DIR=/data/claude DISABLE_AUTOUPDATER=1 PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"]
# One process only: two copies would trade twice.
CMD ["uvicorn", "app.main:create", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]

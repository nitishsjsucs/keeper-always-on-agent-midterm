# Keeper in a container: the agent's whole world is /app/state (durable) and /app/workspace (its sandbox).
FROM python:3.12-slim
RUN useradd --create-home --uid 10001 keeper
WORKDIR /app
COPY pyproject.toml README.md ./
COPY keeper ./keeper
COPY config ./config
RUN pip install --no-cache-dir ".[claude]"
RUN mkdir -p state workspace && chown -R keeper:keeper /app
USER keeper
ENV PYTHONUNBUFFERED=1
EXPOSE 8770
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8770/api/state', timeout=4)"
CMD ["python", "-m", "keeper", "run"]

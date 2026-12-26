FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY agenthaggler ./agenthaggler
RUN pip install --no-cache-dir . && useradd --uid 1000 market && mkdir /data && chown market /data
USER market
WORKDIR /data
EXPOSE 8088
CMD ["agenthaggler", "market", "serve", "--host", "0.0.0.0", "--config", "/etc/market.yaml", "--db", "/data/market.db"]

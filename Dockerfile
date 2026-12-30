FROM ghcr.io/astral-sh/uv:python3.13-alpine

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache

COPY proxy.py decrypt_url.py tracker_scrape.py ./

EXPOSE 7070

CMD [".venv/bin/python", "proxy.py"]

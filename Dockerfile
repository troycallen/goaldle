FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS builder

WORKDIR /app
COPY requirements-railway.txt requirements.txt
RUN uv pip install --system --no-cache -r requirements.txt

FROM python:3.12-slim

COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

WORKDIR /app
COPY cv-api ./cv-api

WORKDIR /app/cv-api
EXPOSE 8001
CMD ["python", "main.py"]

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN useradd --system --uid 10001 mydairy && mkdir -p /app/data && chown -R mydairy /app/data
USER mydairy

EXPOSE 8000
# --proxy-headers / --forwarded-allow-ips: the client address comes from the proxy in front (Render, or Caddy on the VPS),
# so sign-in limits per IP see real visitors. Only safe because the container is never reachable except through that
# proxy. One worker: migrations run at start-up and must not run twice at once.
CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips=${FORWARDED_ALLOW_IPS:-*}"]

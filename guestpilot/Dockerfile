FROM python:3.13-slim-trixie

ARG CODEX_VERSION=0.172.0
ARG CODEX_SHA256=0b99526c185a4425fe96a2214fb7b6a6a7f7c1471883b7afbebe97e15e83e79e

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates chromium curl fonts-liberation tini tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && curl --fail --silent --show-error --location \
        "https://github.com/openai/codex/releases/download/rust-v${CODEX_VERSION}/codex-aarch64-unknown-linux-musl.tar.gz" \
        --output /tmp/codex.tar.gz \
    && echo "${CODEX_SHA256}  /tmp/codex.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/codex.tar.gz -C /tmp codex-aarch64-unknown-linux-musl \
    && install -m 755 /tmp/codex-aarch64-unknown-linux-musl /usr/local/bin/codex \
    && rm /tmp/codex.tar.gz /tmp/codex-aarch64-unknown-linux-musl \
    && codex --version

WORKDIR /opt/guestpilot
ENV PYTHONPATH=/opt/guestpilot:/opt/guestpilot/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PMS_CHROMIUM=/usr/bin/chromium

COPY requirements.txt .
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt

COPY config.yaml .
COPY app/ ./app/
# Fail the image build if the entry point, API or dashboard was excluded.
RUN python -c "import os, secrets; from app import ha_start; \
    from app.pms_api import app, openapi_30; from app.operations import dashboard; \
    os.environ['GUESTPILOT_DASHBOARD_TOKEN'] = secrets.token_urlsafe(32); \
    page = dashboard(bundled=True); \
    assert page.headers['X-GuestPilot-Dashboard'] == 'bundled'; \
    assert b'generated-reply' in page.body and b'inlineInspection' in page.body; \
    assert openapi_30()['info']['version'] == app.version"

EXPOSE 8000
ENTRYPOINT ["/usr/bin/tini", "-e", "143", "--"]
CMD ["python", "-m", "app.ha_start"]

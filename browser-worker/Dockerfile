FROM mcr.microsoft.com/playwright/python:v1.56.0-noble

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    BROWSER_AUDIT_REQUIRE_DURABLE_REPLAY=true

WORKDIR /srv/browser-worker
COPY browser-worker/requirements.txt ./requirements.txt
RUN python -m pip install --no-cache-dir --requirement requirements.txt
COPY browser_audit_service.py ./browser_audit_service.py

RUN useradd --create-home --shell /bin/bash pwuser && chown -R pwuser:pwuser /srv/browser-worker
ENV HOME=/home/pwuser
USER pwuser
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3).read()"
CMD ["uvicorn", "browser_audit_service:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]

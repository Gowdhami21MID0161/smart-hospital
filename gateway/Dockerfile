# API gateway + web UI. Build from the repository root: docker build -f gateway/Dockerfile -t smarthospital/gateway .
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt
COPY common /opt/common
RUN pip install /opt/common
COPY gateway/main.py /app/main.py
COPY gateway/static /app/static
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin appuser
USER 10001
ENV SERVICE_NAME=api-gateway
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]

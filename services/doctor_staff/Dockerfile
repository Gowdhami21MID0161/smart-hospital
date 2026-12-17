# doctor-staff-service — build from the repository root:
#   docker build -f services/doctor_staff/Dockerfile -t smarthospital/doctor-staff-service .
FROM python:3.11-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt
COPY common /opt/common
RUN pip install /opt/common
COPY services/doctor_staff/app /app/app
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin appuser && mkdir -p /data && chown appuser /data
USER 10001
ENV SERVICE_NAME=doctor-staff-service INVOICE_PDF_DIR=/data/invoices
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OTEL_SDK_DISABLED=true
WORKDIR /srv/api
COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check --require-hashes --only-binary=:all: -r requirements.txt \
    && python -c "import gdcm, psycopg" \
    && install -d -m 700 -o 10001 -g 10001 /srv/imaging
COPY alembic.ini .
COPY alembic/ alembic/
COPY app/ app/
USER 10001:10001
CMD ["uvicorn", "app.main:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8100", "--no-access-log", "--no-proxy-headers"]

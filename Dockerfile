FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
WORKDIR /opt/tracker
ENV HOME=/data PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TRACKER_BIND=0.0.0.0 TRACKER_MANAGED_DATA=/data
COPY requirements-server.txt .
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes -r requirements-server.txt \
    && mkdir /data && chown 10001:10001 /data && chmod 700 /data
COPY --chown=10001:10001 ownmile ownmile/
USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "ownmile.operations.managed"]

# ZipRescue: single-volume ZIP32 photo recovery service.
# stdlib-only Python, no build dependencies.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ZIPRESCUE_HOST=0.0.0.0 \
    ZIPRESCUE_PORT=8080 \
    ZIPRESCUE_MAX_UPLOAD=67108864

WORKDIR /app

# Numeric UID/GID keeps the image independent of distro account tooling.
COPY --chown=10001:10001 ziprescue/ ./ziprescue/

USER 10001:10001

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).status==200 else 1)"

ENTRYPOINT ["python3", "-m", "ziprescue.webapp"]
CMD ["--host", "0.0.0.0", "--port", "8080"]

FROM python:3.12-slim

RUN useradd --create-home --uid 1000 appuser \
    && mkdir -p /app /data /config \
    && chown appuser:appuser /data

WORKDIR /app

COPY app.py poll_single.html poll_double_sf.html ./
RUN cp /app/poll_single.html /app/poll.html

USER appuser

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

CMD ["python", "app.py"]

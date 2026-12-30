FROM python:3.12-slim

RUN useradd --create-home --uid 1000 appuser \
    && mkdir -p /app /data /config \
    && chown -R appuser:appuser /app /data /config

WORKDIR /app

COPY --chown=appuser:appuser app.py poll_single.html poll_double_sf.html ./
RUN cp /app/poll_single.html /app/poll.html

USER appuser

ENV PYTHONUNBUFFERED=1

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

CMD ["python", "app.py"]

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data PORT=8787
WORKDIR /app
RUN useradd --system --uid 1000 --user-group --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir -p /data && chown app:app /data
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py healthcheck.py entrypoint.sh ./
COPY templates ./templates
COPY static ./static
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 CMD ["python", "healthcheck.py"]
ENTRYPOINT ["./entrypoint.sh"]
CMD ["python", "app.py"]

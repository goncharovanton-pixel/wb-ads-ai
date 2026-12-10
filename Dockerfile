FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
# не от root: у процесса нет прав на систему контейнера, только на свою папку с данными
RUN useradd --uid 1000 --create-home app && mkdir -p /srv/data && chown -R app /srv/data
USER app
HEALTHCHECK --interval=2m --timeout=10s --start-period=2m --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=8).status == 200 else 1)"
# один процесс: фоновый цикл ставок живёт внутри приложения
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]

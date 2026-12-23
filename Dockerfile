FROM python:3.12-slim
WORKDIR /app
RUN groupadd --gid 10001 watcher && useradd --uid 10001 --gid 10001 --no-create-home watcher
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY core.py monitor.py commands.py config.toml ./
RUN mkdir /app/data && chown watcher:watcher /app/data
USER watcher
ENV PYTHONUNBUFFERED=1 DATA_DIR=/app/data
ENTRYPOINT ["python","monitor.py"]
CMD ["run"]

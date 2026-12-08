FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TASK_BOT_DB=/data/team_tasks.sqlite3 \
    TASK_BOT_TZ=Asia/Tehran

# Server is in Iran -> pypi.org is unreachable. Try Iranian PyPI mirrors in order.
ARG PIP_INDEXES="https://package-mirror.liara.ir/repository/pypi/simple https://mirror-pypi.runflare.com/simple https://repo.hmirror.ir/python/simple https://pypi.org/simple"

WORKDIR /app

COPY requirements.txt .
RUN for idx in $PIP_INDEXES; do \
        echo ">>> trying $idx"; \
        pip install --no-cache-dir --retries 2 --timeout 30 -i "$idx" -r requirements.txt && exit 0; \
    done; \
    echo "!!! all PyPI mirrors failed"; exit 1

COPY team_task_bot.py .

# SQLite database lives here -> mount a persistent volume on /data
VOLUME ["/data"]

CMD ["python", "team_task_bot.py"]

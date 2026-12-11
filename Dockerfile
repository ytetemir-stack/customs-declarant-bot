FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
        fonts-dejavu-core fonts-dejavu-extra fonts-noto-cjk libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# бот работает не от root: даже при уязвимости в разборе файлов у процесса нет прав на систему
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin bot && mkdir -p /app/data && chown bot /app/data \
    && (fc-cache -f || true)
COPY *.py ./
# корневая ФС контейнера может быть только для чтения: байткод не пишем, кэш шрифтов и временные файлы — в /tmp
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp XDG_CACHE_HOME=/tmp/.cache DB_PATH=/app/data/bot.db
USER bot
CMD ["python", "-u", "bot.py"]

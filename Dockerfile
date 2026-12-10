FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
        fonts-dejavu-core fonts-dejavu-extra fonts-noto-cjk libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
CMD ["python", "-u", "bot.py"]

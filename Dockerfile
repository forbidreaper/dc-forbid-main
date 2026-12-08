FROM python:3.11-slim

ENV MALLOC_ARENA_MAX=2 \
    PYTHONOPTIMIZE=2 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY main.py .

RUN pip install --no-cache-dir \
    git+[https://github.com/dolfies/discord.py-self.git](https://github.com/dolfies/discord.py-self.git) \
    aiohttp

CMD ["python", "-u", "main.py"]

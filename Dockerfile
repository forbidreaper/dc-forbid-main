FROM python:3.11-slim

# 2027 Prime Edition Anti-OOM Linux glibc & Python memory caps (Render 512MB safe)
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONOPTIMIZE=1 \
    PIP_NO_CACHE_DIR=1 \
    MALLOC_ARENA_MAX=2 \
    MALLOC_TRIM_THRESHOLD_=65536 \
    MALLOC_MMAP_THRESHOLD_=65536

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir aiohttp git+[https://github.com/dolfies/discord.py-self.git](https://github.com/dolfies/discord.py-self.git)

COPY main.py /app/main.py

CMD ["python", "-O", "main.py"]

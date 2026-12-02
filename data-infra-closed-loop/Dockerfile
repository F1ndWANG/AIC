FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
ARG INCLUDE_SCALE=0
COPY requirements-infra.txt requirements-scale.txt ./
RUN pip install --no-cache-dir -r requirements-infra.txt \
    && if [ "$INCLUDE_SCALE" = "1" ]; then pip install --no-cache-dir -r requirements-scale.txt; fi
COPY closedloop ./closedloop
RUN useradd --create-home --uid 10001 closedloop && mkdir /runtime && chown closedloop:closedloop /runtime
USER closedloop
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "closedloop.worker", "--root", "/runtime"]

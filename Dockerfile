# syntax=docker/dockerfile:1
# agent-crew: the crew process (bots, policy gateway, UI/API). No browser in here - each bot's computer is its own image.
FROM python:3.12-slim
RUN useradd --uid 10001 --create-home crew
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY crew ./crew
# optional build secret `ca` = a corporate/proxy CA for pip (never baked into the image)
RUN --mount=type=secret,id=ca,required=false \
    if [ -f /run/secrets/ca ]; then export PIP_CERT=/run/secrets/ca; fi; \
    pip install --no-cache-dir . && rm -rf /root/.cache
USER 10001
ENV CREW_DATA_DIR=/data/.crew CREW_WORKSPACE=/data/workspace CREW_LISTEN=0.0.0.0:8095 PYTHONUNBUFFERED=1
EXPOSE 8095
ENTRYPOINT ["crew", "-c", "/config/crew.yaml"]
CMD ["serve"]

FROM maven:3.9-eclipse-temurin-21 AS engine
WORKDIR /src
COPY engine/pom.xml .
RUN mvn -q -B dependency:go-offline
COPY engine/src src
RUN mvn -q -B package

FROM python:3.13-slim-bookworm
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
 && install -d /etc/apt/keyrings \
 && curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc | gpg --dearmor -o /etc/apt/keyrings/pgdg.gpg \
 && echo "deb [signed-by=/etc/apt/keyrings/pgdg.gpg] https://apt.postgresql.org/pub/repos/apt bookworm-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
 && apt-get update && apt-get install -y --no-install-recommends postgresql-client-17 \
 && apt-get purge -y gnupg && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*
COPY --from=eclipse-temurin:21-jre /opt/java/openjdk /opt/java
ENV PATH="/opt/java/bin:$PATH" PYTHONUNBUFFERED=1 REHEARSAL_ENGINE_JAR=/app/replay-engine.jar
WORKDIR /app
COPY backend/ .
RUN pip install --no-cache-dir -e . && useradd --system --uid 10001 app
COPY --from=engine /src/target/replay-engine.jar .
USER app
CMD ["uvicorn", "rehearsal.api:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]

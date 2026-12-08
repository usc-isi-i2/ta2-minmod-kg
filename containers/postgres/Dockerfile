FROM postgres:17-bookworm

ARG UID=1000
ARG GID=1000

# PostGIS, for spatial SQL; new databases get the extension from the init script
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        postgresql-$PG_MAJOR-postgis-3 \
        postgresql-$PG_MAJOR-postgis-3-scripts \
    && rm -rf /var/lib/apt/lists/*
COPY postgis.sql /docker-entrypoint-initdb.d/

RUN groupadd -f -g $GID minmod && useradd -ms /bin/bash minmod -u $UID -g $GID
RUN mkdir /database && chown -R minmod:minmod /database

ENV POSTGRES_USER=minmod
ENV POSTGRES_PASSWORD=criticalmaas2025
ENV POSTGRES_DB=minmod
ENV PGDATA=/database

USER minmod

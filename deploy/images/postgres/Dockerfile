# Core Postgres with pgvector (ADR-0008 s5). Same base as before (alpine, musl collation), so the existing data volume keeps working;
# never swap to the Debian pgvector image on an existing volume (glibc collation invalidates every text index).
FROM postgres:17.12-alpine@sha256:69bacad2d537e24ac7f3e54cf875c3f0c2e8a985a40db3f63d27ab777748cd67
# v0.8.7 (v1.0.0 does not compile on musl, research 0006 s3). The commit is checked, so a moved tag fails the build.
ARG PGVECTOR_TAG=v0.8.7
ARG PGVECTOR_COMMIT=f37c13f68b57d2c3472b2214fbcff699d6d34876
RUN set -eu; \
    apk add --no-cache --virtual .build-deps git build-base; \
    git clone --quiet --depth 1 --branch "$PGVECTOR_TAG" https://github.com/pgvector/pgvector.git /tmp/pgvector; \
    [ "$(git -C /tmp/pgvector rev-parse HEAD)" = "$PGVECTOR_COMMIT" ]; \
    make -C /tmp/pgvector OPTFLAGS="" with_llvm=no; \
    make -C /tmp/pgvector install with_llvm=no; \
    test -f "$(pg_config --sharedir)/extension/vector.control"; \
    rm -rf /tmp/pgvector; \
    apk del .build-deps

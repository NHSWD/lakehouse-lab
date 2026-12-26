# Apache Polaris Console (#432). Upstream publishes no release, image or npm lockfile: this builds one commit of
# apache/polaris-tools with package-lock.json (generated here from that commit's package.json). keycloak-only.patch
# leaves Keycloak as the only sign-in on the login page, which starts by itself unless a sign-in failed, makes logout
# go to "sign out everywhere" (VITE_SIGNOUT_URL in config.js), and finds the principal by the token's user name, not its `sub`
# (a UUID in Keycloak). Build context: this directory.
# To move to another commit: change the URL and checksum, then regenerate the lockfile and check the patch.
FROM node:22-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400 AS build

ADD --checksum=sha256:3f1856d228a526690d91b07403681e408d27f4b0af0db9072adadc07bec813ff \
    https://codeload.github.com/apache/polaris-tools/tar.gz/0a7a41bcf6dcd9df782efe77591adf60f4a8031d /tmp/src.tar.gz
RUN mkdir /src && tar -xzf /tmp/src.tar.gz -C /src --strip-components=1
WORKDIR /src/console
COPY package-lock.json keycloak-only.patch ./
RUN apk add --no-cache patch && patch -p2 < keycloak-only.patch && npm ci --no-audit --no-fund && npm run build

FROM nginxinc/nginx-unprivileged:1.30.6-alpine@sha256:f5116ed4606f3eb015dd4a8e28cb9b351476dc0ad4bc6e9f93b19cec130cdf03
COPY --from=build /src/console/dist /usr/share/polaris-console
COPY --from=build /src/console/LICENSE-BUNDLE /src/console/NOTICE /usr/share/licenses/polaris-console/

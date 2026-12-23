# 0012 cert-manager and TLS per service

Issues #399, #398. Desk research, 2026-12-23: nothing was installed or measured.
Marks: **[V]** = read in the page or source cited; **[U]** = not confirmed, to be checked by the part that needs it.

## cert-manager

| Question | Finding |
|---|---|
| Version to pin | **v1.22.0** (chart and images), released 2026-12-17 **[V]** [releases](https://github.com/cert-manager/cert-manager/releases/tag/v1.22.0) |
| Kubernetes 1.37 | 1.22 supports 1.34 to 1.38 and is tested on 1.34 to 1.37. 1.21 stops at 1.36 **[V]** [supported releases](https://cert-manager.io/docs/releases/) |
| Chart | `cert-manager` from `https://charts.jetstack.io` (also `oci://quay.io/jetstack/charts`), `kubeVersion >= 1.22` **[V]** |
| ARM64 | the image indexes of all five images at v1.22.0 list `arm64` **[V]** quay.io registry API |
| CRDs | chart values `crds.enabled` (default false) and `crds.keep` (default true) **[V]** chart values |

Image index digests at v1.22.0 (`quay.io/jetstack/cert-manager-<name>`):

| Name | Digest |
|---|---|
| controller | `sha256:cf1702d844d598bb53e8a4dd4effe4f841b3794859283f82fb8f450dd0e46802` |
| webhook | `sha256:22153db422d5069ee492b77d62891e4b8b9ab9dd11f18eaee0ff24d4af89ee5b` |
| cainjector | `sha256:bdadc8b553f396f148ad62586b573f8faf47a1e4fc4891114374e1ac387aa7ca` |
| startupapicheck | `sha256:311055fc234654f6a1fa2d2ab3056e4e50c78bd5bad8874122da53ff19cb151b` |

### Behaviour the design relies on
- A CA issuer signs from a Secret. For a `ClusterIssuer` it lies in the cluster resource namespace (`cert-manager` by
  default). The CA is not rotated automatically, and replacing it does not reissue leaves **[V]**
  [CA issuer](https://cert-manager.io/docs/configuration/ca/).
- Deleting a `Certificate` keeps its Secret unless `--enable-certificate-owner-ref` is set (chart default false).
  `privateKey.rotationPolicy` defaults to `Always` since 1.18. Default duration is 90 days, renewal at two thirds.
  `additionalOutputFormats: CombinedPEM` adds `tls-combined.pem` (key, then chain) **[V]**
  [Certificate](https://cert-manager.io/docs/usage/certificate/).
- At v1.22.0 `AdditionalCertificateOutputFormats` is GA and `NameConstraints` is beta, both on by default **[V]**
  [features.go](https://github.com/cert-manager/cert-manager/blob/v1.22.0/internal/controller/feature/features.go).
- 1.22 changes the ECDSA default to P-384 and drops key encipherment from ECDSA default usages: set `size` and `usages`
  explicitly **[V]** [1.22 notes](https://cert-manager.io/docs/releases/release-notes/release-notes-1.22/).
- trust-manager (v0.26.0) distributes CA bundles. Its documentation advises against pointing a `Bundle` at a
  cert-manager Secret **[V]** [trust-manager](https://cert-manager.io/docs/trust/trust-manager/).

### RAM
- The chart sets **no** requests or limits, and the project publishes no figures. The controller's memory grows with
  the TLS Secrets it holds; cainjector can be narrowed with `--namespace=cert-manager` and
  `--enable-certificates-data-source=false` when it serves cert-manager alone **[V]**
  [best practice](https://cert-manager.io/docs/installation/best-practice/),
  [scaling](https://cert-manager.io/docs/devops-tips/scaling-cert-manager/).
- The figures in ADR-0015 are therefore **estimates [U]**. The first part must measure them.

## TLS per service

"Cert change" is what a renewed certificate needs. A service with no native TLS would need a proxy sidecar.

| Service | Server TLS | Cert change | Source |
|---|---|---|---|
| Trino 484 | PEM or Java keystore; already on. Key then certificate in one unencrypted PEM, SAN required | reloaded every `http-server.https.ssl-context.refresh-time` (1m); internal-communication keystore **[U]** | **[V]** [HTTP server](https://trino.io/docs/current/admin/properties-http-server.html), [PEM](https://trino.io/docs/current/security/inspect-pem.html) |
| PostgreSQL 17 | `ssl`, `ssl_cert_file`, `ssl_key_file`; key 0600, or root-owned 0640 | configuration reload | **[V]** [SSL](https://www.postgresql.org/docs/17/ssl-tcp.html) |
| Keycloak 26.8 | `https-certificate-file`, `-key-file`; management port follows | reload every hour | **[V]** [TLS](https://www.keycloak.org/server/enabletls), [management](https://www.keycloak.org/server/management-interface) |
| Polaris 1.9.1 (Quarkus) | `quarkus.http.ssl.certificate.*`, `quarkus.management.ssl.certificate.*`; property names on 1.9.1 **[U]** | `reload-period` | **[V]** for Quarkus [management](https://quarkus.io/guides/management-interface-reference) |
| SeaweedFS 4.57 S3 | `-s3.cert.file`, `-s3.key.file`; with no `-s3.port.https` the S3 port itself turns TLS | **[U]** | **[V]** [s3.go](https://github.com/seaweedfs/seaweedfs/blob/4.57/weed/command/s3.go) |
| SeaweedFS master, volume, filer | `[https.*]` and `[grpc.*]` in `security.toml`; gRPC TLS is mutual. Chart 4.58 `enableSecurity` issues cert-manager certificates; all-in-one coverage **[U]** | restart **[U]** | **[V]** [scaffold](https://github.com/seaweedfs/seaweedfs/blob/4.57/weed/command/scaffold/security.toml) |
| Spark Connect 4.1.4 | none: the server builds no TLS context | - | **[V]** [SparkConnectService](https://github.com/apache/spark/blob/v4.1.4/sql/connect/server/src/main/scala/org/apache/spark/sql/connect/service/SparkConnectService.scala) (no SSL setting in it) |
| Dagster 1.13.33 webserver, code server | none; `--use-ssl` is client side only | proxy | **[V]** [webserver CLI](https://github.com/dagster-io/dagster/blob/1.13.33/python_modules/dagster-webserver/dagster_webserver/cli.py), [api CLI](https://github.com/dagster-io/dagster/blob/1.13.33/python_modules/dagster/dagster/_cli/api.py) |
| nginx sidecars (Dagster, OpenSearch) | `ssl_certificate`; with a variable in the path it is loaded per handshake | per handshake, else reload | **[V]** [ssl module](https://nginx.org/en/docs/http/ngx_http_ssl_module.html) |
| Redpanda 26.3 | `kafka_api_tls`, `admin_api_tls`, `rpc_server_tls`, `pandaproxy_api_tls`, `schema_registry_api_tls` | **restart** | **[V]** [encryption](https://docs.redpanda.com/current/manage/security/encryption/) |
| Cube 1.8.42 REST, SQL | none: the SQL API answers `N` to SSLRequest; `CUBEJS_ENABLE_TLS` was removed | proxy | **[V]** [protocol.rs](https://github.com/cube-js/cube/blob/v1.8.42/rust/cubesql/pg-srv/src/protocol.rs), [server.ts](https://github.com/cube-js/cube/blob/v1.8.42/packages/cubejs-server/src/server.ts) |
| OpenMetadata 2.1 | Dropwizard `https` connector with a Java keystore | restart **[U]** | **[V]** search extract of [enable SSL](https://docs.open-metadata.org/v2.1.x/deployment/security/enable-ssl/openmetadata-server) |
| Superset 6.1 | gunicorn `certfile`/`keyfile` through `GUNICORN_CMD_ARGS` **[U]** | restart **[U]** | [gunicorn settings](https://gunicorn.org/en/stable/settings.html) |
| Grafana 13 | `[server] protocol=https`, `cert_file`, `cert_key` | **[U]** | **[V]** [HTTPS](https://grafana.com/docs/grafana/latest/setup-grafana/set-up-https/) |
| Prometheus, postgres-exporter | `--web.config.file` with `tls_server_config` | read per request | **[V]** for Prometheus [web config](https://prometheus.io/docs/prometheus/latest/configuration/https/) |
| oauth2-proxy 7.15 | `--tls-cert-file`, `--tls-key-file` | **[U]** | **[V]** [TLS](https://oauth2-proxy.github.io/oauth2-proxy/configuration/tls) |
| JupyterLab | `--certfile`, `--keyfile` | restart **[U]** | **[V]** [public server](https://jupyter-server.readthedocs.io/en/latest/operators/public-server.html) |
| Streamlit (chat) | `server.sslCertFile`, `sslKeyFile`; its documentation advises against it in production | **[U]** | **[V]** [HTTPS](https://docs.streamlit.io/develop/concepts/configuration/https-support) |
| Ollama (host process) | only an HTTP server; its FAQ points to a reverse proxy | - | **[V]** [FAQ](https://docs.ollama.com/faq) |
| shop API, audit writer, Dagster exporter (our code) | Python `ssl` | code | - |

## Exposure today
- Every container of the rendered charts, third-party ones included, drops all capabilities, so it cannot open a raw
  socket to capture or spoof other pods' traffic (`tests/unit/test_k8s_security.py`, which records no exception).
- The cluster has one node and kindnet; ingress is denied by default (`scripts/kube/network.py`). Pod traffic does not
  leave the VM.
- Host ports are `kubectl port-forward` on 127.0.0.1: loopback on the Mac, then the API server's TLS connection.
- So reading in-cluster plaintext takes root on the node, which can already read every Secret and key **[U]** (reasoning,
  not tested).

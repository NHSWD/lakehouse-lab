"""ConfigMaps and Secrets rendered from .env and deploy/config (mixin of Cluster)."""

from __future__ import annotations

import base64
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

from . import flipt
from .common import Refused, ns
from .config import labconfig, labflipt
from .console import console_files
from .portal import portal_files
from .render import (
    DB_SCRIPTS,
    db_bootstrap,
    fill,
    render_configmap,
    render_secret,
    s3_identities,
    split_env,
    tree_files,
)
from .scoping import TRINO_CLIENTS, WORKLOAD_SECRETS, secret_name

KUBELET_CERT = "/var/lib/kubelet/pki/kubelet.crt"


def jwt_key_pair() -> dict[str, bytes]:
    """A new RSA key pair as OpenMetadata reads it: DER files, the private key PKCS8."""
    with tempfile.TemporaryDirectory() as tmp:
        pem, private, public = (Path(tmp) / f for f in ("key.pem", "private_key.der", "public_key.der"))
        for args in (
            ["genrsa", "-out", pem, "2048"],
            ["pkcs8", "-topk8", "-nocrypt", "-in", pem, "-outform", "DER", "-out", private],
            ["rsa", "-in", pem, "-pubout", "-outform", "DER", "-out", public],
        ):
            subprocess.run(["openssl", *map(str, args)], check=True, capture_output=True)
        return {f.name: f.read_bytes() for f in (private, public)}


def token_key_pair() -> dict[str, bytes]:
    """A new RSA key pair as Polaris reads it: PEM files, the private key PKCS8."""
    with tempfile.TemporaryDirectory() as tmp:
        private, public = Path(tmp) / "private.pem", Path(tmp) / "public.pem"
        for args in (
            ["genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", private],
            ["pkey", "-in", private, "-pubout", "-out", public],
        ):
            subprocess.run(["openssl", *map(str, args)], check=True, capture_output=True)
        return {f.name: f.read_bytes() for f in (private, public)}


class Objects:
    def ensure_om_jwt_keys(self) -> None:
        """The key pair OpenMetadata signs its tokens with (#303). Made once per cluster and never replaced, so it
        lives as long as the database that holds the tokens; it exists only in the Secret."""
        self._ensure_keys("openmetadata-jwt-keys", ns("governance"), jwt_key_pair)

    def ensure_polaris_token_keys(self) -> None:
        """The key pair Polaris signs its tokens with (#403). Without it each Polaris start makes its own, and clients
        holding a token from before a restart are refused until they are restarted too. Made once per cluster."""
        self._ensure_keys("polaris-token-keys", ns("core"), token_key_pair)

    def _ensure_keys(self, name: str, n: str, make: Callable[[], dict[str, bytes]]) -> None:
        if not self.kubectl("-n", n, "get", "secret", name, "--ignore-not-found", "-o", "name").strip():
            self.apply(render_secret(name, n, make()))

    def trino_config(self, src: Path, values: dict) -> Path:
        """Trino config with the ports resolved: the chart health-check script reads them from the file."""
        text = src.read_text()
        for var, key in (("TRINO_HTTP_PORT", "CPORT_TRINO"), ("TRINO_HTTPS_PORT", "CPORT_TRINO_HTTPS")):
            text = text.replace("${ENV:" + var + "}", values[key])
        out = self.root / ".k8s" / "trino-config.properties"
        out.parent.mkdir(exist_ok=True)
        out.write_text(text)
        return out

    def kubelet_certificate(self) -> str:
        """The public certificate the kubelet serves on port 10250, self-signed unless the node is configured otherwise.
        It is read over minikube's own channel, not from the port it is used to verify."""
        pem = self.minikube("ssh", "--", "sudo", "cat", KUBELET_CERT).replace("\r", "").strip()
        if not pem.startswith("-----BEGIN CERTIFICATE-----") or "PRIVATE KEY" in pem:
            raise Refused(f"no certificate in {KUBELET_CERT} on the node")
        return pem + "\n"

    def trino_ca(self) -> str:
        """The lab CA's certificate, from the Secret cert-manager keeps Trino's certificate in (ADR-0015)."""
        jsonpath = "jsonpath={.data.ca\\.crt}"
        data = self.kubectl("-n", ns("core"), "get", "secret", "trino-cert", "--ignore-not-found", "-o", jsonpath)
        pem = base64.b64decode(data.strip()).decode()
        if not pem.startswith("-----BEGIN CERTIFICATE-----") or "PRIVATE KEY" in pem:
            raise Refused(f"no CA certificate in Secret {ns('core')}/trino-cert: run make up")
        return pem

    def write_host_ca(self) -> str:
        """Write the CA certificate where host scripts read it, over one of an earlier cluster; returns it."""
        pem = self.trino_ca()
        out = self.root / "deploy" / "config" / "tls" / "ca.pem"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(pem)
        return pem

    def trust_objects(self, profiles: Sequence[str], ca: str) -> list[dict]:
        """The CA certificate, and nothing else, for the namespaces whose pods verify Trino's certificate."""
        return [render_secret("trino-ca", ns(p), {"ca.pem": ca}) for p in profiles if p in TRINO_CLIENTS]

    def config_objects(self, profiles: Sequence[str]) -> list[dict]:
        values = self.values()
        # the pods read the live flags from Flipt, never from their environment
        pods = {name: v for name, v in values.items() if name not in labflipt.LIVE}
        plain, secret = split_env(pods, labconfig.secret_names(self.root))
        conf = self.root / "deploy" / "config"
        objs: list[dict] = []
        for p in profiles:
            if not WORKLOAD_SECRETS[p]:
                continue
            n = ns(p)
            objs.append(render_configmap("lakehouse-env", n, plain))
            objs += [
                render_secret(secret_name(w), n, {k: secret[k] for k in keys if k in secret})
                for w, keys in WORKLOAD_SECRETS[p].items()
            ]
        n = ns("core")
        txt = lambda path: path.read_text()  # noqa: E731
        t = conf / "trino"
        objs += [
            render_configmap(
                "trino-config",
                n,
                {
                    "config.properties": txt(t / "config.properties"),
                    "access-control.properties": txt(t / "access-control.properties"),
                    "jvm.config": txt(t / "jvm.config"),
                    "node.properties": txt(t / "node.properties"),
                    "http-event-listener.properties": txt(t / "http-event-listener.properties"),
                    "rules.json": txt(t / "rules.json"),
                },
            ),
            render_configmap(
                "polaris-scripts",
                n,
                {
                    "bootstrap.sh": txt(conf / "polaris/bootstrap.sh"),
                    "catalog-init.sh": txt(conf / "polaris/catalog-init.sh"),
                },
            ),
            render_configmap("postgres-init", n, {"init.sh": txt(conf / "postgres/init.sh")}),
            render_configmap("portal", n, portal_files(self.root, labconfig.port_tables(self.root, values))),
            render_configmap("polaris-console", n, console_files(self.root, values)),
            render_secret(
                "polaris-persistence",
                n,
                {"username": "polaris", "password": values["POLARIS_DB_PASSWORD"], "jdbcUrl": values["POLARIS_DB_URL"]},
            ),
            render_secret(
                "polaris-storage",
                n,
                {"awsAccessKeyId": values["S3_ADMIN_ACCESS_KEY"], "awsSecretAccessKey": values["S3_ADMIN_SECRET_KEY"]},
            ),
            render_secret("seaweedfs-s3-config", n, {"seaweedfs_s3_config": s3_identities(values)}),
        ]
        if "etl" in profiles:
            objs += [
                render_configmap(
                    "dagster-config",
                    ns("etl"),
                    {
                        "dagster.yaml": txt(conf / "dagster/dagster.yaml"),
                        "workspace.yaml": txt(conf / "dagster/workspace.yaml"),
                    },
                ),
                render_configmap(
                    "dagster-proxy",
                    ns("etl"),
                    {f: txt(conf / "dagster" / f) for f in ("proxy.nginx.conf", "proxy.js")},
                ),
                render_configmap(
                    "redpanda-bootstrap", ns("etl"), {"bootstrap.yaml": txt(conf / "redpanda/bootstrap.yaml")}
                ),
                render_configmap("spark-scripts", ns("etl"), {"entrypoint.sh": txt(conf / "spark/entrypoint.sh")}),
            ]
        objs += self.profile_objects(profiles, values, conf, txt)
        return objs

    def profile_objects(self, profiles: Sequence[str], values: dict[str, str], conf: Path, txt) -> list[dict]:
        """ConfigMaps and Secrets of governance, bi, ai and obs; one per mounted file or env interpolation."""
        root, objs = self.root, []
        for p in profiles:
            if p in DB_SCRIPTS:
                sql = db_bootstrap(txt(root / "scripts" / DB_SCRIPTS[p]))
                objs.append(render_configmap("db-bootstrap", ns(p), sql))
        n = ns("governance")
        proxy = {"proxy.nginx.conf": txt(conf / "opensearch/proxy.nginx.conf")}
        objs.append(render_configmap("opensearch-proxy", n, proxy))
        realm = values["KEYCLOAK_REALM"]
        common = {
            "OAUTH2_PROXY_PROVIDER": "keycloak-oidc",
            "OAUTH2_PROXY_HTTP_ADDRESS": f"0.0.0.0:{values['CPORT_OAUTH2_PROXY']}",
            "OAUTH2_PROXY_SKIP_OIDC_DISCOVERY": "true",
            "OAUTH2_PROXY_OIDC_ISSUER_URL": f"http://localhost:{values['PORT_KEYCLOAK']}/realms/{realm}",
            "OAUTH2_PROXY_LOGIN_URL": f"http://localhost:{values['PORT_KEYCLOAK']}/realms/{realm}"
            "/protocol/openid-connect/auth",
            "OAUTH2_PROXY_REDEEM_URL": f"http://keycloak:{values['CPORT_KEYCLOAK']}/realms/{realm}"
            "/protocol/openid-connect/token",
            "OAUTH2_PROXY_OIDC_JWKS_URL": f"http://keycloak:{values['CPORT_KEYCLOAK']}/realms/{realm}"
            "/protocol/openid-connect/certs",
            "OAUTH2_PROXY_EMAIL_DOMAINS": "*",
            "OAUTH2_PROXY_INSECURE_OIDC_ALLOW_UNVERIFIED_EMAIL": "true",
            "OAUTH2_PROXY_COOKIE_SECURE": "false",
            # a Keycloak logout or a removed role does not end a proxy session, so it is kept short (#428)
            "OAUTH2_PROXY_COOKIE_EXPIRE": "10h",
            "OAUTH2_PROXY_SKIP_PROVIDER_BUTTON": "true",
            "OAUTH2_PROXY_CODE_CHALLENGE_METHOD": "S256",
            "OAUTH2_PROXY_WHITELIST_DOMAINS": "localhost",
        }
        engineer = {"OAUTH2_PROXY_ALLOWED_ROLES": "data_engineer"}  # the realm role; every other user gets 403 (#355)
        for who, profile, port, upstream, extra in (
            ("dagster", "governance", "OAUTH2_PROXY_DAGSTER", f"dagster-webserver:{values['CPORT_DAGSTER']}", engineer),
            (
                "jupyter",
                "governance",
                "OAUTH2_PROXY_JUPYTER",
                f"jupyterlab:{values['CPORT_JUPYTERLAB']}",
                {**engineer, "OAUTH2_PROXY_PASS_ACCESS_TOKEN": "false"},
            ),
            # the sidecar of the overview page (ADR-0017): every persona, and it holds the pod's port
            (
                "portal",
                "core",
                "PORTAL",
                "127.0.0.1:8081",  # nginx.conf
                {
                    "OAUTH2_PROXY_HTTP_ADDRESS": f"0.0.0.0:{values['CPORT_PORTAL']}",
                    # what the signed-out page needs, and nothing else, is served without a session
                    "OAUTH2_PROXY_SKIP_AUTH_ROUTES": "GET=^/(signout\\.(html|js|json)|session\\.js|style\\.css|"
                    "fonts\\.css|favicon\\.svg)$",
                    # no tokens in the cookie: the browser sends every localhost cookie to every UI (#424)
                    "OAUTH2_PROXY_SESSION_COOKIE_MINIMAL": "true",
                },
            ),
        ):
            name, secret = f"oauth2-proxy-{who}", who.upper()
            env = {
                **common,
                "OAUTH2_PROXY_COOKIE_NAME": f"_oauth2_proxy_{who}",
                "OAUTH2_PROXY_REDIRECT_URL": f"http://localhost:{values['PORT_' + port]}/oauth2/callback",
                "OAUTH2_PROXY_UPSTREAMS": f"http://{upstream}",
                **extra,
            }
            objs += [
                render_configmap(f"{name}-env", ns(profile), env),
                render_secret(
                    name,
                    ns(profile),
                    {
                        "client-id": name,
                        "client-secret": values[f"KEYCLOAK_CLIENT_{secret}_PROXY_SECRET"],
                        "cookie-secret": values[f"OAUTH2_PROXY_{secret}_COOKIE_SECRET"],
                    },
                ),
            ]
        env, secret = flipt.proxy_objects(values)
        objs += [
            render_configmap("flipt-config", ns("core"), {"config.yml": txt(conf / "flipt/config.yml")}),
            render_configmap("oauth2-proxy-flipt-env", ns("core"), env),
            render_secret("oauth2-proxy-flipt", ns("core"), secret),
        ]
        oidc = {"client-id": "openmetadata", "client-secret": values["KEYCLOAK_CLIENT_OPENMETADATA_SECRET"]}
        objs += [
            render_secret("openmetadata-oidc", n, oidc),
            render_configmap("keycloak-realm", n, {"realm.json": txt(conf / "keycloak/realm.json")}),
            render_configmap("audit-writer-code", n, {"audit_writer.py": txt(root / "governance/audit_writer.py")}),
        ]
        if "bi" in profiles:
            n = ns("bi")
            objs += [
                render_configmap("cube-conf", n, {"cube.js": txt(conf / "cube/cube.js")}),
                render_configmap("cube-model", n, tree_files(root / "semantic", ["model/**/*"])),
                render_configmap("superset-assets", n, tree_files(conf / "superset" / "assets", ["**/*"])),
                render_configmap(
                    "superset-code",
                    n,
                    {name: txt(conf / "superset" / name) for name in ("create_users.py", "import_assets.py")},
                ),
            ]
        if "ai" in profiles:
            n = ns("ai")
            code = {**tree_files(root, ["ai/**/*.py", "apps/chat/**/*", "featureflags/*.py"])}
            corpus = tree_files(
                root,
                ["docs/adr/*.md", "docs/runbooks/*.md", "governance/README.md", "transform/models/**/*.yml"]
                + ["transform/snapshots/*.yml"],
            )
            objs += [render_configmap("ai-code", n, code), render_configmap("rag-corpus", n, corpus)]
        if "obs" in profiles:
            n = ns("obs")
            prom = fill(txt(root / "deploy/k8s/obs/prometheus.yml.tmpl"), values)
            prom += fill(txt(conf / "prometheus/trino.yml.tmpl"), values).replace(
                "/tmp/svc-prom.secret", "/etc/prom-secrets/svc-prom.secret"
            )
            dash = {f.name: f.read_text() for f in sorted((conf / "grafana/dashboards").glob("*.json"))}
            # the containers dashboard is the Kubernetes one: kubelet cAdvisor series per pod
            dash["containers.json"] = txt(root / "deploy/k8s/obs/dashboards/containers-k8s.json")
            realm = values["KEYCLOAK_REALM"]
            objs += [
                render_configmap(
                    "lh-obs-prometheus-config", n, {"prometheus.yml": prom, "kubelet.crt": self.kubelet_certificate()}
                ),
                render_secret("svc-prom", n, {"svc-prom.secret": values["KEYCLOAK_SVC_PROM_SECRET"]}),
                render_configmap("grafana-dashboards", n, dash),
                render_secret(
                    "grafana-admin", n, {"admin-user": "admin", "admin-password": values["GRAFANA_ADMIN_PASSWORD"]}
                ),
                render_configmap(
                    "grafana-env",
                    n,
                    {
                        "GF_SERVER_ROOT_URL": f"http://localhost:{values['PORT_GRAFANA']}",
                        "GF_AUTH_GENERIC_OAUTH_ENABLED": "true",
                        "GF_AUTH_GENERIC_OAUTH_NAME": "Keycloak",
                        "GF_AUTH_GENERIC_OAUTH_CLIENT_ID": "grafana",
                        "GF_AUTH_GENERIC_OAUTH_SCOPES": "openid profile email",
                        "GF_AUTH_GENERIC_OAUTH_AUTH_URL": f"http://localhost:{values['PORT_KEYCLOAK']}/realms/{realm}"
                        "/protocol/openid-connect/auth",
                        "GF_AUTH_GENERIC_OAUTH_TOKEN_URL": f"http://keycloak:{values['CPORT_KEYCLOAK']}/realms/{realm}"
                        "/protocol/openid-connect/token",
                        "GF_AUTH_GENERIC_OAUTH_API_URL": f"http://keycloak:{values['CPORT_KEYCLOAK']}/realms/{realm}"
                        "/protocol/openid-connect/userinfo",
                        "GF_AUTH_GENERIC_OAUTH_LOGIN_ATTRIBUTE_PATH": "preferred_username",
                        "GF_AUTH_GENERIC_OAUTH_ROLE_ATTRIBUTE_PATH": "contains(roles[*], 'grafana-admin') && 'GrafanaAdmin'"  # noqa: E501
                        " || contains(roles[*], 'grafana-viewer') && 'Viewer'",
                        "GF_AUTH_GENERIC_OAUTH_ROLE_ATTRIBUTE_STRICT": "true",
                        "GF_AUTH_GENERIC_OAUTH_ALLOW_ASSIGN_GRAFANA_ADMIN": "true",
                        "GF_AUTH_GENERIC_OAUTH_USE_PKCE": "true",
                        # no login page unless a sign-in failed; logout is "sign out everywhere" (ADR-0017)
                        "GF_AUTH_GENERIC_OAUTH_AUTO_LOGIN": "true",
                        "GF_AUTH_SIGNOUT_REDIRECT_URL": f"http://localhost:{values['PORT_PORTAL']}/signout.html",
                    },
                ),
                render_configmap("dagster-exporter-code", n, tree_files(root, ["orchestration/*.py"], "")),
            ]
            objs[-1]["data"] = {k.removeprefix("orchestration--"): v for k, v in objs[-1]["data"].items()}
        return objs

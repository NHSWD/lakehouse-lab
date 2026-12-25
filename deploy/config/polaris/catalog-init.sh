#!/bin/sh
# Idempotent: buckets, catalog, pipeline principal + grants, namespaces (ADR-0003 s3, s4). Safe to re-run.
# Uses only curl (image curlimages/curl has no jq): JSON is built with printf and tokens are cut out with sed.
# No key, password or token is a process argument: curl reads each from stdin or fd 3 (printf is a shell builtin).
set -eu
# Endpoints, region and catalog name come from the container environment (the chart, from .env): nothing is hard-coded.
POLARIS="${POLARIS_URL:?}"
S3="${S3_ENDPOINT:?}"
REGION="${S3_REGION:?}"
CAT="${POLARIS_CATALOG:?}"
LANDING="${S3_BUCKET_LANDING:?}"
WAREHOUSE="${S3_BUCKET_WAREHOUSE:?}"
CHECKPOINTS="${S3_BUCKET_CHECKPOINTS:?}"
PRINCIPAL="${POLARIS_PIPELINE_PRINCIPAL:?}"
fail() { echo "catalog-init: $*" >&2; exit 1; }
# quoted VALUE: VALUE escaped for a double-quoted string of a curl config file
quoted() { printf '%s' "$1" | sed 's/[\\"]/\\&/g'; }

# --- buckets (S3 PUT bucket is idempotent: 200 or 409 BucketAlreadyOwnedByYou)
for b in "$LANDING" "$WAREHOUSE" "$CHECKPOINTS"; do
  code=$(printf 'user = "%s:%s"\n' "$(quoted "$S3_ADMIN_ACCESS_KEY")" "$(quoted "$S3_ADMIN_SECRET_KEY")" \
    | curl -s -o /dev/null -w '%{http_code}' -X PUT -K - --aws-sigv4 "aws:amz:$REGION:s3" "$S3/$b")
  case "$code" in 200|409) echo "bucket $b: ok ($code)";; *) fail "bucket $b: HTTP $code";; esac
done

# --- root token
tok=$(printf '%s' "$POLARIS_ROOT_CLIENT_SECRET" | curl -s -X POST "$POLARIS/api/catalog/v1/oauth/tokens" \
  --data-urlencode grant_type=client_credentials --data-urlencode "client_id=$POLARIS_ROOT_CLIENT_ID" \
  --data-urlencode client_secret@- --data-urlencode scope=PRINCIPAL_ROLE:ALL \
  | sed -n 's/.*"access_token" *: *"\([^"]*\)".*/\1/p')
[ -n "$tok" ] || fail "no root token"
MGMT="$POLARIS/api/management/v1"
# api METHOD PATH [BODY]: prints the HTTP code, response body goes to /tmp/resp
api() {
  if [ $# -ge 3 ]; then
    printf '%s' "$3" | curl -s -o /tmp/resp -w '%{http_code}' -X "$1" "$MGMT$2" -H @/dev/fd/3 \
      -H 'Content-Type: application/json' --data-binary @- 3<<HEADER
Authorization: Bearer $tok
HEADER
  else
    curl -s -o /tmp/resp -w '%{http_code}' -X "$1" "$MGMT$2" -H @/dev/fd/3 3<<HEADER
Authorization: Bearer $tok
HEADER
  fi
}
# ok_or_exists LABEL CODE: 2xx and 409 (already exists) are fine
ok_or_exists() { case "$2" in 2??|409) echo "$1: ok ($2)";; *) echo "$1: HTTP $2" >&2; cat /tmp/resp >&2; exit 1;; esac; }

# --- catalog (drop-with-purge: Trino and dbt-trino drop tables with purge=true, which Polaris refuses by default).
# Polaris vends table-scoped credentials from SeaweedFS STS (ADR-0014; SeaweedFS has no KMS, hence kmsUnavailable).
# The create answers 409 for an existing catalog, so the same settings are then written with an update.
props=$(printf '{"default-base-location":"s3://%s/","polaris.config.drop-with-purge.enabled":"true"}' "$WAREHOUSE")
storage=$(printf '{"storageType":"S3","allowedLocations":["s3://%s/"],"endpoint":"%s","endpointInternal":"%s","pathStyleAccess":true,"kmsUnavailable":true,"region":"%s"}' "$WAREHOUSE" "$S3" "$S3" "$REGION")
ok_or_exists "catalog $CAT" "$(api POST /catalogs "$(printf '{"catalog":{"name":"%s","type":"INTERNAL","properties":%s,"storageConfigInfo":%s}}' "$CAT" "$props" "$storage")")"
code=$(api GET /catalogs/$CAT)
version=$(sed -n 's/.*"entityVersion" *: *\([0-9][0-9]*\).*/\1/p' /tmp/resp)
[ "$code" = 200 ] && [ -n "$version" ] || fail "catalog $CAT: cannot read it (HTTP $code)"
code=$(api PUT /catalogs/$CAT "$(printf '{"currentEntityVersion":%s,"properties":%s,"storageConfigInfo":%s}' "$version" "$props" "$storage")")
case "$code" in 200) echo "catalog $CAT: storage settings applied";; *) echo "update catalog $CAT: HTTP $code" >&2; cat /tmp/resp >&2; exit 1;; esac

# --- pipeline principal (created with the supplied credentials; see ADR-0003 s4 / s9 proof 1)
code=$(api POST /principals "$(printf '{"principal":{"name":"%s"},"credentialRotationRequired":false}' "$PRINCIPAL")")
case "$code" in
  2??) echo "principal $PRINCIPAL: created" ;;
  409) echo "principal $PRINCIPAL: exists" ;;
  *) echo "principal: HTTP $code" >&2; cat /tmp/resp >&2; exit 1 ;;
esac
# set the supplied credentials every run (idempotent)
code=$(api POST /principals/$PRINCIPAL/reset "$(printf '{"clientId":"%s","clientSecret":"%s"}' "$POLARIS_PIPELINE_CLIENT_ID" "$POLARIS_PIPELINE_CLIENT_SECRET")")
case "$code" in 2??) echo "pipeline credentials: set to supplied pair";; *) echo "reset with supplied credentials: HTTP $code" >&2; cat /tmp/resp >&2; exit 1;; esac

# --- roles and grants
ok_or_exists "principal role pipeline_role" "$(api POST /principal-roles '{"principalRole":{"name":"pipeline_role"}}')"
ok_or_exists "assign principal role" "$(api PUT /principals/$PRINCIPAL/principal-roles '{"principalRole":{"name":"pipeline_role"}}')"
ok_or_exists "catalog role pipeline_manage" "$(api POST /catalogs/$CAT/catalog-roles '{"catalogRole":{"name":"pipeline_manage"}}')"
ok_or_exists "grant CATALOG_MANAGE_CONTENT" "$(api PUT /catalogs/$CAT/catalog-roles/pipeline_manage/grants '{"grant":{"type":"catalog","privilege":"CATALOG_MANAGE_CONTENT"}}')"
ok_or_exists "bind catalog role" "$(api PUT /principal-roles/pipeline_role/catalog-roles/$CAT '{"catalogRole":{"name":"pipeline_manage"}}')"

# --- namespaces, created as the pipeline principal
ptok=$(printf '%s' "$POLARIS_PIPELINE_CLIENT_SECRET" | curl -s -X POST "$POLARIS/api/catalog/v1/oauth/tokens" \
  --data-urlencode grant_type=client_credentials --data-urlencode "client_id=$POLARIS_PIPELINE_CLIENT_ID" \
  --data-urlencode client_secret@- --data-urlencode scope=PRINCIPAL_ROLE:ALL \
  | sed -n 's/.*"access_token" *: *"\([^"]*\)".*/\1/p')
[ -n "$ptok" ] || fail "pipeline principal cannot get a token with the supplied credentials"
for ns in bronze silver gold; do
  code=$(curl -s -o /tmp/resp -w '%{http_code}' -X POST "$POLARIS/api/catalog/v1/$CAT/namespaces" \
    -H @/dev/fd/3 -H 'Content-Type: application/json' -d "{\"namespace\":[\"$ns\"],\"properties\":{}}" 3<<HEADER
Authorization: Bearer $ptok
HEADER
  )
  ok_or_exists "namespace $ns" "$code"
done
# --- persona principals (ADR-0006 s3, G1). Native principals, mapped one to one to the personas that need direct table access:
#   data_engineer -> the `pipeline` principal above (full catalog access, the engineering path for Spark, DuckDB, dbt);
#                    in the Polaris Console, the principal `data_engineer` below
#   data_scientist -> principal `data_scientist`, catalog role gold_reader (read on the gold namespace only): the denial demo
# analyst, regional_analyst and auditor get NO Polaris principal: they are served by Trino, where masks and filters apply.
# A direct load outside the grants is refused by Polaris (403), whatever Trino would have allowed.
DS="${DATA_SCIENTIST_PRINCIPAL:-data_scientist}"
code=$(api POST /principals "$(printf '{"principal":{"name":"%s"},"credentialRotationRequired":false}' "$DS")")
case "$code" in 2??) echo "principal $DS: created";; 409) echo "principal $DS: exists";; *) echo "principal $DS: HTTP $code" >&2; cat /tmp/resp >&2; exit 1;; esac
code=$(api POST /principals/$DS/reset "$(printf '{"clientId":"%s","clientSecret":"%s"}' "${POLARIS_DATA_SCIENTIST_CLIENT_ID:?}" "${POLARIS_DATA_SCIENTIST_CLIENT_SECRET:?}")")
case "$code" in 2??) echo "$DS credentials: set to supplied pair";; *) echo "reset $DS: HTTP $code" >&2; cat /tmp/resp >&2; exit 1;; esac
ok_or_exists "principal role data_scientist_role" "$(api POST /principal-roles '{"principalRole":{"name":"data_scientist_role"}}')"
ok_or_exists "assign data_scientist_role" "$(api PUT /principals/$DS/principal-roles '{"principalRole":{"name":"data_scientist_role"}}')"
ok_or_exists "catalog role gold_reader" "$(api POST /catalogs/$CAT/catalog-roles '{"catalogRole":{"name":"gold_reader"}}')"
for priv in NAMESPACE_LIST NAMESPACE_READ_PROPERTIES TABLE_LIST TABLE_READ_PROPERTIES TABLE_READ_DATA; do
  ok_or_exists "grant $priv on gold" "$(api PUT /catalogs/$CAT/catalog-roles/gold_reader/grants "$(printf '{"grant":{"type":"namespace","namespace":["gold"],"privilege":"%s"}}' "$priv")")"
done
ok_or_exists "bind gold_reader" "$(api PUT /principal-roles/data_scientist_role/catalog-roles/$CAT '{"catalogRole":{"name":"gold_reader"}}')"
# --- Polaris Console (ADR-0016): Polaris accepts a Keycloak token only for a principal of the user's name, with the roles
# the token names and this grants. data_engineer is the platform admin (service_admin); its client secret is never used.
code=$(api POST /principals '{"principal":{"name":"data_engineer"},"credentialRotationRequired":false}')
case "$code" in 2??) echo "principal data_engineer: created";; 409) echo "principal data_engineer: exists";; *) echo "principal data_engineer: HTTP $code" >&2; cat /tmp/resp >&2; exit 1;; esac
ok_or_exists "assign service_admin" "$(api PUT /principals/data_engineer/principal-roles '{"principalRole":{"name":"service_admin"}}')"
echo "catalog-init: done"

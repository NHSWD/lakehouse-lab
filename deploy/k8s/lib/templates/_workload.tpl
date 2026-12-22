{{/*
lib.workloads renders every entry of .Values.workloads. An entry (key = the service name):
  kind: Deployment | StatefulSet | Job           (default Deployment)
  image, command, args, env (list), envFrom (list), workingDir
  sidecars: [raw containers beside the main one, with the same default securityContext as initContainers]
  ports: {name: containerPort}                    published as a Service of the same name unless service: false
  resources: {requests: {memory}, limits: {memory}}   required
  readinessProbe, livenessProbe, startupProbe     raw Kubernetes probes
  volumeMounts, volumes, initContainers           raw Kubernetes lists
  persistence: [{name, mountPath, size, subPath}] PVCs (StatefulSet volumeClaimTemplates; Deployment: one PVC each)
  podSecurityContext, securityContext, serviceAccountName, replicas, strategy, backoffLimit, activeDeadlineSeconds
  restartPolicy                                  Job pods, default OnFailure
  Every pod runs as non-root with the RuntimeDefault seccomp profile and every container drops all capabilities and
  forbids privilege escalation; podSecurityContext.runAsUser is the image's UID, and a key set in podSecurityContext or
  securityContext wins over the default. tests/unit/test_k8s_security.py lists the exceptions.
  annotations                                     Job metadata annotations (the DB bootstrap Jobs are Helm pre-install hooks)
  serviceAliases: [names]                         extra same-namespace Services selecting the same pods
*/}}
{{- define "lib.workloads" -}}
{{- $root := . -}}
{{- range $name, $w := .Values.workloads }}
{{- if or (not (hasKey $w "enabled")) $w.enabled }}
{{- $ctx := dict "root" $root "name" $name "w" $w }}
{{- $kind := default "Deployment" $w.kind }}
{{- if eq $kind "Job" }}
---
{{ include "lib.job" $ctx }}
{{- else }}
---
{{ include "lib.deployment" $ctx }}
{{- end }}
{{- if and $w.ports (or (not (hasKey $w "service")) $w.service) }}
---
{{ include "lib.service" (dict "root" $root "name" $name "svc" $name "ports" $w.ports) }}
{{- range $alias := ($w.serviceAliases | default list) }}
---
{{ include "lib.service" (dict "root" $root "name" $name "svc" $alias "ports" $w.ports) }}
{{- end }}
{{- end }}
{{- end }}
{{- end }}
{{- end -}}

{{/* `dict "base" <default securityContext> "over" <the workload's>` as YAML, `over` winning. */}}
{{- define "lib.merged" -}}
{{- toYaml (mergeOverwrite (fromYaml .base) (deepCopy (default (dict) .over))) -}}
{{- end -}}

{{- define "lib.podSecurity" -}}
runAsNonRoot: true
seccompProfile: {type: RuntimeDefault}
{{- end -}}

{{- define "lib.containerSecurity" -}}
allowPrivilegeEscalation: false
capabilities: {drop: [ALL]}
{{- end -}}

{{- define "lib.podspec" -}}
{{- $w := .w -}}
{{- with $w.serviceAccountName }}
serviceAccountName: {{ . }}
{{- end }}
automountServiceAccountToken: false
enableServiceLinks: false
securityContext:
  {{- include "lib.merged" (dict "base" (include "lib.podSecurity" .) "over" $w.podSecurityContext) | nindent 2 }}
{{- if or $w.initContainers $w.waitFor }}
initContainers:
  {{- range $w.waitFor }}
  - name: {{ .name }}
    {{- if .pg }}
    image: {{ $.root.Values.waitImages.postgres | quote }}
    command: [sh, -c, "until pg_isready -h {{ .pg }} -U postgres; do sleep 2; done"]
    {{- else if .http }}
    image: {{ $.root.Values.waitImages.curl | quote }}
    command: [sh, -c, "until curl -sf {{ .http }} >/dev/null; do sleep 2; done"]
    {{- else if .tcp }}
    image: {{ $.root.Values.waitImages.curl | quote }}
    command: [sh, -c, "until nc -z {{ .tcp }} {{ .port }}; do sleep 2; done"]
    {{- else }}
    {{- fail (printf "%s: waitFor entry %s needs pg, http or tcp" $.name .name) }}
    {{- end }}
    resources:
      requests: {memory: 64Mi}
      limits: {memory: 64Mi}
    securityContext:
      {{- include "lib.merged" (dict "base" (include "lib.containerSecurity" $) "over" (dict "readOnlyRootFilesystem" true)) | nindent 6 }}
  {{- end }}
  {{- range $w.initContainers }}
  {{- $c := deepCopy . }}
  {{- $_ := set $c "securityContext" (include "lib.merged" (dict "base" (include "lib.containerSecurity" $) "over" .securityContext) | fromYaml) }}
  - {{- toYaml $c | nindent 4 }}
  {{- end }}
{{- end }}
containers:
  - name: {{ .name }}
    image: {{ required (printf "%s: image is required" .name) $w.image | quote }}
    imagePullPolicy: {{ default "IfNotPresent" $w.imagePullPolicy }}
    {{- with $w.command }}
    command:
      {{- toYaml . | nindent 6 }}
    {{- end }}
    {{- with $w.args }}
    args:
      {{- toYaml . | nindent 6 }}
    {{- end }}
    {{- with $w.workingDir }}
    workingDir: {{ . }}
    {{- end }}
    {{- with $w.env }}
    env:
      {{- toYaml . | nindent 6 }}
    {{- end }}
    {{- with $w.envFrom }}
    envFrom:
      {{- toYaml . | nindent 6 }}
    {{- end }}
    {{- if $w.ports }}
    ports:
      {{- range $pn, $pv := $w.ports }}
      - name: {{ $pn }}
        containerPort: {{ $pv }}
      {{- end }}
    {{- end }}
    resources:
      {{- include "lib.resources" $w.resources | nindent 6 }}
    {{- with $w.readinessProbe }}
    readinessProbe:
      {{- toYaml . | nindent 6 }}
    {{- end }}
    {{- with $w.livenessProbe }}
    livenessProbe:
      {{- toYaml . | nindent 6 }}
    {{- end }}
    {{- with $w.startupProbe }}
    startupProbe:
      {{- toYaml . | nindent 6 }}
    {{- end }}
    securityContext:
      {{- include "lib.merged" (dict "base" (include "lib.containerSecurity" .) "over" $w.securityContext) | nindent 6 }}
    {{- if or $w.volumeMounts $w.persistence }}
    volumeMounts:
      {{- with $w.volumeMounts }}
      {{- toYaml . | nindent 6 }}
      {{- end }}
      {{- range $w.persistence }}
      - name: {{ .name }}
        mountPath: {{ .mountPath }}
        {{- with .subPath }}
        subPath: {{ . }}
        {{- end }}
      {{- end }}
    {{- end }}
  {{- range $w.sidecars }}
  {{- $c := deepCopy . }}
  {{- $_ := set $c "securityContext" (include "lib.merged" (dict "base" (include "lib.containerSecurity" $) "over" .securityContext) | fromYaml) }}
  - {{- toYaml $c | nindent 4 }}
  {{- end }}
{{- end -}}

{{- define "lib.deployment" -}}
{{- $w := .w -}}
{{- $kind := default "Deployment" $w.kind -}}
apiVersion: apps/v1
kind: {{ $kind }}
metadata:
  name: {{ .name }}
  labels:
    {{- include "lib.labels" . | nindent 4 }}
spec:
  replicas: {{ default 1 $w.replicas }}
  {{- if eq $kind "StatefulSet" }}
  serviceName: {{ .name }}
  {{- end }}
  {{- if eq $kind "Deployment" }}
  strategy:
    {{- toYaml (default (dict "type" "Recreate") $w.strategy) | nindent 4 }}
  {{- end }}
  selector:
    matchLabels:
      {{- include "lib.selector" . | nindent 6 }}
  template:
    metadata:
      labels:
        {{- include "lib.labels" . | nindent 8 }}
    spec:
      {{- include "lib.podspec" . | nindent 6 }}
      {{- $pvcs := default list $w.persistence }}
      {{- if or $w.volumes (and $pvcs (eq $kind "Deployment")) }}
      volumes:
        {{- if eq $kind "Deployment" }}
        {{- range $pvcs }}
        - name: {{ .name }}
          persistentVolumeClaim:
            claimName: {{ $.name }}-{{ .name }}
        {{- end }}
        {{- end }}
        {{- with $w.volumes }}
        {{- toYaml . | nindent 8 }}
        {{- end }}
      {{- end }}
  {{- if and $pvcs (eq $kind "StatefulSet") }}
  volumeClaimTemplates:
    {{- range $pvcs }}
    - metadata:
        name: {{ .name }}
      spec:
        accessModes: [ReadWriteOnce]
        resources:
          requests:
            storage: {{ .size }}
    {{- end }}
  {{- end }}
{{- if and $w.persistence (eq $kind "Deployment") }}
{{- range $w.persistence }}
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: {{ $.name }}-{{ .name }}
  labels:
    {{- include "lib.labels" $ | nindent 4 }}
spec:
  accessModes: [ReadWriteOnce]
  resources:
    requests:
      storage: {{ .size }}
{{- end }}
{{- end }}
{{- end -}}

{{- define "lib.job" -}}
{{- $w := .w -}}
apiVersion: batch/v1
kind: Job
metadata:
  name: {{ .name }}
  labels:
    {{- include "lib.labels" . | nindent 4 }}
  {{- with $w.annotations }}
  annotations:
    {{- toYaml . | nindent 4 }}
  {{- end }}
spec:
  backoffLimit: {{ default 6 $w.backoffLimit }}
  {{- with $w.activeDeadlineSeconds }}
  activeDeadlineSeconds: {{ . }}
  {{- end }}
  template:
    metadata:
      labels:
        {{- include "lib.labels" . | nindent 8 }}
    spec:
      restartPolicy: {{ default "OnFailure" $w.restartPolicy }}
      {{- include "lib.podspec" . | nindent 6 }}
      {{- with $w.volumes }}
      volumes:
        {{- toYaml . | nindent 8 }}
      {{- end }}
{{- end -}}

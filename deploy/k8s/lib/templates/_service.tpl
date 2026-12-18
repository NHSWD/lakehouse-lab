{{/* A ClusterIP Service `svc` selecting the pods of workload `name`. Aliases are the same with another `svc`. */}}
{{- define "lib.service" -}}
apiVersion: v1
kind: Service
metadata:
  name: {{ .svc }}
  labels:
    {{- include "lib.labels" . | nindent 4 }}
spec:
  selector:
    {{- include "lib.selector" . | nindent 4 }}
  ports:
    {{- range $pn, $pv := .ports }}
    - name: {{ $pn }}
      port: {{ $pv }}
      targetPort: {{ $pn }}
    {{- end }}
{{- end -}}


{{/* .Values.aliases = {name: {selector: {labels}, ports: {portname: {port, targetPort}}}}: Services that keep a Compose name for a
chart pod (ADR-0010 s4). */}}
{{- define "lib.aliases" -}}
{{- range $name, $a := .Values.aliases }}
---
apiVersion: v1
kind: Service
metadata:
  name: {{ $name }}
  labels:
    app.kubernetes.io/part-of: lab
    lakehouse/alias: same-namespace
spec:
  selector:
    {{- toYaml $a.selector | nindent 4 }}
  ports:
    {{- range $pn, $pv := $a.ports }}
    - name: {{ $pn }}
      port: {{ $pv.port }}
      targetPort: {{ default $pv.port $pv.targetPort }}
    {{- end }}
{{- end }}
{{- end -}}

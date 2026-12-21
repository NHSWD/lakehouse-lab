{{/* Labels every own object carries. `name` is the workload (= service) name. */}}
{{- define "lib.labels" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/part-of: lab
app.kubernetes.io/managed-by: {{ .root.Release.Service }}
{{- end -}}

{{- define "lib.selector" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
{{- end -}}

{{/* resources: memory only (the budget is memory, ADR-0002); `limits` is the service's memory cap. */}}
{{- define "lib.resources" -}}
requests:
  memory: {{ required "resources.requests.memory is required" .requests.memory }}
limits:
  memory: {{ required "resources.limits.memory is required" .limits.memory }}
{{- end -}}

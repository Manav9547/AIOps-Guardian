{{/* Common labels on every object of this release. */}}
{{- define "booking.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: aiops-guardian
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/* Selector labels for the API pods (must never change between releases). */}}
{{- define "booking.apiSelector" -}}
app.kubernetes.io/name: booking-api
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/* Selector labels for the Postgres pod. */}}
{{- define "booking.pgSelector" -}}
app.kubernetes.io/name: booking-postgres
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/* Name of the Secret holding the DB password and admin token. */}}
{{- define "booking.secretName" -}}booking-secrets{{- end }}

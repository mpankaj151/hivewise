{{/*
The chart's name. Object names are fixed (hivewise-server, hivewise-config, hivewise), not
derived from the release name: one install per namespace is the supported shape.
*/}}
{{- define "hivewise.name" -}}
hivewise
{{- end -}}

{{/*
The selector labels of one component. Takes (dict "root" $ "component" "server"); an empty
component leaves the component label out, for an object every component shares.
*/}}
{{- define "hivewise.selectorLabels" -}}
app.kubernetes.io/name: {{ include "hivewise.name" .root }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
{{- with .component }}
app.kubernetes.io/component: {{ . }}
{{- end }}
{{- end -}}

{{/*
Every label of one component's objects: its selector labels, then the chart's. Takes what
hivewise.selectorLabels takes.
*/}}
{{- define "hivewise.labels" -}}
{{ include "hivewise.selectorLabels" . }}
app.kubernetes.io/version: {{ .root.Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .root.Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .root.Chart.Name .root.Chart.Version | replace "+" "_" }}
{{- end -}}

{{/*
The image reference: repository@digest when a digest is set, else repository:tag.
*/}}
{{- define "hivewise.image" -}}
{{- $image := .Values.image -}}
{{- if $image.digest -}}
{{ $image.repository }}@{{ $image.digest }}
{{- else if $image.tag -}}
{{ $image.repository }}:{{ $image.tag }}
{{- else -}}
{{ fail "image needs a tag or a digest" }}
{{- end -}}
{{- end -}}

{{/*
The pod's security context: the image's non-root user (uid and gid 10001).
*/}}
{{- define "hivewise.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
fsGroup: 10001
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{/*
Each container's security context: a read-only root, no privilege escalation, no capability.
*/}}
{{- define "hivewise.containerSecurityContext" -}}
readOnlyRootFilesystem: true
allowPrivilegeEscalation: false
capabilities:
  drop:
    - ALL
{{- end -}}

{{/*
The secretKeys entry that names each variable's key in existingSecret.
*/}}
{{- define "hivewise.secretKeyOf" -}}
{{- $keys := dict
  "HIVEWISE_PG_DSN" "pgDsn"
  "HIVEWISE_SESSION_SECRET" "sessionSecret"
  "HIVEWISE_OIDC_CLIENT_SECRET" "oidcClientSecret"
  "HIVEWISE_SLACK_BOT_TOKEN" "slackBotToken"
  "HIVEWISE_SLACK_SIGNING_SECRET" "slackSigningSecret"
  "HIVEWISE_SMTP_PASSWORD" "smtpPassword"
  "HIVEWISE_MODEL_API_KEY" "modelApiKey"
  "HIVEWISE_EMBED_API_KEY" "embedApiKey" -}}
{{- required "hivewise.env names a variable the chart does not know" (get $keys .) -}}
{{- end -}}

{{/*
A container's env: each variable a component gets, read from existingSecret by the key its
secretKeys entry names, and left out when that entry is empty. Takes
(dict "root" $ "names" (list "HIVEWISE_PG_DSN" ...)). Never envFrom: that would hand the pod
every key of the Secret.
*/}}
{{- define "hivewise.env" -}}
{{- $root := .root -}}
{{- $env := list -}}
{{- range .names -}}
{{- $key := get $root.Values.secretKeys (include "hivewise.secretKeyOf" .) -}}
{{- if $key -}}
{{- $ref := dict "name" $root.Values.existingSecret "key" $key -}}
{{- $env = append $env (dict "name" . "valueFrom" (dict "secretKeyRef" $ref)) -}}
{{- end -}}
{{- end -}}
{{- toYaml $env -}}
{{- end -}}

{{/*
The ConfigMap's data: kb.toml, and owners.toml when it is set. The Deployments' checksum/config
annotation is its SHA-256, so a config change restarts the pods.
*/}}
{{- define "hivewise.configData" -}}
kb.toml: {{ .Values.config.kbToml | toJson }}
{{- with .Values.config.ownersToml }}
owners.toml: {{ . | toJson }}
{{- end }}
{{- end -}}

{{/*
The checks whose failure must never print the value: Helm's schema errors for pattern and
format print it, and a value pasted here may be a credential. Each message names a key only.
*/}}
{{- define "hivewise.validate" -}}
{{- $kbToml := .Values.config.kbToml -}}
{{- if or (regexMatch `://[^/\s:@]*:[^/\s@]+@` $kbToml) (regexMatch `(?i)password\s*=` $kbToml) -}}
{{- fail "config.kbToml holds a password; kb.toml names variables, never values" -}}
{{- end -}}
{{- range $name, $key := .Values.secretKeys -}}
{{- if and $key (or (not (regexMatch `^[A-Za-z_][A-Za-z0-9_]*$` $key)) (gt (len $key) 40)) -}}
{{- fail (printf "secretKeys.%s must be a name, never a value" $name) -}}
{{- end -}}
{{- end -}}
{{- if not (regexMatch `^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$` .Values.existingSecret) -}}
{{- fail "existingSecret must be a name, never a value" -}}
{{- end -}}
{{- end -}}

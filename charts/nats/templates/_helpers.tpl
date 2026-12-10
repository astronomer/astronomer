{{/*
Expand the name of the chart.
*/}}
{{- define "nats.name" -}}
{{ .Release.Name | trunc 63 | trimSuffix "-" -}}-{{ .Chart.Name }}
{{- end -}}

{{/*
Return the proper NATS image name
*/}}
{{- define "nats.clusterAdvertise" -}}
{{- printf "$(POD_NAME).%s.$(POD_NAMESPACE).svc" (include "nats.name" . ) }}
{{- end }}

{{/*
Return the NATS cluster routes.
*/}}
{{- define "nats.clusterRoutes" -}}
{{- $name := printf "%s-%s" (.Release.Name | trunc 63 | trimSuffix "-") .Chart.Name -}}
{{- range $i, $e := until (.Values.global.nats.replicas | int) -}}
{{- printf "nats://%s-%d.%s.%s.svc:6222," $name $i $name $.Release.Namespace -}}
{{- end -}}
{{- end }}

{{ define "nats-exporter.image" -}}
{{- include "astronomer.image" (dict "global" .Values.global "image" .Values.images.exporter "name" "ap-nats-exporter") -}}
{{- end }}

{{ define "nats.image" -}}
{{- include "astronomer.image" (dict "global" .Values.global "image" .Values.images.nats "name" "ap-nats-server") -}}
{{- end }}

{{ define "nats.init.image" -}}
{{- include "astronomer.image" (dict "global" .Values.global "image" .Values.images.init "name" "ap-base") -}}
{{- end }}

{{ define "dbBootstrapper.image" -}}
{{- include "astronomer.image" (dict "global" .Values.global "image" .Values.images.dbBootstrapper "name" "ap-db-bootstrapper") -}}
{{- end }}

{{/*
Return the proper Docker Image Registry Secret Names
*/}}
{{- define "nats.imagePullSecrets" -}}
{{- if and .Values.global.privateRegistry.enabled .Values.global.privateRegistry.secretName }}
imagePullSecrets:
  - name: {{ .Values.global.privateRegistry.secretName }}
{{- end -}}
{{- end -}}

{{ define "nats.jestreamTLSSecret" -}}
{{ default (printf "%s-jetStream-tls-certificate" .Release.Name)}}
{{- end }}

{{ define "nats.serviceAccountName" -}}
{{- if and .Values.nats.serviceAccount.create .Values.global.rbac.enabled -}}
{{ default (printf "%s" (include "nats.name" . )) .Values.nats.serviceAccount.name }}
{{- else -}}
{{ default "default" .Values.nats.serviceAccount.name }}
{{- end }}
{{- end }}

{{ define "jetStream.serviceAccountName" -}}
{{- if and .Values.nats.jetStream.serviceAccount.create .Values.global.rbac.enabled -}}
{{ default (printf "%s-jetstream-sa" .Release.Name) .Values.nats.jetStream.serviceAccount.name }}
{{- else -}}
{{ default "default" .Values.nats.jetStream.serviceAccount.name }}
{{- end }}
{{- end }}

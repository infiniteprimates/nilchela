{{/*
TOML value rendering for the mise.toml ConfigMap.

The chart does not own mise's file format, so it does not enumerate the entries
mise accepts. It renders the shapes TOML and mise's tool grammar are built from,
recursively:

    string  -> "quoted"
    bool    -> true / false
    number  -> as written
    list    -> [ <value>, ... ]
    table   -> { key = <value>, ... }   (inline, so nesting needs no ordering)

A tool entry is then just one of those: a version string, a list of versions, a
table of tool options, or a list of those — mise reads an array element by
element, each with its own `version` and its own options (jdx/mise#6254,
`mise_toml.rs`). Inline tables nest to any depth, so `platforms`, `install_env`
and an array of components render without a branch of their own — the reason
this recurses rather than matching shapes case by case.

Rendered inline, every entry is one line, and no sub-table can be emitted after
the table that holds it: a `[tools.rust.platforms."macos-arm64"]` header is only
legal after every plain key of `[tools.rust]`, which is an ordering rule the
templates would have to maintain. Inline tables have no such rule.

Values are validated by tests, never by the renderer: `chart_contract.py` parses
the rendered document with tomllib and asserts its structure, so a change that
stops producing valid TOML fails the build rather than the pod.
*/}}

{{/*
A TOML key: bare when the key is legal bare, quoted otherwise. A mise
backend-qualified name (`pipx:trash-cli`, `cargo:resvg`) carries a colon, which
is not legal in a bare key — rendered unquoted, the whole document stops
parsing and `mise install` fails before the pod starts.
*/}}
{{- define "nilchela.tomlKey" -}}
{{- if regexMatch "^[A-Za-z0-9_-]+$" . }}{{ . }}{{ else }}{{ . | quote }}{{ end -}}
{{- end -}}

{{/*
A TOML value, by kind. Keys of a table are sorted so the render is stable: a
`helm template` diff should show a values change, not a map iteration order.
*/}}
{{- define "nilchela.tomlValue" -}}
{{- if kindIs "map" . -}}
{ {{- range $i, $k := (keys . | sortAlpha) }}{{ if $i }}, {{ end }}{{ include "nilchela.tomlKey" $k }} = {{ include "nilchela.tomlValue" (index $ $k) }}{{ end -}} }
{{- else if kindIs "slice" . -}}
[ {{- range $i, $v := . }}{{ if $i }}, {{ end }}{{ include "nilchela.tomlValue" $v }}{{ end -}} ]
{{- else if kindIs "string" . -}}
{{ . | quote }}
{{- else if kindIs "invalid" . -}}
{{ fail "mise.toml: a null value has no TOML form — remove the key or give it a value" }}
{{- else -}}
{{ . }}
{{- end -}}
{{- end -}}

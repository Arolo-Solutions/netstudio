package configs

import (
	"bytes"
	"testing"
	"text/template"

	"github.com/hellt/envsubst"
)

// substitute is containerlab's utils.SubstituteEnvsAndTemplate (v0.81.1, utils/template.go),
// the step every startup-config goes through: envsubst with the same options, then Go
// text/template. That package only builds on Linux; its two calls are copied here so that the
// test runs on macOS too.
func substitute(b []byte, data any) (string, error) {
	b, err := envsubst.BytesRestrictedNoReplace(b, false, false, true, true)
	if err != nil {
		return "", err
	}
	t, err := template.New("template").Parse(string(b))
	if err != nil {
		return "", err
	}
	var buf bytes.Buffer
	if err := t.Execute(&buf, data); err != nil {
		return "", err
	}
	return buf.String(), nil
}

// TestStartupEscapeRoundTrip runs the files NetStudio writes as configs/<node>.cfg for a saved
// version (escape_startup_text in apps/labs/services/configs.py, same cases as its
// EscapeStartupTests) through containerlab's envsubst and text/template step: each one comes
// back as the saved text.
func TestStartupEscapeRoundTrip(t *testing.T) {
	t.Setenv("HOME", "/root")
	t.Setenv("A", "set")
	cases := map[string][2]string{
		"plain":         {"hostname spine1\ninterface e1-1\n", "hostname spine1\ninterface e1-1\n"},
		"env":           {"description ${HOME}", "description $${HOME}"},
		"bare variable": {"$HOME and $1", "$$HOME and $$1"},
		"double dollar": {"cost $$", "cost $$$$"},
		"lone dollar":   {"ends with $", "ends with $$"},
		"action":        {"{{ .X }}", `{{"{{"}} .X }}`},
		"four braces":   {"{{{{", `{{"{{"}}{{"{{"}}`},
		"three braces":  {"{{{ }}}", `{{"{{"}}{ }}}`},
		"closing only":  {"a }} b", "a }} b"},
		"both":          {`x ${A:-b} {{x}} "q"`, `x $${A:-b} {{"{{"}}x}} "q"`},
	}
	for name, c := range cases {
		saved, written := c[0], c[1]
		t.Run(name, func(t *testing.T) {
			out, err := substitute([]byte(written), struct{ X string }{"x"})
			if err != nil {
				t.Fatalf("containerlab refused %q: %v", written, err)
			}
			if out != saved {
				t.Fatalf("written %q: containerlab gives %q, saved %q", written, out, saved)
			}
		})
	}
	// SR Linux substitutes a JSON file twice (containerlab nodes/srl/srl.go): escaped twice
	// (EscapeStartupTests.test_twice), it comes back after two passes.
	saved := `{"description": "o4 ${HOME} {{x}}"}`
	written := `{"description": "o4 $$$${HOME} {{"{{"}}"{{"{{"}}"}}x}}"}`
	once, err := substitute([]byte(written), nil)
	if err != nil {
		t.Fatalf("first pass: %v", err)
	}
	twice, err := substitute([]byte(once), nil)
	if err != nil || twice != saved {
		t.Fatalf("two passes: got %q, %v", twice, err)
	}
	// Unescaped, the probe text changes: the reason for the escape.
	out, err := substitute([]byte("p ${HOME} {{ .X }}"), struct{ X string }{"x"})
	if err != nil || out != "p /root x" {
		t.Fatalf("unescaped: got %q, %v", out, err)
	}
}

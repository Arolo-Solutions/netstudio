// Package install holds the tests of the install script daemon.sh: they run the script, or
// some of its functions, with sh. The server serves the script with its own values in place
// of the __NETSTUDIO_*__ placeholders; the tests fill them in the same way.
package install

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"math/big"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// script returns daemon.sh with the server address filled in, written to a temporary file.
func script(t *testing.T, serverURL string) string {
	t.Helper()
	source, err := os.ReadFile("daemon.sh")
	if err != nil {
		t.Fatal(err)
	}
	text := string(source)
	for placeholder, value := range map[string]string{
		"__NETSTUDIO_URL__": serverURL, "__NETSTUDIO_VERSION__": "0.1.0", "__MIN_DOCKER_VERSION__": "28",
	} {
		text = strings.Replace(text, "="+placeholder+"\n", "="+value+"\n", 1)
	}
	path := filepath.Join(t.TempDir(), "daemon.sh")
	if err := os.WriteFile(path, []byte(text), 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

// function returns the shell function name of daemon.sh, from its line to its closing brace.
func function(t *testing.T, name string) string {
	t.Helper()
	source, err := os.ReadFile("daemon.sh")
	if err != nil {
		t.Fatal(err)
	}
	text := string(source)
	start := strings.Index(text, "\n"+name+"() {")
	if start < 0 {
		t.Fatalf("no function %s in daemon.sh", name)
	}
	end := strings.Index(text[start:], "\n}\n")
	return text[start : start+end+3]
}

func run(t *testing.T, env []string, args ...string) (int, string, string) {
	t.Helper()
	cmd := exec.Command("sh", args...)
	cmd.Env = append(os.Environ(), env...)
	var stdout, stderr strings.Builder
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	err := cmd.Run()
	code := 0
	if exit, ok := err.(*exec.ExitError); ok {
		code = exit.ExitCode()
	} else if err != nil {
		t.Fatal(err)
	}
	return code, stdout.String(), stderr.String()
}

func certPEM(t *testing.T) []byte {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "Test Local Authority"},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(time.Hour),
		IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign,
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	return pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
}

func file(t *testing.T, content []byte) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "ca.crt")
	if err := os.WriteFile(path, content, 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

// The --ca-cert checks run before anything changes on the host (before the root check).
func TestCACertRefused(t *testing.T) {
	https := script(t, "https://10.0.0.5")
	good := file(t, certPEM(t))
	key := pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: []byte{1}})
	for _, tc := range []struct {
		name string
		args []string
		want string
	}{
		{"with --insecure-http", []string{https, "--token", "x", "--ca-cert", good, "--insecure-http"}, "or --insecure-http, not both"},
		{"no value", []string{https, "--token", "x", "--ca-cert"}, "--ca-cert needs a file"},
		{"empty value", []string{https, "--upgrade", "--ca-cert="}, "--ca-cert needs a file"},
		{"missing file", []string{https, "--token", "x", "--ca-cert", "/nonexistent/ca.crt"}, "no such file"},
		{"a folder", []string{https, "--token", "x", "--ca-cert", t.TempDir()}, "no such file"},
		{"not a certificate", []string{https, "--token", "x", "--ca-cert", file(t, []byte("hello\n"))}, "holds no PEM certificate"},
		{"a private key", []string{https, "--token", "x", "--ca-cert", file(t, append(certPEM(t), key...))}, "holds a private key"},
		{"http server", []string{script(t, "http://10.0.0.5"), "--token", "x", "--insecure-http", "--ca-cert=" + good}, "not both"},
		{"http server, no flag", []string{script(t, "http://10.0.0.5"), "--token", "x", "--ca-cert", good}, "is for a NetStudio in https://"},
	} {
		code, _, stderr := run(t, nil, tc.args...)
		if code != 1 || !strings.Contains(stderr, tc.want) {
			t.Errorf("%s: exit %d, stderr %q, want %q", tc.name, code, stderr, tc.want)
		}
	}
}

// A good certificate passes the checks: the script goes on to the prerequisites.
func TestCACertAccepted(t *testing.T) {
	https := script(t, "https://10.0.0.5")
	for _, args := range [][]string{
		{https, "--token", "x", "--ca-cert", file(t, certPEM(t))},
		{https, "--upgrade", "--ca-cert=" + file(t, append([]byte("subject=CN = x\n"), certPEM(t)...))},
	} {
		code, _, stderr := run(t, nil, args...)
		if code == 0 || strings.Contains(stderr, "--ca-cert") || strings.Contains(stderr, "unknown option") {
			t.Errorf("%v: exit %d, stderr %q", args[1:], code, stderr)
		}
	}
}

func TestConfigCAFile(t *testing.T) {
	fn := function(t, "config_ca_file")
	for content, want := range map[string]string{
		"server_url: https://x\nca_file: /etc/netstudio-daemon/ca.pem\n":       "/etc/netstudio-daemon/ca.pem",
		"server_url: https://x\nca_file: \"/srv/my ca.pem\"  \ndata_dir: /d\n": "/srv/my ca.pem",
		"server_url: https://x\ndata_dir: /d\n":                                "",
	} {
		conf := filepath.Join(t.TempDir(), "config.yaml")
		if err := os.WriteFile(conf, []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
		code, stdout, stderr := run(t, nil, "-c", fn+"\nconfig_ca_file \"$1\"", "sh", conf)
		if code != 0 || strings.TrimSpace(stdout) != want {
			t.Errorf("%q: exit %d, %q (%s), want %q", content, code, stdout, stderr, want)
		}
	}
	code, stdout, _ := run(t, nil, "-c", fn+"\nconfig_ca_file /nonexistent/config.yaml")
	if code != 0 || stdout != "" {
		t.Errorf("no config: exit %d, %q", code, stdout)
	}
}

// fetch passes the CA certificate to curl when there is one, and only then.
func TestFetch(t *testing.T) {
	bin := t.TempDir()
	fake := "#!/bin/sh\necho \"curl $*\"\n"
	if err := os.WriteFile(filepath.Join(bin, "curl"), []byte(fake), 0o755); err != nil {
		t.Fatal(err)
	}
	path := []string{"PATH=" + bin + string(os.PathListSeparator) + os.Getenv("PATH")}
	fn := function(t, "fetch")
	_, stdout, _ := run(t, path, "-c", fn+"\ncurl_ca=/tmp/x/ca.pem\nfetch -fsSL -o out https://s/install/a")
	if strings.TrimSpace(stdout) != "curl --cacert /tmp/x/ca.pem -fsSL -o out https://s/install/a" {
		t.Errorf("with a CA: %q", stdout)
	}
	_, stdout, _ = run(t, path, "-c", fn+"\ncurl_ca=\nfetch -fsSL -o out https://s/install/a")
	if strings.TrimSpace(stdout) != "curl -fsSL -o out https://s/install/a" {
		t.Errorf("without a CA: %q", stdout)
	}
}

// Every download from NetStudio goes through fetch, so that it trusts the CA certificate.
func TestServerDownloadsUseFetch(t *testing.T) {
	source, err := os.ReadFile("daemon.sh")
	if err != nil {
		t.Fatal(err)
	}
	downloads := 0
	for _, line := range strings.Split(string(source), "\n") {
		code := strings.TrimSpace(line)
		if strings.HasPrefix(code, "#") || !strings.Contains(code, "$SERVER_URL/") {
			continue
		}
		if strings.Contains(code, "curl ") {
			t.Errorf("a server call without the CA certificate: %s", code)
		}
		if strings.HasPrefix(code, "fetch ") {
			downloads++
		}
	}
	if downloads != 3 {
		t.Errorf("%d downloads through fetch, want 3 (binary, checksum, unit)", downloads)
	}
}

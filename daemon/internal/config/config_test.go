package config

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"errors"
	"math/big"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func write(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestLoad(t *testing.T) {
	cfg, err := Load(write(t, "server_url: https://netstudio.example.net/\n"))
	if err != nil || cfg.ServerURL != "https://netstudio.example.net" || cfg.Insecure() {
		t.Fatalf("config %+v, %v", cfg, err)
	}
	cfg, err = Load(write(t, "server_url: http://100.64.0.1:8004\n"))
	if err != nil || !cfg.Insecure() || cfg.DataDir != DefaultDataDir {
		t.Fatalf("config %+v, %v", cfg, err)
	}
	cfg, err = Load(write(t, "server_url: https://x.example\ndata_dir: /srv/daemon\n"))
	if err != nil || cfg.DataDir != "/srv/daemon" {
		t.Fatalf("config %+v, %v", cfg, err)
	}
}

func TestLoadErrors(t *testing.T) {
	for content, want := range map[string]string{
		"":                          "server_url is missing",
		"server_url: ftp://x\n":     "not an http(s) address",
		"server_url: https://\n":    "not an http(s) address",
		"server: https://x\n":       "field server not found",
		"server_url: [https://x]\n": "cannot unmarshal",
	} {
		if _, err := Load(write(t, content)); err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%q: error %v, want %q", content, err, want)
		}
	}
	if _, err := Load(filepath.Join(t.TempDir(), "none.yaml")); err == nil {
		t.Error("no error for a missing file")
	}
}

func TestCredentialsRoundTrip(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "state")
	if _, err := LoadCredentials(dir); !errors.Is(err, ErrNotEnrolled) {
		t.Fatalf("before enroll: %v", err)
	}
	cred := Credentials{
		DaemonID: 7, Secret: "s3cret", HostID: 7, HostName: "lab-1", HeartbeatInterval: 15,
		EnrolledAt: time.Date(2026, 10, 22, 8, 0, 0, 0, time.UTC),
	}
	if err := SaveCredentials(dir, cred); err != nil {
		t.Fatal(err)
	}
	got, err := LoadCredentials(dir)
	if err != nil || got != cred {
		t.Fatalf("credential %+v, %v", got, err)
	}
	info, err := os.Stat(CredentialsPath(dir))
	if err != nil || info.Mode().Perm() != 0o600 {
		t.Fatalf("mode %v, %v", info.Mode(), err)
	}
	if dirInfo, _ := os.Stat(dir); dirInfo.Mode().Perm() != 0o700 {
		t.Errorf("state folder mode %v", dirInfo.Mode())
	}
	entries, _ := os.ReadDir(dir)
	if len(entries) != 1 {
		t.Errorf("state folder holds %d files, want only the credential", len(entries))
	}
}

func TestLoadCredentialsRejectsBadFile(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(CredentialsPath(dir), []byte(`{"daemon_id": 0}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadCredentials(dir); err == nil {
		t.Fatal("no error for a credential without id")
	}
}

// TestLoadCredentialsOfTheAgent: a credential written before the rename keeps working; the
// id is under "agent_id" there.
func TestLoadCredentialsOfTheAgent(t *testing.T) {
	dir := t.TempDir()
	old := `{"agent_id": 7, "secret": "s3cret", "host_id": 7, "host_name": "lab-1", "heartbeat_interval": 15}`
	if err := os.WriteFile(CredentialsPath(dir), []byte(old), 0o600); err != nil {
		t.Fatal(err)
	}
	got, err := LoadCredentials(dir)
	if err != nil || got.DaemonID != 7 || got.Secret != "s3cret" || got.HostName != "lab-1" {
		t.Fatalf("credential %+v, %v", got, err)
	}
	// daemon_id wins over agent_id when both are there.
	both := `{"daemon_id": 8, "agent_id": 7, "secret": "s"}`
	if err := os.WriteFile(CredentialsPath(dir), []byte(both), 0o600); err != nil {
		t.Fatal(err)
	}
	if got, err := LoadCredentials(dir); err != nil || got.DaemonID != 8 {
		t.Fatalf("credential %+v, %v", got, err)
	}
}

// testCert returns a self-signed CA certificate in PEM.
func testCert(t *testing.T) []byte {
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

func writeFile(t *testing.T, name string, content []byte) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), name)
	if err := os.WriteFile(path, content, 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestLoadCAFile(t *testing.T) {
	cfg, err := Load(write(t, "server_url: https://x.example\n"))
	if err != nil || cfg.CAFile != "" || cfg.HTTPClient() != nil {
		t.Fatalf("without ca_file: %+v, %v", cfg, err)
	}
	// Two certificates, with the text openssl prints before each block.
	bundle := append([]byte("subject=CN = one\n"), testCert(t)...)
	bundle = append(bundle, testCert(t)...)
	ca := writeFile(t, "ca.pem", bundle)
	cfg, err = Load(write(t, "server_url: https://x.example\nca_file: "+ca+"\n"))
	if err != nil || cfg.CAFile != ca {
		t.Fatalf("with ca_file: %+v, %v", cfg, err)
	}
	client := cfg.HTTPClient()
	if client == nil {
		t.Fatal("no HTTP client for a ca_file")
	}
	tlsConfig := client.Transport.(*http.Transport).TLSClientConfig
	if tlsConfig == nil || tlsConfig.RootCAs == nil || tlsConfig.InsecureSkipVerify {
		t.Fatalf("TLS config %+v", tlsConfig)
	}
}

func TestLoadCAFileErrors(t *testing.T) {
	cert := testCert(t)
	dir := t.TempDir()
	cases := map[string]string{
		"relative/ca.pem":                        "not an absolute path",
		filepath.Join(dir, "none"):               "no such file",
		dir:                                      "not a regular file",
		writeFile(t, "e.pem", nil):               "holds no certificate",
		writeFile(t, "t.pem", []byte("hello\n")): "not a PEM file",
		writeFile(t, "k.pem", append(cert, pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: []byte{1}})...)): "holds a PRIVATE KEY block",
		writeFile(t, "b.pem", pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: []byte("junk")})):             "certificate 1",
	}
	for ca, want := range cases {
		_, err := Load(write(t, "server_url: https://x.example\nca_file: "+ca+"\n"))
		if err == nil || !strings.Contains(err.Error(), "ca_file") || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: error %v, want %q", ca, err, want)
		}
	}
	ca := writeFile(t, "ca.pem", cert)
	if _, err := Load(write(t, "server_url: http://x.example\nca_file: "+ca+"\n")); err == nil ||
		!strings.Contains(err.Error(), "not https") {
		t.Errorf("ca_file with http://: error %v", err)
	}
}

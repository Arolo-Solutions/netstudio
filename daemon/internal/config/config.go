// Package config reads the daemon configuration file and keeps its credential.
//
// config.yaml is written by the install script; credentials is written by enroll, in the
// state folder, readable by root only.
package config

import (
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"

	"gopkg.in/yaml.v3"
)

// Default paths of a host installation.
const (
	DefaultConfigPath = "/etc/netstudio-daemon/config.yaml"
	DefaultStateDir   = "/etc/netstudio-daemon/"
	// DefaultDataDir holds the daemon's working files: image downloads, lab folders.
	DefaultDataDir = "/var/lib/netstudio-daemon"
	// CredentialsFile is the name of the credential file in the state folder.
	CredentialsFile = "credentials"
)

// Config is config.yaml.
type Config struct {
	// ServerURL is the NetStudio address, https:// (http:// only for development).
	ServerURL string `yaml:"server_url"`
	// DataDir holds the daemon's working files (default DefaultDataDir).
	DataDir string `yaml:"data_dir"`
	// CAFile is a PEM file of CA certificates trusted for the server on top of the system
	// roots: a server with a certificate of a private authority (Caddy's internal one when
	// NetStudio has no public DNS name). Optional, absolute path.
	CAFile string `yaml:"ca_file"`

	// roots are the system roots plus the certificates of CAFile, nil without CAFile.
	roots *x509.CertPool
}

// HTTPClient returns the client for the server calls when CAFile is set, nil otherwise (the
// API client then uses its default, the system roots only).
func (c Config) HTTPClient() *http.Client {
	if c.roots == nil {
		return nil
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.TLSClientConfig = &tls.Config{RootCAs: c.roots, MinVersion: tls.VersionTLS12}
	return &http.Client{Transport: transport}
}

// Insecure reports whether the server is reached in plain HTTP.
func (c Config) Insecure() bool {
	return strings.HasPrefix(c.ServerURL, "http://")
}

// Load reads and checks the configuration file at path.
func Load(path string) (Config, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return Config{}, fmt.Errorf("read the configuration: %w", err)
	}
	var cfg Config
	dec := yaml.NewDecoder(strings.NewReader(string(data)))
	dec.KnownFields(true)
	// An empty file decodes to io.EOF: the check below then names the missing server_url.
	if err := dec.Decode(&cfg); err != nil && !errors.Is(err, io.EOF) {
		return Config{}, fmt.Errorf("%s: %w", path, err)
	}
	cfg.ServerURL = strings.TrimRight(strings.TrimSpace(cfg.ServerURL), "/")
	if cfg.DataDir = strings.TrimSpace(cfg.DataDir); cfg.DataDir == "" {
		cfg.DataDir = DefaultDataDir
	}
	cfg.CAFile = strings.TrimSpace(cfg.CAFile)
	if err := cfg.check(); err != nil {
		return Config{}, fmt.Errorf("%s: %w", path, err)
	}
	if cfg.CAFile != "" {
		// A file that cannot be used stops the start: falling back to the system roots
		// would only fail later, on every call, with a less clear error.
		if cfg.roots, err = loadRoots(cfg.CAFile); err != nil {
			return Config{}, fmt.Errorf("%s: ca_file: %w", path, err)
		}
	}
	return cfg, nil
}

// maxCAFile bounds the CA file: a bundle of a few certificates is a few kB.
const maxCAFile = 1 << 20

// loadRoots returns the system roots plus every certificate of the PEM file at path. The file
// must hold at least one certificate and nothing else (a private key copied by mistake is
// refused rather than ignored).
func loadRoots(path string) (*x509.CertPool, error) {
	if !filepath.IsAbs(path) {
		return nil, fmt.Errorf("%q is not an absolute path", path)
	}
	// Stat first: opening a FIFO would block the start.
	info, err := os.Stat(path)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, fmt.Errorf("%s is not a regular file", path)
	}
	if info.Size() > maxCAFile {
		return nil, fmt.Errorf("%s is over %d bytes: not a CA certificate file", path, maxCAFile)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var certs []*x509.Certificate
	for rest := data; ; {
		var block *pem.Block
		block, rest = pem.Decode(rest)
		if block == nil {
			if len(strings.TrimSpace(string(rest))) > 0 && len(certs) == 0 {
				return nil, fmt.Errorf("%s is not a PEM file", path)
			}
			break
		}
		if block.Type != "CERTIFICATE" {
			return nil, fmt.Errorf("%s holds a %s block: only CERTIFICATE blocks are allowed", path, block.Type)
		}
		cert, err := x509.ParseCertificate(block.Bytes)
		if err != nil {
			return nil, fmt.Errorf("%s: certificate %d: %w", path, len(certs)+1, err)
		}
		certs = append(certs, cert)
	}
	if len(certs) == 0 {
		return nil, fmt.Errorf("%s holds no certificate", path)
	}
	roots, err := x509.SystemCertPool()
	if err != nil || roots == nil {
		// No system roots readable: the server is still trusted through the file.
		roots = x509.NewCertPool()
	}
	for _, cert := range certs {
		roots.AddCert(cert)
	}
	return roots, nil
}

func (c Config) check() error {
	if c.ServerURL == "" {
		return errors.New("server_url is missing")
	}
	u, err := url.Parse(c.ServerURL)
	if err != nil || (u.Scheme != "https" && u.Scheme != "http") || u.Host == "" {
		return fmt.Errorf("server_url %q is not an http(s) address", c.ServerURL)
	}
	if c.CAFile != "" && u.Scheme != "https" {
		return fmt.Errorf("ca_file is set but server_url %q is not https", c.ServerURL)
	}
	return nil
}

// Credentials is the daemon credential issued at enrollment, with the host it belongs to.
type Credentials struct {
	DaemonID          int64     `json:"daemon_id"`
	Secret            string    `json:"secret"`
	HostID            int64     `json:"host_id"`
	HostName          string    `json:"host_name"`
	HeartbeatInterval int       `json:"heartbeat_interval"`
	EnrolledAt        time.Time `json:"enrolled_at"`
}

// UnmarshalJSON reads a credential file, written by a daemon or by the agent it replaced: the
// agent wrote the id under "agent_id", read when "daemon_id" is missing.
func (c *Credentials) UnmarshalJSON(data []byte) error {
	type plain Credentials
	var v struct {
		plain
		AgentID int64 `json:"agent_id"`
	}
	if err := json.Unmarshal(data, &v); err != nil {
		return err
	}
	*c = Credentials(v.plain)
	if c.DaemonID == 0 {
		c.DaemonID = v.AgentID
	}
	return nil
}

// ErrNotEnrolled is returned by LoadCredentials when enroll has not run.
var ErrNotEnrolled = errors.New("the daemon is not enrolled: run netstudio-daemon enroll --token <token>")

// CredentialsPath returns the credential file of the state folder.
func CredentialsPath(stateDir string) string {
	return filepath.Join(stateDir, CredentialsFile)
}

// LoadCredentials reads the credential of the state folder.
func LoadCredentials(stateDir string) (Credentials, error) {
	path := CredentialsPath(stateDir)
	data, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		return Credentials{}, ErrNotEnrolled
	}
	if err != nil {
		return Credentials{}, fmt.Errorf("read the credential: %w", err)
	}
	var cred Credentials
	if err := json.Unmarshal(data, &cred); err != nil {
		return Credentials{}, fmt.Errorf("%s: %w", path, err)
	}
	if cred.DaemonID <= 0 || cred.Secret == "" {
		return Credentials{}, fmt.Errorf("%s: no daemon id or secret", path)
	}
	return cred, nil
}

// SaveCredentials writes the credential with mode 0600 (state folder 0700), through a
// temporary file renamed in place so that a crash never leaves half a file.
func SaveCredentials(stateDir string, cred Credentials) error {
	if err := os.MkdirAll(stateDir, 0o700); err != nil {
		return fmt.Errorf("create the state folder: %w", err)
	}
	data, err := json.MarshalIndent(cred, "", "  ")
	if err != nil {
		return err
	}
	tmp, err := os.CreateTemp(stateDir, ".credentials-*")
	if err != nil {
		return fmt.Errorf("write the credential: %w", err)
	}
	defer os.Remove(tmp.Name())
	if err := tmp.Chmod(0o600); err != nil {
		tmp.Close()
		return fmt.Errorf("write the credential: %w", err)
	}
	if _, err := tmp.Write(append(data, '\n')); err != nil {
		tmp.Close()
		return fmt.Errorf("write the credential: %w", err)
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return fmt.Errorf("write the credential: %w", err)
	}
	if err := tmp.Close(); err != nil {
		return fmt.Errorf("write the credential: %w", err)
	}
	if err := os.Rename(tmp.Name(), CredentialsPath(stateDir)); err != nil {
		return fmt.Errorf("write the credential: %w", err)
	}
	return nil
}

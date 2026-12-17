package configs

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestLookup(t *testing.T) {
	cases := []struct {
		kind, name string
		extracts   bool
		file       string
	}{
		{"nokia_srlinux", "nokia_srlinux", true, ""},
		{"srl", "nokia_srlinux", true, ""},
		{"ceos", "arista_ceos", true, ""},
		{"crpd", "juniper_crpd", true, ""},
		{"juniper_crpd", "juniper_crpd", true, ""},
		{"frrouting", "frr", true, ""},
		{"vr-pan", "paloalto_panos", true, ""},
		{"vr-n9kv", "cisco_n9kv", true, ""},
		{"xrd", "cisco_xrd", true, ""},
		{"cisco_xrd", "cisco_xrd", true, ""},
		{"linux", "linux", false, ""},
		{"generic_vm", "generic_vm", false, ""},
		{"sonic-vs", "sonic-vs", true, ""}, // not in the table: tried
	}
	for _, c := range cases {
		k := Lookup(c.kind)
		if k.Name != c.name || k.Extracts != c.extracts || k.File != c.file {
			t.Errorf("%s: %+v", c.kind, k)
		}
		if !k.Extracts && k.Reason == "" {
			t.Errorf("%s: no reason", c.kind)
		}
	}
}

// The kinds whose containerlab save writes the output of a command on the host run that same
// command (containerlab 0.81.1: crpd.go saveCmd, csrx.go saveCmd, frr.go saveCmd, split as
// containerlab splits it), as root (its Docker exec sets User "0"), and write the same file.
func TestExecKinds(t *testing.T) {
	for kind, want := range map[string]Kind{
		"crpd":         {Exec: []string{"cli", "show", "conf"}, User: "0", Write: "config/juniper.conf"},
		"juniper_csrx": {Exec: []string{"cli", "show", "conf"}, User: "0", Write: "config/juniper.conf"},
		"frr":          {Exec: []string{"vtysh", "-c", "show running-config no-header"}, User: "0", Write: "config/frr.conf"},
		"frrouting":    {Exec: []string{"vtysh", "-c", "show running-config no-header"}, User: "0", Write: "config/frr.conf"},
		"cisco_xrd":    {Exec: []string{"bash", "-c", ". /pkg/bin/ztp_helper.sh && xrcmd 'show running-config'"}, Header: "!! "},
	} {
		k := Lookup(kind)
		if !k.Extracts || strings.Join(k.Exec, "|") != strings.Join(want.Exec, "|") || k.Write != want.Write || k.User != want.User || k.Header != want.Header || k.File != "" {
			t.Errorf("%s: %+v", kind, k)
		}
	}
	// No header: the configuration is the output as it is, as the file containerlab wrote.
	out := []byte("## Last commit: 2026-11-10 by root\nversion 23.4R1;\nsystem { host-name c1; }\n")
	if got, err := Lookup("crpd").Clean(out); err != nil || !bytes.Equal(got, out) {
		t.Errorf("crpd clean: %q %v", got, err)
	}
}

func TestPath(t *testing.T) {
	dir := "/labs/x/clab-x/r1"
	cases := []struct {
		kind, reported, want string
		noExtraction         bool
	}{
		{"nokia_srlinux", dir + "/config/config.json", dir + "/config/config.json", false},
		{"nokia_srlinux", "", "", true},
		{"juniper_crpd", "", "", true}, // read with Exec
		{"juniper_crpd", "/elsewhere/juniper.conf", "/elsewhere/juniper.conf", false},
		{"linux", "", "", true},
		{"cisco_xrd", "", "", true}, // read with Exec: Path has no file for it
		{"sonic-vs", "", "", true},
	}
	for _, c := range cases {
		got, err := Lookup(c.kind).Path(dir, c.reported)
		if got != c.want || errors.Is(err, ErrNoExtraction) != c.noExtraction {
			t.Errorf("%s %q: %q %v", c.kind, c.reported, got, err)
		}
	}
	if _, err := Lookup("linux").Path(dir, ""); err == nil || !strings.Contains(err.Error(), "Linux nodes") {
		t.Errorf("linux: %v", err)
	}
}

func TestRead(t *testing.T) {
	dir := t.TempDir()
	write := func(name string, data []byte) string {
		p := filepath.Join(dir, name)
		if err := os.WriteFile(p, data, 0o600); err != nil {
			t.Fatal(err)
		}
		return p
	}
	if got, err := Read(dir, write("ok.json", []byte(`{"a": 1}`))); err != nil || string(got) != `{"a": 1}` {
		t.Errorf("ok: %q %v", got, err)
	}
	if _, err := Read(dir, write("empty.cfg", nil)); err == nil || !strings.Contains(err.Error(), "empty") {
		t.Errorf("empty: %v", err)
	}
	if _, err := Read(dir, write("big.cfg", bytes.Repeat([]byte("a"), MaxBytes+1))); err == nil ||
		!strings.Contains(err.Error(), "larger than 10 MB") {
		t.Errorf("big: %v", err)
	}
	if got, err := Read(dir, write("max.cfg", bytes.Repeat([]byte("a"), MaxBytes))); err != nil || len(got) != MaxBytes {
		t.Errorf("max: %d %v", len(got), err)
	}
	if _, err := Read(dir, filepath.Join(dir, "missing.cfg")); err == nil || !strings.Contains(err.Error(), "cannot be read") {
		t.Errorf("missing: %v", err)
	}
	if _, err := Read(dir, filepath.Join(t.TempDir(), "elsewhere.cfg")); err == nil || !strings.Contains(err.Error(), "outside") {
		t.Errorf("outside: %v", err)
	}
}

// TestReadStaysInLabFolder: the node folder is writable from inside the node, so a link
// planted there (at the file or at a folder on the way) must not return a host file, and a
// FIFO must not block the read.
func TestReadStaysInLabFolder(t *testing.T) {
	dir := t.TempDir()
	outside := t.TempDir()
	secret := filepath.Join(outside, "shadow")
	if err := os.WriteFile(secret, []byte("root:secret\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	node := filepath.Join(dir, "clab-l", "n1")
	if err := os.MkdirAll(filepath.Join(node, "config"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(secret, filepath.Join(node, "config", "config.json")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(node, "flash")); err != nil {
		t.Fatal(err)
	}
	for _, rel := range []string{"config/config.json", "flash/shadow"} {
		got, err := Read(dir, filepath.Join(node, rel))
		if err == nil || strings.Contains(string(got), "secret") {
			t.Errorf("%s read through a link: %q %v", rel, got, err)
		}
	}
	// A link that stays in the lab folder is still read.
	if err := os.WriteFile(filepath.Join(node, "config", "real.cfg"), []byte("hostname n1\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("real.cfg", filepath.Join(node, "config", "inside.cfg")); err != nil {
		t.Fatal(err)
	}
	if got, err := Read(dir, filepath.Join(node, "config", "inside.cfg")); err != nil || string(got) != "hostname n1\n" {
		t.Errorf("inside link: %q %v", got, err)
	}

	fifo := filepath.Join(node, "config", "fifo.cfg")
	if err := syscall.Mkfifo(fifo, 0o644); err != nil {
		t.Skipf("no FIFO here: %v", err)
	}
	done := make(chan error, 1)
	go func() {
		_, err := Read(dir, fifo)
		done <- err
	}()
	select {
	case err := <-done:
		if err == nil || !strings.Contains(err.Error(), "not a regular file") {
			t.Errorf("fifo: %v", err)
		}
	case <-time.After(5 * time.Second):
		// Unblock the reader so the test ends.
		if f, err := os.OpenFile(fifo, os.O_WRONLY, 0); err == nil {
			f.Close()
		}
		t.Fatal("reading a FIFO blocked")
	}
}

func TestClean(t *testing.T) {
	xrd := Lookup("cisco_xrd")
	if len(xrd.Exec) == 0 || xrd.Header != "!! " {
		t.Fatalf("xrd %+v", xrd)
	}
	got, err := xrd.Clean([]byte("!! Building configuration...\n!! Last configuration change at x\n!\nhostname r1\nend\n"))
	if err != nil || string(got) != "!\nhostname r1\nend\n" {
		t.Errorf("clean %q %v", got, err)
	}
	for _, out := range []string{"", "!! Building configuration...\n", "!! no newline", "  \n"} {
		if _, err := xrd.Clean([]byte(out)); err == nil || !strings.Contains(err.Error(), "printed no configuration") {
			t.Errorf("%q: %v", out, err)
		}
	}
	if _, err := xrd.Clean(bytes.Repeat([]byte("a"), MaxBytes+1)); err == nil || !strings.Contains(err.Error(), "larger") {
		t.Errorf("big: %v", err)
	}
}

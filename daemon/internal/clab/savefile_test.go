package clab

import (
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
)

// vrNode and router mirror containerlab's VRNode and a kind that embeds it.
type vrNode struct {
	ConfigDirName   string
	StartupCfgFName string
}

type router struct {
	vrNode
	Other int
}

type plain struct{ Name string }

func TestVRSaveFile(t *testing.T) {
	ros := &router{vrNode: vrNode{ConfigDirName: "ftpboot", StartupCfgFName: "config.auto.rsc"}}
	for _, c := range []struct {
		node any
		want string
	}{
		{&router{vrNode: vrNode{ConfigDirName: "config", StartupCfgFName: "startup-config.cfg"}}, "config/startup-config.cfg"},
		{ros, "ftpboot/config.auto.rsc"},
		{any(ros), "ftpboot/config.auto.rsc"},
		{&router{}, ""},
		{&plain{Name: "x"}, ""},
		{(*router)(nil), ""},
		{nil, ""},
		{"text", ""},
	} {
		if got := vrSaveFile(c.node); got != c.want {
			t.Errorf("%#v: %q, want %q", c.node, got, c.want)
		}
	}
}

func TestPrepareSave(t *testing.T) {
	labDir := t.TempDir()
	cfg := filepath.Join(labDir, "config")
	if err := os.MkdirAll(cfg, 0o755); err != nil {
		t.Fatal(err)
	}
	host := filepath.Join(t.TempDir(), "authorized_keys")
	if err := os.WriteFile(host, []byte("ssh-ed25519 AAAA\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	node := &router{vrNode: vrNode{ConfigDirName: "config", StartupCfgFName: "startup-config.cfg"}}
	target := filepath.Join(cfg, "startup-config.cfg")

	// A link planted from the node is removed: the write that follows creates a new file.
	if err := os.Symlink(host, target); err != nil {
		t.Fatal(err)
	}
	if err := prepareSave(labDir, node); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Lstat(target); !os.IsNotExist(err) {
		t.Errorf("link left: %v", err)
	}
	if data, _ := os.ReadFile(host); string(data) != "ssh-ed25519 AAAA\n" {
		t.Errorf("host file %q", data)
	}

	// A FIFO too (the write would block with the lab lock held).
	if err := syscall.Mkfifo(target, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := prepareSave(labDir, node); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Lstat(target); !os.IsNotExist(err) {
		t.Errorf("FIFO left: %v", err)
	}

	// A regular file stays; another kind is not touched; a missing lab directory is no error.
	if err := os.WriteFile(target, []byte("hostname r1\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := prepareSave(labDir, node); err != nil {
		t.Fatal(err)
	}
	if data, _ := os.ReadFile(target); string(data) != "hostname r1\n" {
		t.Errorf("file %q", data)
	}
	if err := prepareSave(labDir, &plain{}); err != nil {
		t.Fatal(err)
	}
	if err := prepareSave(filepath.Join(labDir, "none"), node); err != nil {
		t.Fatal(err)
	}

	// The config folder is a link: the save is refused.
	if err := os.RemoveAll(cfg); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(filepath.Dir(host), cfg); err != nil {
		t.Fatal(err)
	}
	if err := prepareSave(labDir, node); err == nil || !strings.Contains(err.Error(), "config is a symbolic link") {
		t.Errorf("link folder: %v", err)
	}
}

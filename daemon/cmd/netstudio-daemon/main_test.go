package main

import (
	"bytes"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"netstudio/daemon/internal/config"
	"netstudio/daemon/internal/jobs"
)

func TestVersion(t *testing.T) {
	var out, errOut bytes.Buffer
	if code := run([]string{"version"}, &out, &errOut); code != 0 || !strings.HasPrefix(out.String(), "netstudio-daemon 0.1.0+dev (containerlab 0.83.1-0.20261202093800)") {
		t.Fatalf("code %d, %q", code, out.String())
	}
}

func TestLicenses(t *testing.T) {
	var out, errOut bytes.Buffer
	if code := run([]string{"licenses"}, &out, &errOut); code != 0 {
		t.Fatalf("code %d, %s", code, errOut.String())
	}
	for _, want := range []string{
		"github.com/srl-labs/containerlab v0.83.1-0.20261202093800-a42374f8a602: LICENSE",
		"Copyright (c) 2021 Nokia. All rights reserved.",
		"2. Redistributions in binary form must reproduce the above copyright notice,",
	} {
		if !strings.Contains(out.String(), want) {
			t.Errorf("%q is missing", want)
		}
	}
}

func TestUsage(t *testing.T) {
	var out, errOut bytes.Buffer
	for _, args := range [][]string{nil, {"frobnicate"}, {"run", "extra"}, {"enroll", "--nope"}, {"uninstall", "--all"}} {
		if code := run(args, &out, &errOut); code != exitUsage {
			t.Errorf("%v: code %d, want %d", args, code, exitUsage)
		}
	}
}

func TestRunWithoutCredential(t *testing.T) {
	dir := t.TempDir()
	cfg := filepath.Join(dir, "config.yaml")
	if err := os.WriteFile(cfg, []byte("server_url: http://127.0.0.1:9\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	var out, errOut bytes.Buffer
	code := run([]string{"run", "--config", cfg, "--state-dir", filepath.Join(dir, "state")}, &out, &errOut)
	if code != exitError || !strings.Contains(errOut.String(), config.ErrNotEnrolled.Error()) {
		t.Fatalf("code %d, %s", code, errOut.String())
	}
}

func TestEnrollWithoutConfig(t *testing.T) {
	var out, errOut bytes.Buffer
	code := run([]string{"enroll", "--token", "x", "--config", filepath.Join(t.TempDir(), "none.yaml")}, &out, &errOut)
	if code != exitError || !strings.Contains(errOut.String(), "read the configuration") {
		t.Fatalf("code %d, %s", code, errOut.String())
	}
}

func TestUninstallNeedsRoot(t *testing.T) {
	saved := geteuid
	geteuid = func() int { return 1000 }
	defer func() { geteuid = saved }()
	var out, errOut bytes.Buffer
	if code := run([]string{"uninstall"}, &out, &errOut); code != exitError || !strings.Contains(errOut.String(), "run it as root") {
		t.Fatalf("code %d, %s", code, errOut.String())
	}
}

// B5: the fourth start of a binary that never reached NetStudio restores the previous one.
func TestProbationRestoresThePreviousBinary(t *testing.T) {
	dir := t.TempDir()
	bin := filepath.Join(dir, "netstudio-daemon")
	if err := os.WriteFile(bin+".prev", []byte("previous"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(bin, []byte("broken new"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := jobs.MarkUpgrade(bin); err != nil {
		t.Fatal(err)
	}
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	for i := range jobs.UpgradeStarts {
		if probation(bin, log) {
			t.Fatalf("restored at start %d", i+1)
		}
	}
	if !probation(bin, log) {
		t.Fatal("not restored past the limit")
	}
	if got, _ := os.ReadFile(bin); string(got) != "previous" {
		t.Errorf("binary %q, want the previous one", got)
	}
}

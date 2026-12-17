package uninstall

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

type fakeSystemctl struct {
	calls [][]string
	fail  map[string]bool
}

func (f *fakeSystemctl) run(_ context.Context, args ...string) error {
	f.calls = append(f.calls, args)
	if f.fail[args[0]] {
		return errors.New("exit status 1")
	}
	return nil
}

func installed(t *testing.T) string {
	t.Helper()
	root := t.TempDir()
	for _, p := range []string{UnitPath, BinaryPath, filepath.Join(ConfigDir, "config.yaml"), filepath.Join(ConfigDir, "credentials"), filepath.Join(ConfigDir, "ca.pem")} {
		full := filepath.Join(root, p)
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	// Something that is not the daemon's, next to its files: it must stay.
	if err := os.WriteFile(filepath.Join(root, "/usr/local/bin/containerlab"), []byte("x"), 0o755); err != nil {
		t.Fatal(err)
	}
	return root
}

func TestRunRemovesEverything(t *testing.T) {
	root := installed(t)
	sys := &fakeSystemctl{}
	var out bytes.Buffer
	u := &Uninstaller{Root: root, Systemctl: sys.run, Out: &out}
	if err := u.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	want := [][]string{
		{"disable", "--now", UnitName}, {"is-failed", "--quiet", UnitName}, {"reset-failed", UnitName}, {"daemon-reload"},
	}
	if !reflect.DeepEqual(sys.calls, want) {
		t.Fatalf("systemctl calls %v, want %v", sys.calls, want)
	}
	for _, p := range []string{UnitPath, BinaryPath, ConfigDir} {
		if exists(filepath.Join(root, p)) {
			t.Errorf("%s is left", p)
		}
	}
	if !exists(filepath.Join(root, "/usr/local/bin/containerlab")) {
		t.Error("removed a file that is not the daemon's")
	}
	if !strings.Contains(out.String(), "done: the daemon is removed") {
		t.Errorf("output %q", out.String())
	}
}

func TestRunSkipsResetWhenNotFailed(t *testing.T) {
	root := installed(t)
	sys := &fakeSystemctl{fail: map[string]bool{"is-failed": true}}
	u := &Uninstaller{Root: root, Systemctl: sys.run, Out: &bytes.Buffer{}}
	if err := u.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	for _, call := range sys.calls {
		if call[0] == "reset-failed" {
			t.Fatalf("reset-failed called for a unit that is not failed: %v", sys.calls)
		}
	}
}

func TestRunIsIdempotent(t *testing.T) {
	root := installed(t)
	sys := &fakeSystemctl{}
	u := &Uninstaller{Root: root, Systemctl: sys.run, Out: &bytes.Buffer{}}
	if err := u.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	sys.calls = nil
	var out bytes.Buffer
	u.Out = &out
	if err := u.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(sys.calls) != 0 {
		t.Errorf("systemctl called without a unit: %v", sys.calls)
	}
	if !strings.Contains(out.String(), "no "+filepath.Join(root, UnitPath)) {
		t.Errorf("output %q", out.String())
	}
}

func TestRunGoesOnWhenTheServiceCannotStop(t *testing.T) {
	root := installed(t)
	sys := &fakeSystemctl{fail: map[string]bool{"disable": true}}
	var out bytes.Buffer
	u := &Uninstaller{Root: root, Systemctl: sys.run, Out: &out}
	if err := u.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	if exists(filepath.Join(root, UnitPath)) || exists(filepath.Join(root, BinaryPath)) {
		t.Error("files left after a failed stop")
	}
	if !strings.Contains(out.String(), "could not stop") {
		t.Errorf("output %q", out.String())
	}
}

func TestRunReportsAFailedReload(t *testing.T) {
	root := installed(t)
	sys := &fakeSystemctl{fail: map[string]bool{"daemon-reload": true}}
	u := &Uninstaller{Root: root, Systemctl: sys.run, Out: &bytes.Buffer{}}
	err := u.Run(context.Background())
	if err == nil || !strings.Contains(err.Error(), "daemon-reload") {
		t.Fatalf("error %v", err)
	}
	if exists(filepath.Join(root, ConfigDir)) {
		t.Error("configuration left after a failed reload")
	}
}

// withData adds a data_dir at /var/lib/netstudio-daemon with image downloads and three lab
// folders: running (containers still there), gone and other (no container left).
func withData(t *testing.T, root string) string {
	t.Helper()
	data := filepath.Join(root, "/var/lib/netstudio-daemon")
	for _, p := range []string{"images/sha256:aa.tar", "labs/running/running.clab.yml", "labs/gone/gone.clab.yml", "labs/other/clab-other/x"} {
		full := filepath.Join(data, p)
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	return data
}

func TestRunCleansTheDataDir(t *testing.T) {
	root := installed(t)
	data := withData(t, root)
	var out bytes.Buffer
	u := &Uninstaller{
		Root: root, Systemctl: (&fakeSystemctl{}).run, Out: &out, DataDir: "/var/lib/netstudio-daemon",
		LabsPresent: func(context.Context) (map[string]bool, error) {
			return map[string]bool{"running": true, "elsewhere": true}, nil
		},
	}
	if err := u.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	for _, gone := range []string{"images", "labs/gone", "labs/other"} {
		if exists(filepath.Join(data, gone)) {
			t.Errorf("%s is left", gone)
		}
	}
	if !exists(filepath.Join(data, "labs/running/running.clab.yml")) {
		t.Error("removed the folder of a lab still on the host")
	}
	if !strings.Contains(out.String(), "kept the folder of lab running") {
		t.Errorf("output %q does not say what is kept", out.String())
	}
}

func TestRunRemovesAnEmptyDataDir(t *testing.T) {
	root := installed(t)
	data := withData(t, root)
	u := &Uninstaller{
		Root: root, Systemctl: (&fakeSystemctl{}).run, Out: &bytes.Buffer{}, DataDir: "/var/lib/netstudio-daemon",
		LabsPresent: func(context.Context) (map[string]bool, error) { return map[string]bool{}, nil },
	}
	if err := u.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	if exists(data) {
		t.Errorf("%s is left although no lab is on the host", data)
	}
}

func TestRunKeepsLabFoldersWithoutDocker(t *testing.T) {
	root := installed(t)
	data := withData(t, root)
	var out bytes.Buffer
	u := &Uninstaller{
		Root: root, Systemctl: (&fakeSystemctl{}).run, Out: &out, DataDir: "/var/lib/netstudio-daemon",
		LabsPresent: func(context.Context) (map[string]bool, error) { return nil, errors.New("no socket") },
	}
	if err := u.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	if exists(filepath.Join(data, "images")) {
		t.Error("image downloads are left")
	}
	for _, kept := range []string{"labs/running", "labs/gone", "labs/other"} {
		if !exists(filepath.Join(data, kept)) {
			t.Errorf("%s removed although Docker did not answer", kept)
		}
	}
	if !strings.Contains(out.String(), "cannot tell which labs are still on the host (no socket)") {
		t.Errorf("output %q", out.String())
	}
}

// TestRunRemovesALegacyInstall: an install made before the rename (netstudio-agent unit,
// binary and configuration, data folder not moved) goes too.
func TestRunRemovesALegacyInstall(t *testing.T) {
	root := t.TempDir()
	for _, p := range []string{LegacyUnitPath, LegacyBinaryPath, filepath.Join(LegacyConfigDir, "credentials"),
		filepath.Join(LegacyDataDir, "images/sha256:aa.tar")} {
		full := filepath.Join(root, p)
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	sys := &fakeSystemctl{}
	u := &Uninstaller{Root: root, Systemctl: sys.run, Out: &bytes.Buffer{}, DataDir: "/var/lib/netstudio-daemon"}
	if err := u.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	want := [][]string{
		{"disable", "--now", LegacyUnitName}, {"is-failed", "--quiet", LegacyUnitName},
		{"reset-failed", LegacyUnitName}, {"daemon-reload"},
	}
	if !reflect.DeepEqual(sys.calls, want) {
		t.Fatalf("systemctl calls %v, want %v", sys.calls, want)
	}
	for _, p := range []string{LegacyUnitPath, LegacyBinaryPath, LegacyConfigDir, LegacyDataDir} {
		if exists(filepath.Join(root, p)) {
			t.Errorf("%s is left", p)
		}
	}
}

// TestRunHandlesTheLegacyLink: the /var/lib/netstudio-agent symlink an upgrade leaves goes
// with the data folder, and stays while a lab folder is kept behind it.
func TestRunHandlesTheLegacyLink(t *testing.T) {
	for _, tc := range []struct {
		present  map[string]bool
		wantLink bool
	}{{map[string]bool{}, false}, {map[string]bool{"running": true}, true}} {
		root := installed(t)
		data := withData(t, root)
		link := filepath.Join(root, LegacyDataDir)
		if err := os.Symlink(data, link); err != nil {
			t.Fatal(err)
		}
		u := &Uninstaller{
			Root: root, Systemctl: (&fakeSystemctl{}).run, Out: &bytes.Buffer{}, DataDir: "/var/lib/netstudio-daemon",
			LabsPresent: func(context.Context) (map[string]bool, error) { return tc.present, nil },
		}
		if err := u.Run(context.Background()); err != nil {
			t.Fatal(err)
		}
		if exists(link) != tc.wantLink {
			t.Errorf("labs %v: link left %v, want %v", tc.present, exists(link), tc.wantLink)
		}
	}
}

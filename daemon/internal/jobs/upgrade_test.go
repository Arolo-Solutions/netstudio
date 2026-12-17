package jobs

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"netstudio/daemon/internal/api"
)

// fakeInstall serves one binary and the unit.
type fakeInstall struct {
	body    []byte
	err     error
	asked   string
	unit    []byte
	unitErr error
}

func (f *fakeInstall) DownloadInstallFile(_ context.Context, name string, w io.Writer) (api.Download, error) {
	if name == UnitName {
		if f.unitErr != nil {
			return api.Download{}, f.unitErr
		}
		n, err := w.Write(f.unit)
		return api.Download{Status: 200, Size: int64(n), Written: int64(n)}, err
	}
	f.asked = name
	if f.err != nil {
		return api.Download{}, f.err
	}
	n, err := w.Write(f.body)
	return api.Download{Status: 200, Size: int64(n), Written: int64(n)}, err
}

type upgradeCase struct {
	dir string
	bin string
	api *fakeInstall
	u   *Upgrader
}

const newBinary = "#!/bin/sh\necho new daemon\n"

func newUpgradeCase(t *testing.T, reported string) *upgradeCase {
	t.Helper()
	dir := t.TempDir()
	bin := filepath.Join(dir, "netstudio-daemon")
	if err := os.WriteFile(bin, []byte("old daemon"), 0o755); err != nil {
		t.Fatal(err)
	}
	fake := &fakeInstall{body: []byte(newBinary)}
	u := &Upgrader{
		API: fake, Binary: bin, GOARCH: "amd64", UnitPath: filepath.Join(dir, UnitName),
		Systemctl: func(context.Context, ...string) error {
			t.Error("systemctl run with no unit to refresh")
			return nil
		},
		Version: func(_ context.Context, path string) (string, error) {
			if path != bin+".new" {
				t.Errorf("version run on %s, want the download %s.new", path, bin)
			}
			return reported, nil
		},
	}
	return &upgradeCase{dir: dir, bin: bin, api: fake, u: u}
}

func shaOf(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}

func upgradeJob(t *testing.T, p UpgradePayload) api.Job {
	t.Helper()
	data, err := json.Marshal(p)
	if err != nil {
		t.Fatal(err)
	}
	return api.Job{ID: 7, Type: DaemonUpgrade, Payload: data}
}

func goodPayload() UpgradePayload {
	return UpgradePayload{Version: "0.4.0+9be11d0", Files: map[string]string{
		"netstudio-daemon-linux-amd64": shaOf(newBinary),
		"netstudio-daemon-linux-arm64": shaOf("arm build"),
	}}
}

func readFile(t *testing.T, path string) string {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func assertUntouched(t *testing.T, c *upgradeCase) {
	t.Helper()
	if got := readFile(t, c.bin); got != "old daemon" {
		t.Errorf("running binary changed: %q", got)
	}
	if _, err := os.Stat(c.bin + ".new"); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("%s.new left behind (%v)", c.bin, err)
	}
	if _, err := os.Stat(UpgradeMarker(c.bin)); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("probation after a failed upgrade (%v)", err)
	}
	if c.u.TakeReady() {
		t.Error("ready after a failed upgrade: the daemon would exec the old binary for nothing")
	}
}

func TestUpgradeSwapsTheBinaryAndKeepsThePreviousOne(t *testing.T) {
	c := newUpgradeCase(t, "netstudio-daemon 0.4.0+9be11d0 (containerlab 0.81.1)\n")
	res, err := c.u.Run(context.Background(), upgradeJob(t, goodPayload()), &testOutput{})
	if err != nil {
		t.Fatal(err)
	}
	if got := res.(UpgradeResult); got.Version != "0.4.0+9be11d0" || !got.Restart {
		t.Errorf("result %+v", got)
	}
	if c.api.asked != "netstudio-daemon-linux-amd64" {
		t.Errorf("downloaded %q", c.api.asked)
	}
	if got := readFile(t, c.bin); got != newBinary {
		t.Errorf("binary %q, want the new one", got)
	}
	if got := readFile(t, c.bin+".prev"); got != "old daemon" {
		t.Errorf(".prev %q, want the old binary", got)
	}
	info, err := os.Stat(c.bin)
	if err != nil || info.Mode().Perm()&0o100 == 0 {
		t.Errorf("new binary not executable: %v %v", info, err)
	}
	if !c.u.TakeReady() {
		t.Error("not ready after the swap")
	}
	if _, err := os.Stat(UpgradeMarker(c.bin)); err != nil {
		t.Errorf("the new binary is not on probation: %v", err)
	}
	if c.u.TakeReady() {
		t.Error("still ready once taken: a later failed upgrade would restart the daemon")
	}
}

func TestAFailedUpgradeAfterASwapIsNotReady(t *testing.T) {
	c := newUpgradeCase(t, "netstudio-daemon 0.4.0+9be11d0 (containerlab 0.81.1)")
	if _, err := c.u.Run(context.Background(), upgradeJob(t, goodPayload()), &testOutput{}); err != nil {
		t.Fatal(err)
	}
	// The restart of the first swap was not taken (B9): a later upgrade fails.
	p := goodPayload()
	p.Files["netstudio-daemon-linux-amd64"] = shaOf("something else")
	if _, err := c.u.Run(context.Background(), upgradeJob(t, p), &testOutput{}); err == nil {
		t.Fatal("the second upgrade did not fail")
	}
	if c.u.TakeReady() {
		t.Error("ready after a failed upgrade")
	}
}

func TestUpgradeAcceptsAVersionWithoutBuild(t *testing.T) {
	c := newUpgradeCase(t, "netstudio-daemon 0.4.0+9be11d0 (containerlab 0.81.1)")
	p := goodPayload()
	p.Version = "0.4.0"
	if _, err := c.u.Run(context.Background(), upgradeJob(t, p), &testOutput{}); err != nil {
		t.Fatal(err)
	}
}

func TestUpgradeFailuresKeepTheRunningDaemon(t *testing.T) {
	cases := []struct {
		name     string
		reported string
		edit     func(*UpgradePayload, *upgradeCase)
		want     string
	}{
		{"checksum", "netstudio-daemon 0.4.0+9be11d0", func(p *UpgradePayload, _ *upgradeCase) {
			p.Files["netstudio-daemon-linux-amd64"] = shaOf("something else")
		}, "does not match its SHA-256"},
		{"other version", "netstudio-daemon 0.3.9+aaaaaaa", nil, "expected 0.4.0+9be11d0"},
		{"other build", "netstudio-daemon 0.4.0+aaaaaaa", nil, "expected 0.4.0+9be11d0"},
		{"not a daemon", "hello", nil, "reports"},
		{"not served for this arch", "netstudio-daemon 0.4.0+9be11d0", func(p *UpgradePayload, _ *upgradeCase) {
			delete(p.Files, "netstudio-daemon-linux-amd64")
		}, "serves no netstudio-daemon-linux-amd64"},
		{"unknown arch", "netstudio-daemon 0.4.0+9be11d0", func(_ *UpgradePayload, c *upgradeCase) {
			c.u.GOARCH = "../x"
		}, "No daemon is built"},
		{"no version", "netstudio-daemon 0.4.0+9be11d0", func(p *UpgradePayload, _ *upgradeCase) {
			p.Version = ""
		}, "no version"},
		{"download", "netstudio-daemon 0.4.0+9be11d0", func(_ *UpgradePayload, c *upgradeCase) {
			c.api.err = errors.New("404 not found")
		}, "Cannot download"},
		{"does not run", "", func(_ *UpgradePayload, c *upgradeCase) {
			c.u.Version = func(context.Context, string) (string, error) { return "", errors.New("exec format error") }
		}, "does not run on this host"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			c := newUpgradeCase(t, tc.reported)
			p := goodPayload()
			if tc.edit != nil {
				tc.edit(&p, c)
			}
			_, err := c.u.Run(context.Background(), upgradeJob(t, p), &testOutput{})
			if err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("error %v, want it to say %q", err, tc.want)
			}
			assertUntouched(t, c)
		})
	}
}

func TestUpgradeRefusesAnUnreadablePayload(t *testing.T) {
	c := newUpgradeCase(t, "")
	_, err := c.u.Run(context.Background(), api.Job{Payload: json.RawMessage(`[`)}, &testOutput{})
	if err == nil || !strings.Contains(err.Error(), "Unreadable payload") {
		t.Fatalf("error %v", err)
	}
	assertUntouched(t, c)
}

func TestSameVersion(t *testing.T) {
	for _, tc := range []struct {
		reported, want string
		ok             bool
	}{
		{"0.4.0+9be11d0", "0.4.0+9be11d0", true},
		{"0.4.0+9be11d0", "0.4.0", true},
		{"0.4.0", "0.4.0", true},
		{"0.4.0", "0.4.0+9be11d0", false},
		{"0.4.01+x", "0.4.0", false},
		{"", "0.4.0", false},
	} {
		if got := sameVersion(tc.reported, tc.want); got != tc.ok {
			t.Errorf("sameVersion(%q, %q) = %v", tc.reported, tc.want, got)
		}
	}
}

// B5: a new binary that never reaches NetStudio is replaced by the previous one at its fourth
// start; one that reaches it ends its probation.
func TestANewDaemonThatDoesNotStartIsRolledBack(t *testing.T) {
	c := newUpgradeCase(t, "netstudio-daemon 0.4.0+9be11d0 (containerlab 0.81.1)")
	if _, err := c.u.Run(context.Background(), upgradeJob(t, goodPayload()), &testOutput{}); err != nil {
		t.Fatal(err)
	}
	for want := 1; want <= UpgradeStarts; want++ {
		starts, restored, err := CheckUpgrade(c.bin)
		if err != nil || restored || starts != want {
			t.Fatalf("start %d: starts %d, restored %v, err %v", want, starts, restored, err)
		}
	}
	if _, restored, err := CheckUpgrade(c.bin); err != nil || !restored {
		t.Fatalf("not restored after %d starts: %v", UpgradeStarts, err)
	}
	if got := readFile(t, c.bin); got != "old daemon" {
		t.Errorf("binary %q, want the previous one back", got)
	}
	if starts, restored, err := CheckUpgrade(c.bin); err != nil || restored || starts != 0 {
		t.Errorf("the restored daemon is on probation: %d %v %v", starts, restored, err)
	}
}

func TestADaemonThatReachesNetStudioEndsItsProbation(t *testing.T) {
	c := newUpgradeCase(t, "netstudio-daemon 0.4.0+9be11d0 (containerlab 0.81.1)")
	if _, err := c.u.Run(context.Background(), upgradeJob(t, goodPayload()), &testOutput{}); err != nil {
		t.Fatal(err)
	}
	if _, _, err := CheckUpgrade(c.bin); err != nil {
		t.Fatal(err)
	}
	if err := ConfirmUpgrade(c.bin); err != nil {
		t.Fatal(err)
	}
	for range UpgradeStarts + 1 {
		if _, restored, err := CheckUpgrade(c.bin); err != nil || restored {
			t.Fatalf("restored after the probation ended: %v", err)
		}
	}
	if got := readFile(t, c.bin); got != newBinary {
		t.Errorf("binary %q, want the new one", got)
	}
}

func TestAMarkerOfAnotherBinaryIsDropped(t *testing.T) {
	c := newUpgradeCase(t, "netstudio-daemon 0.4.0+9be11d0 (containerlab 0.81.1)")
	if _, err := c.u.Run(context.Background(), upgradeJob(t, goodPayload()), &testOutput{}); err != nil {
		t.Fatal(err)
	}
	// Reinstalled by hand (daemon.sh) while on probation.
	if err := os.WriteFile(c.bin, []byte("installed by hand"), 0o755); err != nil {
		t.Fatal(err)
	}
	if starts, restored, err := CheckUpgrade(c.bin); err != nil || restored || starts != 0 {
		t.Fatalf("starts %d, restored %v, err %v", starts, restored, err)
	}
	if _, err := os.Stat(UpgradeMarker(c.bin)); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("stale marker kept: %v", err)
	}
}

const servedUnit = "[Unit]\nDescription=NetStudio daemon\n[Service]\nTimeoutStopSec=420\n"

// The upgrade replaces an installed unit that differs from the served one,
// then reloads systemd.
func TestUpgradeRefreshesAChangedUnit(t *testing.T) {
	c := newUpgradeCase(t, "netstudio-daemon 0.4.0+9be11d0 (containerlab 0.81.1)")
	unitPath := filepath.Join(c.dir, UnitName)
	if err := os.WriteFile(unitPath, []byte("[Service]\nTimeoutStopSec=30\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	c.api.unit = []byte(servedUnit)
	var calls [][]string
	c.u.Systemctl = func(_ context.Context, args ...string) error {
		calls = append(calls, args)
		return nil
	}
	if _, err := c.u.Run(context.Background(), upgradeJob(t, goodPayload()), &testOutput{}); err != nil {
		t.Fatal(err)
	}
	if got := readFile(t, unitPath); got != servedUnit {
		t.Errorf("unit %q, want the served one", got)
	}
	if len(calls) != 1 || strings.Join(calls[0], " ") != "daemon-reload" {
		t.Errorf("systemctl calls %v, want one daemon-reload", calls)
	}
}

func TestUpgradeLeavesTheSameUnitAlone(t *testing.T) {
	c := newUpgradeCase(t, "netstudio-daemon 0.4.0+9be11d0 (containerlab 0.81.1)")
	unitPath := filepath.Join(c.dir, UnitName)
	if err := os.WriteFile(unitPath, []byte(servedUnit), 0o644); err != nil {
		t.Fatal(err)
	}
	c.api.unit = []byte(servedUnit)
	if _, err := c.u.Run(context.Background(), upgradeJob(t, goodPayload()), &testOutput{}); err != nil {
		t.Fatal(err)
	}
}

func TestUpgradeKeepsTheDaemonWhenTheUnitCannotBeDownloaded(t *testing.T) {
	for name, edit := range map[string]func(*fakeInstall){
		"download": func(f *fakeInstall) { f.unitErr = errors.New("404 not found") },
		"invalid":  func(f *fakeInstall) { f.unit = []byte("<html>not a unit</html>") },
	} {
		t.Run(name, func(t *testing.T) {
			c := newUpgradeCase(t, "netstudio-daemon 0.4.0+9be11d0 (containerlab 0.81.1)")
			unitPath := filepath.Join(c.dir, UnitName)
			if err := os.WriteFile(unitPath, []byte("[Service]\n"), 0o644); err != nil {
				t.Fatal(err)
			}
			edit(c.api)
			_, err := c.u.Run(context.Background(), upgradeJob(t, goodPayload()), &testOutput{})
			if err == nil || !strings.Contains(err.Error(), "unit") {
				t.Fatalf("error %v, want it to name the unit", err)
			}
			assertUntouched(t, c)
			if got := readFile(t, unitPath); got != "[Service]\n" {
				t.Errorf("unit changed: %q", got)
			}
		})
	}
}

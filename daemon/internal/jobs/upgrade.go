package jobs

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"netstudio/daemon/internal/api"
)

// DaemonUpgrade replaces the daemon binary with the one NetStudio serves.
const DaemonUpgrade = "daemon.upgrade"

// versionTimeout bounds "<new binary> version".
const versionTimeout = 30 * time.Second

// installFile is the only shape of binary the upgrade downloads.
var installFile = regexp.MustCompile(`^netstudio-daemon-linux-(amd64|arm64)$`)

// UnitName is the systemd unit NetStudio serves (GET /install/netstudio-daemon.service) and
// daemon.sh installs as DefaultUnitPath.
const (
	UnitName        = "netstudio-daemon.service"
	DefaultUnitPath = "/etc/systemd/system/" + UnitName
	// maxUnitSize bounds the download of the unit.
	maxUnitSize = 64 << 10
)

// InstallDownloader is the part of the daemon API the upgrade uses (api.Client has it).
type InstallDownloader interface {
	DownloadInstallFile(ctx context.Context, name string, w io.Writer) (api.Download, error)
}

// UpgradePayload is the payload of daemon.upgrade: the served version and the SHA-256 of each
// binary NetStudio serves, by file name (NetStudio does not know the architecture of the host:
// the daemon takes its own).
type UpgradePayload struct {
	Version string            `json:"version"`
	Files   map[string]string `json:"files"`
}

// UpgradeResult is the result of daemon.upgrade: the version the new binary reports. Restart
// is always true: the daemon starts its new binary once the result is posted.
type UpgradeResult struct {
	Version string `json:"version"`
	Restart bool   `json:"restart"`
}

// Upgrader runs daemon.upgrade. It swaps the binary in place; the restart itself is the
// caller's (TakeReady, then Daemon.Run ends with ErrUpgrade and main execs Binary).
type Upgrader struct {
	API InstallDownloader
	// Binary is the path of the running binary (Executable when empty).
	Binary string
	// Version runs "<path> version" and returns its output (exec when nil).
	Version func(ctx context.Context, path string) (string, error)
	// GOARCH is the architecture of the host (runtime.GOARCH when empty).
	GOARCH string
	// UnitPath is the installed systemd unit (DefaultUnitPath when empty). When it exists and
	// differs from the one NetStudio serves, the upgrade replaces it.
	UnitPath string
	// Systemctl runs systemctl (exec when nil).
	Systemctl func(ctx context.Context, args ...string) error

	ready atomic.Bool
}

// Executable returns the path of the running binary, links resolved: the file the upgrade
// replaces and main execs.
func Executable() (string, error) {
	path, err := os.Executable()
	if err != nil {
		return "", err
	}
	return filepath.EvalSymlinks(path)
}

// TakeReady is true once after a binary was swapped: the daemon must start it. It reads and
// clears the flag, so that a later upgrade that fails does not restart the daemon.
func (u *Upgrader) TakeReady() bool {
	return u.ready.CompareAndSwap(true, false)
}

// Run is the handler of daemon.upgrade. Any failure leaves the running binary untouched and
// removes the download.
func (u *Upgrader) Run(ctx context.Context, job api.Job, out Output) (any, error) {
	u.ready.Store(false)
	var p UpgradePayload
	if err := json.Unmarshal(job.Payload, &p); err != nil {
		return nil, fmt.Errorf("Unreadable payload: %v.", err)
	}
	arch := u.GOARCH
	if arch == "" {
		arch = runtime.GOARCH
	}
	file := "netstudio-daemon-linux-" + arch
	if !installFile.MatchString(file) {
		return nil, fmt.Errorf("No daemon is built for this architecture (%s).", arch)
	}
	want := strings.ToLower(strings.TrimSpace(p.Files[file]))
	if len(want) != sha256.Size*2 {
		return nil, fmt.Errorf("NetStudio serves no %s with its SHA-256.", file)
	}
	if p.Version == "" {
		return nil, errors.New("NetStudio sent no version for the new daemon.")
	}
	bin := u.Binary
	if bin == "" {
		var err error
		if bin, err = Executable(); err != nil {
			return nil, fmt.Errorf("Cannot find the running binary: %v.", err)
		}
	}
	next := bin + ".new"
	// Whatever happens below, a failed upgrade leaves no .new behind.
	swapped := false
	defer func() {
		if !swapped {
			_ = os.Remove(next)
		}
	}()

	out.Log("downloading daemon %s (%s)", p.Version, file)
	out.Progress(10, "Downloading the new daemon")
	got, err := u.download(ctx, file, next)
	if err != nil {
		return nil, err
	}
	if got != want {
		return nil, fmt.Errorf("The downloaded daemon does not match its SHA-256 (got %s, expected %s): the running daemon is kept.", got, want)
	}
	out.Progress(60, "Checking the new daemon")
	run := u.Version
	if run == nil {
		run = runVersion
	}
	vctx, cancel := context.WithTimeout(ctx, versionTimeout)
	reported, err := run(vctx, next)
	cancel()
	if err != nil {
		return nil, fmt.Errorf("The new daemon does not run on this host: %v. The running daemon is kept.", err)
	}
	newVersion := reportedVersion(reported)
	if !sameVersion(newVersion, p.Version) {
		return nil, fmt.Errorf("The new daemon reports %q, expected %s: the running daemon is kept.", strings.TrimSpace(reported), p.Version)
	}
	unit, err := u.servedUnit(ctx)
	if err != nil {
		return nil, err
	}
	out.Progress(80, "Replacing the binary")
	if err := copyFile(bin, bin+".prev"); err != nil {
		return nil, fmt.Errorf("Cannot keep the running daemon as %s.prev: %v.", filepath.Base(bin), err)
	}
	if err := os.Rename(next, bin); err != nil {
		return nil, fmt.Errorf("Cannot replace %s: %v. The running daemon is kept.", bin, err)
	}
	swapped = true
	if err := MarkUpgrade(bin); err != nil {
		out.Log("cannot write %s: the previous daemon will not be restored if the new one fails to start (%v)", filepath.Base(UpgradeMarker(bin)), err)
	}
	if unit != nil {
		u.refreshUnit(ctx, unit, out)
	}
	u.ready.Store(true)
	out.Log("daemon %s installed at %s, the previous one kept as %s.prev; starting it", newVersion, bin, filepath.Base(bin))
	return UpgradeResult{Version: newVersion, Restart: true}, nil
}

// download writes file to path (0755) and returns its SHA-256 in hex.
func (u *Upgrader) download(ctx context.Context, file, path string) (string, error) {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o755)
	if err != nil {
		return "", fmt.Errorf("Cannot write %s: %v.", path, err)
	}
	h := sha256.New()
	_, err = u.API.DownloadInstallFile(ctx, file, io.MultiWriter(f, h))
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	if err != nil {
		return "", fmt.Errorf("Cannot download the new daemon: %v.", err)
	}
	// The umask may have cut the mode: the file must run.
	if err := os.Chmod(path, 0o755); err != nil {
		return "", fmt.Errorf("Cannot make %s executable: %v.", path, err)
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

// unitPath returns where the unit is installed.
func (u *Upgrader) unitPath() string {
	if u.UnitPath != "" {
		return u.UnitPath
	}
	return DefaultUnitPath
}

// servedUnit returns the unit NetStudio serves when it differs from the installed one, nil when
// they are the same or no unit is installed (a daemon not run by daemon.sh's unit). A failed
// download fails the upgrade before the swap: the binary and its unit go together.
func (u *Upgrader) servedUnit(ctx context.Context) ([]byte, error) {
	installed, err := os.ReadFile(u.unitPath())
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("Cannot read the systemd unit %s: %v.", u.unitPath(), err)
	}
	var buf limitedBuffer
	buf.max = maxUnitSize
	if _, err := u.API.DownloadInstallFile(ctx, UnitName, &buf); err != nil {
		return nil, fmt.Errorf("Cannot download the systemd unit: %v. The running daemon is kept.", err)
	}
	served := buf.Bytes()
	if !strings.Contains(string(served), "[Service]") {
		return nil, errors.New("NetStudio serves no valid systemd unit: the running daemon is kept.")
	}
	if string(served) == string(installed) {
		return nil, nil
	}
	return served, nil
}

// refreshUnit writes unit over the installed one and reloads systemd. The binary is already
// swapped: a failure is logged in the job, the old unit stays (TimeoutStopSec and the like
// apply at the next daemon.sh --upgrade).
func (u *Upgrader) refreshUnit(ctx context.Context, unit []byte, out Output) {
	path := u.unitPath()
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, unit, 0o644); err != nil {
		out.Log("cannot write the systemd unit %s: %v; the previous one is kept", path, err)
		return
	}
	if err := os.Rename(tmp, path); err != nil {
		_ = os.Remove(tmp)
		out.Log("cannot replace the systemd unit %s: %v; the previous one is kept", path, err)
		return
	}
	run := u.Systemctl
	if run == nil {
		run = runSystemctl
	}
	if err := run(ctx, "daemon-reload"); err != nil {
		out.Log("systemd unit %s replaced, but systemctl daemon-reload failed: %v", path, err)
		return
	}
	out.Log("systemd unit %s replaced by the one NetStudio serves", path)
}

// runSystemctl runs "systemctl <args>".
func runSystemctl(ctx context.Context, args ...string) error {
	if out, err := exec.CommandContext(ctx, "systemctl", args...).CombinedOutput(); err != nil {
		return fmt.Errorf("%v: %s", err, strings.TrimSpace(string(out)))
	}
	return nil
}

// limitedBuffer is a bytes.Buffer that refuses to grow past max.
type limitedBuffer struct {
	bytes.Buffer
	max int
}

func (b *limitedBuffer) Write(p []byte) (int, error) {
	if b.Len()+len(p) > b.max {
		return 0, fmt.Errorf("larger than %d bytes", b.max)
	}
	return b.Buffer.Write(p)
}

// runVersion runs "<path> version".
func runVersion(ctx context.Context, path string) (string, error) {
	data, err := exec.CommandContext(ctx, path, "version").Output()
	return string(data), err
}

// reportedVersion is the version in "netstudio-daemon <version> (containerlab <x>)".
func reportedVersion(out string) string {
	fields := strings.Fields(out)
	if len(fields) < 2 || fields[0] != "netstudio-daemon" {
		return ""
	}
	return fields[1]
}

// sameVersion is true when reported is want, or want has no build and reported is want+<build>
// (daemon.sh checks the same way).
func sameVersion(reported, want string) bool {
	if reported == "" {
		return false
	}
	if reported == want {
		return true
	}
	return !strings.Contains(want, "+") && strings.HasPrefix(reported, want+"+")
}

// copyFile copies src to dst through a temporary file renamed over dst, mode kept.
func copyFile(src, dst string) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	info, err := in.Stat()
	if err != nil {
		return err
	}
	tmp := dst + ".tmp"
	out, err := os.OpenFile(tmp, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, info.Mode().Perm())
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		out.Close()
		os.Remove(tmp)
		return err
	}
	if err := out.Close(); err != nil {
		os.Remove(tmp)
		return err
	}
	return os.Rename(tmp, dst)
}

// UpgradeStarts is how many times a binary installed by daemon.upgrade may start without
// reaching NetStudio: at the next start the previous binary is restored.
const UpgradeStarts = 3

// UpgradeMarker is the file that says the binary at bin was installed by daemon.upgrade and has
// not reached NetStudio yet: "<sha256 of the binary> <starts>".
func UpgradeMarker(bin string) string {
	return bin + ".upgrade"
}

// MarkUpgrade puts the binary at bin, just installed by daemon.upgrade, on probation.
func MarkUpgrade(bin string) error {
	sum, err := fileSHA256(bin)
	if err != nil {
		return err
	}
	return os.WriteFile(UpgradeMarker(bin), []byte(sum+" 0\n"), 0o600)
}

// ConfirmUpgrade ends the probation of bin: the new daemon reached NetStudio.
func ConfirmUpgrade(bin string) error {
	err := os.Remove(UpgradeMarker(bin))
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	return err
}

// CheckUpgrade runs at each start of the daemon. Without a probation it does nothing. Else it
// counts the start; past UpgradeStarts it copies <bin>.prev over bin, ends the probation and
// returns restored: the caller exits and systemd starts the previous daemon. A marker of another
// binary (reinstalled by hand since) is removed. starts is the start counted (0 without a
// probation).
func CheckUpgrade(bin string) (starts int, restored bool, err error) {
	data, err := os.ReadFile(UpgradeMarker(bin))
	if errors.Is(err, os.ErrNotExist) {
		return 0, false, nil
	}
	if err != nil {
		return 0, false, err
	}
	fields := strings.Fields(string(data))
	sum, err := fileSHA256(bin)
	if err != nil {
		return 0, false, err
	}
	if len(fields) != 2 || fields[0] != sum {
		return 0, false, ConfirmUpgrade(bin)
	}
	starts, _ = strconv.Atoi(fields[1])
	starts++
	if starts <= UpgradeStarts {
		return starts, false, os.WriteFile(UpgradeMarker(bin), []byte(fmt.Sprintf("%s %d\n", sum, starts)), 0o600)
	}
	if err := copyFile(bin+".prev", bin); err != nil {
		return starts, false, fmt.Errorf("cannot restore %s.prev: %w", filepath.Base(bin), err)
	}
	return starts, true, ConfirmUpgrade(bin)
}

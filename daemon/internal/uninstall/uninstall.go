// Package uninstall removes a daemon installed by install/daemon.sh: the
// systemd unit, the binary, /etc/netstudio-daemon and the working files of <data_dir> (image
// downloads, folders of the labs no longer on the host), and what is left of an install made
// before the agent was renamed the daemon (netstudio-agent unit, binary and folders).
// Docker, containerlab and the labs on the host are left as they are: the folder of a lab
// whose containers are still there is kept, since containerlab needs it to destroy that lab.
package uninstall

import (
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
)

// Paths of a host installation, as install/daemon.sh writes them.
const (
	UnitName   = "netstudio-daemon.service"
	UnitPath   = "/etc/systemd/system/" + UnitName
	BinaryPath = "/usr/local/bin/netstudio-daemon"
	ConfigDir  = "/etc/netstudio-daemon"
)

// Paths of an install made before the rename (netstudio-agent). daemon.sh --upgrade moves
// them and leaves LegacyDataDir as a symlink to the new data folder, so that running labs keep
// the topology paths of their containerlab labels.
const (
	LegacyUnitName   = "netstudio-agent.service"
	LegacyUnitPath   = "/etc/systemd/system/" + LegacyUnitName
	LegacyBinaryPath = "/usr/local/bin/netstudio-agent"
	LegacyConfigDir  = "/etc/netstudio-agent"
	LegacyDataDir    = "/var/lib/netstudio-agent"
)

// Systemctl runs systemctl with args. Behind a function so that tests run without systemd.
type Systemctl func(ctx context.Context, args ...string) error

// RealSystemctl runs systemctl from the PATH, its output going to out.
func RealSystemctl(out io.Writer) Systemctl {
	return func(ctx context.Context, args ...string) error {
		cmd := exec.CommandContext(ctx, "systemctl", args...)
		cmd.Stdout, cmd.Stderr = out, out
		return cmd.Run()
	}
}

// LabsPresent returns the names of the containerlab labs that still have containers on the
// host (the "containerlab" label). Behind a function so that tests run without Docker.
type LabsPresent func(ctx context.Context) (map[string]bool, error)

// Uninstaller removes the daemon. Root prefixes every path (empty on a host, a temporary
// folder in tests). DataDir is the data_dir of config.yaml (nothing removed there when empty);
// LabsPresent tells which lab folders to keep (nil or failing: every lab folder is kept).
type Uninstaller struct {
	Root        string
	Systemctl   Systemctl
	Out         io.Writer
	DataDir     string
	LabsPresent LabsPresent
}

func (u *Uninstaller) path(p string) string {
	if u.Root == "" {
		return p
	}
	return filepath.Join(u.Root, p)
}

func (u *Uninstaller) say(format string, args ...any) {
	fmt.Fprintf(u.Out, "uninstall: "+format+"\n", args...)
}

// Run stops and disables the service, then removes the unit, the configuration folder (with
// the credential) and the binary, new and legacy names alike. It goes on after a failed step
// and returns every error joined, so that a second run finishes what the first one could not.
func (u *Uninstaller) Run(ctx context.Context) error {
	var errs []error
	reload := false
	for _, unit := range []struct{ name, path string }{{UnitName, UnitPath}, {LegacyUnitName, LegacyUnitPath}} {
		removed, err := u.removeUnit(ctx, unit.name, unit.path, unit.name == UnitName)
		reload = reload || removed
		errs = append(errs, err)
	}
	if reload {
		if err := u.Systemctl(ctx, "daemon-reload"); err != nil {
			errs = append(errs, fmt.Errorf("systemctl daemon-reload: %w", err))
		}
	}
	errs = append(errs, u.cleanData(ctx, u.DataDir)...)
	errs = append(errs, u.cleanLegacyData(ctx)...)
	errs = append(errs, u.remove(u.path(ConfigDir), "configuration and credential"))
	errs = append(errs, u.remove(u.path(BinaryPath), "binary"))
	// An install made before the rename: silent when absent, as on most hosts.
	if exists(u.path(LegacyConfigDir)) {
		errs = append(errs, u.remove(u.path(LegacyConfigDir), "legacy configuration and credential"))
	}
	if exists(u.path(LegacyBinaryPath)) {
		errs = append(errs, u.remove(u.path(LegacyBinaryPath), "legacy binary"))
	}
	if err := errors.Join(errs...); err != nil {
		return err
	}
	u.say("done: the daemon is removed; Docker, containerlab and the labs are untouched")
	return nil
}

// removeUnit stops, disables and removes one unit file; it reports whether a unit was there.
// A missing unit is said only when sayMissing (the legacy unit is absent on most hosts).
func (u *Uninstaller) removeUnit(ctx context.Context, name, path string, sayMissing bool) (bool, error) {
	unit := u.path(path)
	if !exists(unit) {
		if sayMissing {
			u.say("no %s", unit)
		}
		return false, nil
	}
	// disable --now stops the daemon, which leaves the containers of its labs running.
	if err := u.Systemctl(ctx, "disable", "--now", name); err != nil {
		u.say("could not stop %s (%v), removing it anyway", name, err)
	} else {
		u.say("stopped and disabled %s", name)
	}
	// Forget a failed state, if any (is-failed --quiet prints nothing).
	if u.Systemctl(ctx, "is-failed", "--quiet", name) == nil {
		_ = u.Systemctl(ctx, "reset-failed", name)
	}
	if err := os.Remove(unit); err != nil {
		return true, fmt.Errorf("remove %s: %w", unit, err)
	}
	u.say("removed %s", unit)
	return true, nil
}

// cleanLegacyData handles /var/lib/netstudio-agent. The symlink an upgrade leaves goes once
// its target is gone (a kept lab folder keeps it, so that containerlab still finds the lab
// under its old path); a real folder (an install never upgraded) is cleaned like data_dir.
func (u *Uninstaller) cleanLegacyData(ctx context.Context) []error {
	legacy := u.path(LegacyDataDir)
	info, err := os.Lstat(legacy)
	if err != nil {
		return nil
	}
	if info.Mode()&fs.ModeSymlink == 0 {
		if filepath.Clean(u.DataDir) == LegacyDataDir {
			return nil // already cleaned as data_dir
		}
		return u.cleanData(ctx, LegacyDataDir)
	}
	if _, err := os.Stat(legacy); err == nil {
		u.say("kept the link %s: lab folders are kept behind it", legacy)
		return nil
	}
	if err := os.Remove(legacy); err != nil {
		return []error{fmt.Errorf("remove the link %s: %w", legacy, err)}
	}
	u.say("removed the link %s", legacy)
	return nil
}

// cleanData removes from the data folder dir the image downloads and the folders of the labs
// that have no container left, then dir itself when nothing is kept in it. A lab still on the host keeps its
// folder, and the output says so.
func (u *Uninstaller) cleanData(ctx context.Context, dir string) []error {
	if dir == "" {
		return nil
	}
	dataDir := u.path(dir)
	if !exists(dataDir) {
		u.say("no %s", dataDir)
		return nil
	}
	errs := []error{u.remove(filepath.Join(dataDir, "images"), "image downloads")}
	labsDir := filepath.Join(dataDir, "labs")
	entries, err := os.ReadDir(labsDir)
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		errs = append(errs, fmt.Errorf("read %s: %w", labsDir, err))
	}
	if len(entries) > 0 {
		present, err := u.labsPresent(ctx)
		if err != nil {
			u.say("kept the lab folders in %s: cannot tell which labs are still on the host (%v)", labsDir, err)
		}
		for _, entry := range entries {
			if err != nil {
				break
			}
			name := entry.Name()
			if present[name] {
				u.say("kept the folder of lab %s (%s): its containers are still on the host; "+
					"containerlab needs it to destroy the lab", name, filepath.Join(labsDir, name))
				continue
			}
			errs = append(errs, u.remove(filepath.Join(labsDir, name), "folder of lab "+name))
		}
	}
	// Only empty folders go: os.Remove refuses a folder that still holds a kept lab.
	for _, dir := range []string{labsDir, dataDir} {
		if err := os.Remove(dir); err == nil {
			u.say("removed %s", dir)
		}
	}
	return errs
}

func (u *Uninstaller) labsPresent(ctx context.Context) (map[string]bool, error) {
	if u.LabsPresent == nil {
		return nil, errors.New("no Docker access")
	}
	return u.LabsPresent(ctx)
}

func (u *Uninstaller) remove(path, what string) error {
	if !exists(path) {
		u.say("no %s", path)
		return nil
	}
	// The running binary can remove its own file on Linux: the process keeps its inode.
	if err := os.RemoveAll(path); err != nil {
		return fmt.Errorf("remove the %s %s: %w", what, path, err)
	}
	u.say("removed the %s %s", what, path)
	return nil
}

func exists(path string) bool {
	_, err := os.Lstat(path)
	return !errors.Is(err, fs.ErrNotExist)
}

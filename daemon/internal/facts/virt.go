package facts

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// What the host is, for the host checks: a lab
// host must be a virtual machine or a physical server, not a container, and VM-based images
// (vrnetlab) need /dev/kvm.

// initialUIDMap is /proc/self/uid_map outside any user namespace: every uid maps to itself.
const initialUIDMap = "0 0 4294967295"

// detectVirtTimeout bounds one run of systemd-detect-virt.
const detectVirtTimeout = 5 * time.Second

// readVirt fills the virtualization facts: the kind of virtualization (cached: it cannot change
// while the daemon runs), whether the daemon runs in a user namespace and whether /dev/kvm exists.
func (p *Proc) readVirt(ctx context.Context, facts *SystemFacts) {
	p.mu.Lock()
	if !p.virtRead {
		if p.DetectVirt != nil {
			p.virt = p.DetectVirt(ctx)
		}
		p.virtRead = true
	}
	facts.Virtualization = p.virt
	p.mu.Unlock()
	if data, err := os.ReadFile(filepath.Join(p.Root, "self", "uid_map")); err == nil {
		userns := parseUIDMap(string(data))
		facts.UserNamespace = &userns
	}
	if p.KVMPath != "" {
		_, err := os.Stat(p.KVMPath)
		kvm := err == nil
		facts.KVM = &kvm
	}
	facts.InotifyInstances = readUint(filepath.Join(p.Root, "sys", "fs", "inotify", "max_user_instances"))
	facts.InotifyWatches = readUint(filepath.Join(p.Root, "sys", "fs", "inotify", "max_user_watches"))
}

// readUint returns the number a /proc/sys file holds, or nil when it cannot be read.
func readUint(path string) *uint64 {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	n, err := strconv.ParseUint(strings.TrimSpace(string(data)), 10, 64)
	if err != nil {
		return nil
	}
	return &n
}

// parseUIDMap reports whether a /proc/self/uid_map is the one of a user namespace: anything but
// the identity map of the initial namespace (an unprivileged LXC container reads
// "0 100000 65536").
func parseUIDMap(data string) bool {
	return strings.Join(strings.Fields(data), " ") != initialUIDMap
}

// DetectVirt returns what systemd-detect-virt prints ("none", "kvm", "lxc", "docker"...), or,
// when it cannot run, the container type systemd writes to /run/systemd/container. Empty when
// neither says anything.
func DetectVirt(ctx context.Context) string {
	ctx, cancel := context.WithTimeout(ctx, detectVirtTimeout)
	defer cancel()
	// systemd-detect-virt exits 1 when it finds no virtualization, printing "none".
	out, _ := exec.CommandContext(ctx, "systemd-detect-virt").Output()
	if virt := strings.TrimSpace(string(out)); virt != "" {
		return virt
	}
	return readContainerFile("/run/systemd/container")
}

// readContainerFile returns the first line of path, or "" when it cannot be read.
func readContainerFile(path string) string {
	data, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	line, _, _ := strings.Cut(string(data), "\n")
	return strings.TrimSpace(line)
}

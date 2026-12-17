// Package facts gathers what the daemon reports about its host: CPU, memory, disk, kernel and
// Docker. The system side reads /proc and statfs on Linux; System is an
// interface so that tests and other platforms use a fake.
package facts

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
)

// SystemFacts is what the operating system tells about the host. A nil pointer or an empty
// string is a fact that could not be read.
type SystemFacts struct {
	CPUCount         int
	CPUPercent       *float64
	MemoryTotalBytes *uint64
	MemoryFreeBytes  *uint64
	DiskTotalBytes   *uint64
	DiskFreeBytes    *uint64
	Kernel           string
	// Virtualization, UserNamespace and KVM tell whether lab containers and VM-based images
	// can run (virt.go).
	Virtualization string
	UserNamespace  *bool
	KVM            *bool
	// InotifyInstances and InotifyWatches are the inotify limits of the kernel (Cisco XRd).
	InotifyInstances *uint64
	InotifyWatches   *uint64
}

// System reads the system facts.
type System interface {
	Read(ctx context.Context) SystemFacts
}

// Collector builds the report sent at enrollment, with each heartbeat and as the result of a
// host.facts job.
type Collector struct {
	Docker        docker.Client
	System        System
	DaemonVersion string
	ClabVersion   string
	// Isolation is the check that lab isolation can work; nil reports nothing about it.
	Isolation *Isolation
}

// checksLabID: lab.destroy of this daemon checks its lab_id (api.Facts.DestroyChecksLabID).
var checksLabID = true

// Report reads the system and Docker facts. Docker not answering is a fact (docker_ok false
// and docker_error), not an error: NetStudio then shows the host in error. So is
// lab isolation that cannot work (isolation_ok false and isolation_error), checked while
// Docker answers.
func (c *Collector) Report(ctx context.Context) api.Report {
	sys := c.System.Read(ctx)
	facts := &api.Facts{
		CPUPercent:       sys.CPUPercent,
		MemoryTotalBytes: sys.MemoryTotalBytes,
		MemoryFreeBytes:  sys.MemoryFreeBytes,
		DiskTotalBytes:   sys.DiskTotalBytes,
		DiskFreeBytes:    sys.DiskFreeBytes,
		Kernel:           sys.Kernel,
		Virtualization:   sys.Virtualization,
		UserNamespace:    sys.UserNamespace,
		KVM:              sys.KVM,
		InotifyInstances: sys.InotifyInstances,
		InotifyWatches:   sys.InotifyWatches,
		// What this daemon does with the jobs, not a fact of the host (api.Facts).
		DestroyChecksLabID: &checksLabID,
	}
	if sys.CPUCount > 0 {
		facts.CPUCount = &sys.CPUCount
	}
	report := api.Report{DaemonVersion: c.DaemonVersion, ClabVersion: c.ClabVersion, Facts: facts}
	dockerVersion, err := c.Docker.Version(ctx)
	ok := err == nil
	facts.DockerOK = &ok
	if ok {
		report.DockerVersion = dockerVersion
	} else {
		facts.DockerError = err.Error()
	}
	if ok && c.Isolation != nil {
		if known, why := c.Isolation.Result(ctx); known {
			isolated := why == nil
			facts.IsolationOK = &isolated
			if why != nil {
				facts.IsolationError = why.Error()
			}
		}
	}
	return report
}

// Proc reads the system facts from a /proc tree and statfs.
type Proc struct {
	// Root is the /proc folder (tests point it to a fixture).
	Root string
	// DiskPath is the filesystem whose size is reported: Docker's data root.
	DiskPath string
	// Window is how long the first CPU sample lasts; later ones cover the time since the
	// previous call (about one heartbeat).
	Window time.Duration
	// KVMPath is the KVM device whose presence is reported; empty reports nothing.
	KVMPath string
	// DetectVirt names the virtualization of the host, read once; nil reports nothing.
	DetectVirt func(ctx context.Context) string

	mu       sync.Mutex
	last     *cpuSample
	virt     string
	virtRead bool
}

// NewProc returns the reader of the real host: /proc, and /var/lib/docker (or / when Docker
// keeps its data elsewhere).
func NewProc() *Proc {
	disk := "/var/lib/docker"
	if _, err := os.Stat(disk); err != nil {
		disk = "/"
	}
	return &Proc{
		Root: "/proc", DiskPath: disk, Window: 250 * time.Millisecond,
		KVMPath: "/dev/kvm", DetectVirt: DetectVirt,
	}
}

// Read returns what can be read; a missing source leaves its facts out.
func (p *Proc) Read(ctx context.Context) SystemFacts {
	facts := SystemFacts{CPUCount: runtime.NumCPU()}
	if data, err := os.ReadFile(filepath.Join(p.Root, "sys", "kernel", "osrelease")); err == nil {
		facts.Kernel = strings.TrimSpace(string(data))
	}
	if data, err := os.ReadFile(filepath.Join(p.Root, "meminfo")); err == nil {
		facts.MemoryTotalBytes, facts.MemoryFreeBytes = parseMeminfo(string(data))
	}
	if total, free, err := diskUsage(p.DiskPath); err == nil {
		facts.DiskTotalBytes, facts.DiskFreeBytes = &total, &free
	}
	facts.CPUPercent = p.cpuPercent(ctx)
	p.readVirt(ctx, &facts)
	return facts
}

// cpuPercent compares two /proc/stat samples: the previous call's and now.
func (p *Proc) cpuPercent(ctx context.Context) *float64 {
	p.mu.Lock()
	defer p.mu.Unlock()
	now, err := p.sampleCPU()
	if err != nil {
		return nil
	}
	prev := p.last
	if prev == nil {
		prev = &now
		if api.Sleep(ctx, p.Window) != nil {
			return nil
		}
		if now, err = p.sampleCPU(); err != nil {
			return nil
		}
	}
	p.last = &now
	return now.percentSince(*prev)
}

func (p *Proc) sampleCPU() (cpuSample, error) {
	data, err := os.ReadFile(filepath.Join(p.Root, "stat"))
	if err != nil {
		return cpuSample{}, err
	}
	return parseStat(string(data))
}

// cpuSample is the first line of /proc/stat: total and idle jiffies.
type cpuSample struct {
	total uint64
	idle  uint64
}

// percentSince returns the busy share between two samples, rounded to 0.1, or nil when no
// time passed.
func (s cpuSample) percentSince(prev cpuSample) *float64 {
	if s.total <= prev.total {
		return nil
	}
	busy := 1 - float64(s.idle-prev.idle)/float64(s.total-prev.total)
	percent := float64(int(busy*1000+0.5)) / 10
	return &percent
}

// parseStat reads the aggregate "cpu" line of /proc/stat. Idle time is idle plus iowait.
func parseStat(data string) (cpuSample, error) {
	for _, line := range strings.Split(data, "\n") {
		fields := strings.Fields(line)
		if len(fields) < 5 || fields[0] != "cpu" {
			continue
		}
		var sample cpuSample
		for i, field := range fields[1:] {
			value, err := strconv.ParseUint(field, 10, 64)
			if err != nil {
				return cpuSample{}, fmt.Errorf("/proc/stat: %w", err)
			}
			// Guest times (fields 9 and 10) are already counted in user and nice.
			if i >= 8 {
				break
			}
			sample.total += value
			if i == 3 || i == 4 {
				sample.idle += value
			}
		}
		return sample, nil
	}
	return cpuSample{}, errors.New("/proc/stat has no cpu line")
}

// parseMeminfo returns MemTotal and MemAvailable (MemFree on old kernels), in bytes.
func parseMeminfo(data string) (total, free *uint64) {
	values := map[string]uint64{}
	for _, line := range strings.Split(data, "\n") {
		fields := strings.Fields(line)
		if len(fields) < 2 {
			continue
		}
		value, err := strconv.ParseUint(fields[1], 10, 64)
		if err != nil {
			continue
		}
		if len(fields) > 2 && fields[2] == "kB" {
			value *= 1024
		}
		values[strings.TrimSuffix(fields[0], ":")] = value
	}
	pick := func(keys ...string) *uint64 {
		for _, key := range keys {
			if value, ok := values[key]; ok {
				return &value
			}
		}
		return nil
	}
	return pick("MemTotal"), pick("MemAvailable", "MemFree")
}

// Fake is a System for tests.
type Fake struct {
	Facts SystemFacts
}

// Read returns the fake facts.
func (f *Fake) Read(context.Context) SystemFacts {
	return f.Facts
}

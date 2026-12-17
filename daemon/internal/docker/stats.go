package docker

import (
	"context"
	"net/http"
	"net/url"
)

// ContainerStats is one reading of the resource use of a container (GET
// /containers/<id>/stats, one shot, no stream). CPU times are counters: the CPU percent comes
// from two readings (stats.Collector).
type ContainerStats struct {
	// CPUTotal is the CPU time the container used since it started, in ns.
	CPUTotal uint64
	// SystemCPU is the CPU time of the host, every core, in ns (Docker's system_cpu_usage).
	SystemCPU uint64
	// OnlineCPUs is the number of cores of the host (at least 1).
	OnlineCPUs int
	// MemoryUsed is the memory use as docker stats shows it: usage minus the inactive file
	// cache.
	MemoryUsed uint64
	// MemoryLimit is the memory limit of the container (the host memory without a limit).
	MemoryLimit uint64
}

// ContainerStats reads the resource use of a running container once (ErrNotFound when it is
// gone). one-shot=true skips the second reading Docker would otherwise wait a second for.
func (s *Socket) ContainerStats(ctx context.Context, id string) (ContainerStats, error) {
	var raw struct {
		CPUStats struct {
			CPUUsage struct {
				TotalUsage  uint64   `json:"total_usage"`
				PercpuUsage []uint64 `json:"percpu_usage"`
			} `json:"cpu_usage"`
			SystemCPUUsage uint64 `json:"system_cpu_usage"`
			OnlineCPUs     int    `json:"online_cpus"`
		} `json:"cpu_stats"`
		MemoryStats struct {
			Usage uint64            `json:"usage"`
			Limit uint64            `json:"limit"`
			Stats map[string]uint64 `json:"stats"`
		} `json:"memory_stats"`
	}
	path := "/containers/" + url.PathEscape(id) + "/stats?stream=false&one-shot=true"
	if err := s.labCall(ctx, "container stats", http.MethodGet, path, nil, &raw); err != nil {
		return ContainerStats{}, err
	}
	online := raw.CPUStats.OnlineCPUs
	if online <= 0 {
		online = len(raw.CPUStats.CPUUsage.PercpuUsage)
	}
	if online <= 0 {
		online = 1
	}
	return ContainerStats{
		CPUTotal:    raw.CPUStats.CPUUsage.TotalUsage,
		SystemCPU:   raw.CPUStats.SystemCPUUsage,
		OnlineCPUs:  online,
		MemoryUsed:  memoryUsed(raw.MemoryStats.Usage, raw.MemoryStats.Stats),
		MemoryLimit: raw.MemoryStats.Limit,
	}, nil
}

// memoryUsed is the docker stats figure: usage minus the inactive file cache
// (total_inactive_file with cgroup v1, inactive_file with cgroup v2).
func memoryUsed(usage uint64, stats map[string]uint64) uint64 {
	for _, key := range []string{"total_inactive_file", "inactive_file"} {
		if v, ok := stats[key]; ok && v < usage {
			return usage - v
		}
	}
	return usage
}

// Package stats reads the resource use of the containerlab containers of the host for the
// resource history of NetStudio (POST /stats): CPU and memory of each running
// lab container, one Docker stats call per container, no stream.
package stats

import (
	"context"
	"fmt"
	"math"
	"sort"
	"sync"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
)

// Labels containerlab puts on the lab containers.
const (
	labelClabLab  = "containerlab"
	labelClabNode = "clab-node-name"
)

// Source is what the collector needs from Docker (docker.Socket has it).
type Source interface {
	ContainerList(ctx context.Context, labels map[string]string) ([]docker.Container, error)
	ContainerStats(ctx context.Context, id string) (docker.ContainerStats, error)
}

// Collector reads the stats; it keeps the previous reading of each container, as the CPU
// percent is the CPU time used between two readings. Safe for one caller at a time.
type Collector struct {
	Docker Source

	mu   sync.Mutex
	prev map[string]docker.ContainerStats
}

// Collect returns the use of every running containerlab container, sorted by lab and node.
// A container whose stats cannot be read (gone meanwhile) is left out; an error means the
// containers could not be listed.
func (c *Collector) Collect(ctx context.Context) (api.StatsReport, error) {
	containers, err := c.Docker.ContainerList(ctx, map[string]string{labelClabLab: ""})
	if err != nil {
		return api.StatsReport{}, fmt.Errorf("list the lab containers: %w", err)
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	report := api.StatsReport{Containers: []api.ContainerStat{}}
	current := map[string]docker.ContainerStats{}
	for _, ctr := range containers {
		if ctr.State != "running" {
			continue
		}
		reading, err := c.Docker.ContainerStats(ctx, ctr.ID)
		if err != nil {
			if ctx.Err() != nil {
				return api.StatsReport{}, ctx.Err()
			}
			// Gone since the list, or not answering: it must not hide the others.
			continue
		}
		current[ctr.ID] = reading
		node := ctr.Labels[labelClabNode]
		if node == "" {
			node = ctr.Name
		}
		stat := api.ContainerStat{
			ID:               ctr.ID,
			Name:             ctr.Name,
			Lab:              ctr.Labels[labelClabLab],
			Node:             node,
			MemoryBytes:      reading.MemoryUsed,
			MemoryLimitBytes: reading.MemoryLimit,
		}
		if before, ok := c.prev[ctr.ID]; ok {
			stat.CPUPercent = cpuPercent(before, reading)
		}
		report.Containers = append(report.Containers, stat)
	}
	c.prev = current
	sort.Slice(report.Containers, func(i, j int) bool {
		a, b := report.Containers[i], report.Containers[j]
		if a.Lab != b.Lab {
			return a.Lab < b.Lab
		}
		return a.Node < b.Node
	})
	return report, nil
}

// cpuPercent is the docker stats formula between two readings: the container CPU time over
// the host CPU time, times the cores, in percent of one core. nil when the counters went back
// (container restarted) or did not move.
func cpuPercent(before, after docker.ContainerStats) *float64 {
	if after.CPUTotal < before.CPUTotal || after.SystemCPU <= before.SystemCPU {
		return nil
	}
	used := float64(after.CPUTotal - before.CPUTotal)
	system := float64(after.SystemCPU - before.SystemCPU)
	value := math.Round(used/system*float64(after.OnlineCPUs)*100*100) / 100
	return &value
}

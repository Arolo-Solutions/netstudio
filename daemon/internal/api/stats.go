package api

import (
	"context"
	"net/http"
)

// StatsReport is the body of POST /stats: the resource use of the containerlab
// containers of the host, sent every minute. NetStudio keeps it as node samples.
type StatsReport struct {
	Containers []ContainerStat `json:"containers"`
}

// ContainerStat is the resource use of one running containerlab container. CPUPercent is
// the share of one core used since the previous report (100 is one full core, as docker
// stats shows it); nil in the first report of a container, which has no previous reading.
// MemoryBytes is the memory used, MemoryLimitBytes its limit (0 when unknown).
type ContainerStat struct {
	ID               string   `json:"id"`
	Name             string   `json:"name"`
	Lab              string   `json:"lab"`
	Node             string   `json:"node"`
	CPUPercent       *float64 `json:"cpu_percent,omitempty"`
	MemoryBytes      uint64   `json:"memory_bytes"`
	MemoryLimitBytes uint64   `json:"memory_limit_bytes,omitempty"`
}

// SendStats posts the resource use of the lab containers (POST /stats). Not retried: the
// next report comes a minute later.
func (c *Client) SendStats(ctx context.Context, report StatsReport) error {
	return c.call(ctx, call{method: http.MethodPost, path: "/stats", body: report})
}

// SendReadiness posts the health and SSH probe of the lab containers (POST /readiness). Not
// retried: the next report comes 30 s later, or with the inventory.
func (c *Client) SendReadiness(ctx context.Context, report ReadinessReport) error {
	return c.call(ctx, call{method: http.MethodPost, path: "/readiness", body: report})
}

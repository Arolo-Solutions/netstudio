//go:build linux

package clab

import (
	"context"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"time"

	clabcore "github.com/srl-labs/containerlab/core"
	clabruntime "github.com/srl-labs/containerlab/runtime"
	clabtypes "github.com/srl-labs/containerlab/types"
	"github.com/vishvananda/netns"
)

// netnsDir is where named netns live (ip netns, vishvananda/netns).
const netnsDir = "/run/netns"

// Library runs labs with the containerlab library and the Docker runtime.
type Library struct {
	// Timeout bounds each runtime call of containerlab (default 2 min).
	Timeout time.Duration
}

func (l Library) load(topo string, opts ...clabcore.ClabOption) (*clabcore.CLab, error) {
	timeout := l.Timeout
	if timeout <= 0 {
		timeout = 2 * time.Minute
	}
	base := []clabcore.ClabOption{
		clabcore.WithTimeout(timeout),
		clabcore.WithRuntime("docker", &clabruntime.RuntimeConfig{Timeout: timeout}),
		clabcore.WithTopoPath(topo, nil),
	}
	return clabcore.NewContainerLab(append(base, opts...)...)
}

// Deploy deploys the topology.
func (l Library) Deploy(ctx context.Context, topo string) error {
	lab, err := l.load(topo)
	if err != nil {
		return err
	}
	opts, err := clabcore.NewDeployOptions(0)
	if err != nil {
		return err
	}
	_, err = lab.Deploy(ctx, opts)
	return err
}

// Destroy destroys the lab with cleanup, without the bind path check, and keeps the
// management network: a lab bridge has no containerlab label (containerlab leaves it, the
// daemon removes it), and an external network is shared and must stay even when
// containerlab created it once for a lab started by hand.
func (l Library) Destroy(ctx context.Context, topo string) error {
	lab, err := l.load(topo, clabcore.WithSkippedBindsPathsCheck())
	if err != nil {
		return fmt.Errorf("%w: %w", ErrLoad, err)
	}
	return lab.Destroy(ctx, clabcore.WithDestroyCleanup(), clabcore.WithDestroyKeepMgmtNet())
}

// DestroyKeep destroys the lab of a topology file written by hand without cleanup, so that
// the files next to the topology stay, and keeps the management network (it may be an external
// network, or the one of other labs): `containerlab destroy -t <file>`.
func (l Library) DestroyKeep(ctx context.Context, topo string) error {
	lab, err := l.load(topo, clabcore.WithSkippedBindsPathsCheck())
	if err != nil {
		return err
	}
	return lab.Destroy(ctx, clabcore.WithDestroyKeepMgmtNet())
}

// DestroyNodes destroys the nodes of the list only: containerlab's destroy with a node filter,
// without cleanup (the lab folder stays) and keeping the management network.
func (l Library) DestroyNodes(ctx context.Context, topo string, nodes []string) error {
	lab, err := l.load(topo, clabcore.WithSkippedBindsPathsCheck())
	if err != nil {
		return err
	}
	return lab.Destroy(ctx, clabcore.WithDestroyNodeFilter(nodes), clabcore.WithDestroyKeepMgmtNet())
}

// PlanApply is the dry run of a deploy over the deployed lab.
func (l Library) PlanApply(ctx context.Context, topo string) (Plan, error) {
	lab, err := l.load(topo)
	if err != nil {
		return Plan{}, err
	}
	opts, err := clabcore.NewDeployOptions(0)
	if err != nil {
		return Plan{}, err
	}
	result, err := lab.Deploy(ctx, opts.SetDryRun(true))
	if err != nil {
		return Plan{}, err
	}
	if result == nil || result.Apply == nil {
		return Plan{}, errors.New("containerlab gave no plan: the lab is not deployed")
	}
	a := result.Apply
	return Plan{
		Added: a.AddedNodes, Deleted: a.DeletedNodes, Recreated: a.RecreatedNodes,
		Started: a.StartedNodes, Restarted: a.RestartedNodes,
	}, nil
}

// Apply deploys over the deployed lab: containerlab creates the nodes without a container.
func (l Library) Apply(ctx context.Context, topo string) error {
	return l.Deploy(ctx, topo)
}

// StopNodes is lab.StopNodes (pause).
func (l Library) StopNodes(ctx context.Context, topo string, nodes []string) error {
	lab, err := l.load(topo)
	if err != nil {
		return err
	}
	return lab.StopNodes(ctx, nodes)
}

// StartNodes is lab.StartNodes (resume).
func (l Library) StartNodes(ctx context.Context, topo string, nodes []string) error {
	lab, err := l.load(topo)
	if err != nil {
		return err
	}
	return lab.StartNodes(ctx, nodes)
}

// RestartNode is lab.RestartNodes of one node, plus the links that are gone
// (relink_linux.go).
func (l Library) RestartNode(ctx context.Context, topo string, node string) (Restart, error) {
	lab, err := l.load(topo)
	if err != nil {
		return Restart{}, err
	}
	return restartNode(ctx, lab, node)
}

// saveTimeout bounds the save action of one node (SR Linux takes about 1 s).
const saveTimeout = 2 * time.Minute

// SaveConfigs runs node.SaveConfig node by node on a fresh CLab, signed in with
// logins[node] when given instead of the credentials of the topology file.
func (l Library) SaveConfigs(ctx context.Context, topo string, nodes []string, logins map[string]Login) ([]Saved, error) {
	lab, err := l.load(topo)
	if err != nil {
		return nil, err
	}
	out := make([]Saved, 0, len(nodes))
	for _, name := range nodes {
		s := Saved{Node: name}
		node, ok := lab.Nodes[name]
		if !ok {
			s.Err = fmt.Errorf("the topology has no node %q", name)
			out = append(out, s)
			continue
		}
		cfg := node.Config()
		s.LabDir = cfg.LabDir
		if login, ok := logins[name]; ok {
			cfg.Credentials = clabtypes.NodeCredentials{Username: login.Username, Password: login.Password}
		}
		if err := prepareSave(cfg.LabDir, node); err != nil {
			s.Err = err
			out = append(out, s)
			continue
		}
		nodeCtx, cancel := context.WithTimeout(ctx, saveTimeout)
		res, err := node.SaveConfig(nodeCtx)
		cancel()
		switch {
		case err != nil:
			s.Err = err
		case res != nil:
			s.Path = res.ConfigPath
		}
		out = append(out, s)
	}
	return out, nil
}

// DeleteNetns removes the named netns; a missing one is not an error.
func (Library) DeleteNetns(name string) (bool, error) {
	if _, err := os.Stat(filepath.Join(netnsDir, name)); errors.Is(err, fs.ErrNotExist) {
		return false, nil
	}
	return true, netns.DeleteNamed(name)
}

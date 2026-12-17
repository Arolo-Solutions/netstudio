package jobs

import (
	"context"
	"fmt"
	"path/filepath"
	"strings"
	"time"

	"gopkg.in/yaml.v3"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/clab"
	"netstudio/daemon/internal/docker"
)

// LabDestroyUnmanaged destroys a lab started by hand, for "Manage and restart". It is
// the only job that touches a lab NetStudio did not deploy, and the server queues it only on
// an explicit confirmation of the user.
const LabDestroyUnmanaged = "lab.destroy_unmanaged"

// destroyUnmanagedPayload is the payload of lab.destroy_unmanaged: the containerlab lab, the
// other hand-run labs grouped with it (checked and reported, never destroyed by name) and the
// topology file Manage read (lab.read_topology), which must still be the one the containers
// of the lab name.
type destroyUnmanagedPayload struct {
	Lab          string   `json:"lab"`
	Also         []string `json:"also"`
	TopologyFile string   `json:"topology_file"`
}

// destroyUnmanaged runs lab.destroy_unmanaged: `containerlab destroy -t
// <file>` of a lab started by hand, volumes kept, no cleanup. It refuses, changing nothing,
// when a container of the lab carries a NetStudio label, when the topology file is in the lab
// folders of NetStudio, is not the file the containers name, is gone, or is not the topology
// of that lab; it fails when a container of the group is still there afterwards.
func (l *Labs) destroyUnmanaged(ctx context.Context, job api.Job, out Output) (any, error) {
	var p destroyUnmanagedPayload
	if err := decode(job, &p, &p.Lab); err != nil {
		return nil, err
	}
	names := []string{p.Lab}
	for _, name := range p.Also {
		if !labName.MatchString(name) {
			return nil, fmt.Errorf("%w: lab name %q is not a valid containerlab lab name", ErrInvalidPayload, name)
		}
		names = append(names, name)
	}
	isYAML := strings.HasSuffix(p.TopologyFile, ".yml") || strings.HasSuffix(p.TopologyFile, ".yaml")
	if !filepath.IsAbs(p.TopologyFile) || filepath.Clean(p.TopologyFile) != p.TopologyFile || !isYAML {
		return nil, fmt.Errorf("%w: %q is not the absolute path of a topology file", ErrInvalidPayload, p.TopologyFile)
	}
	unlock, err := l.lock(ctx, p.Lab, out)
	if err != nil {
		return nil, err
	}
	defer unlock()
	start := time.Now()

	out.Progress(10, "checking the lab")
	containers, err := l.groupContainers(ctx, names)
	if err != nil {
		return nil, err
	}
	if len(containers) == 0 {
		out.Log("no container of lab %s is left on the host: nothing to destroy", p.Lab)
		out.Progress(100, "destroyed")
		return DestroyResult{OK: true, Leftovers: []string{}}, nil
	}
	root := l.Dir
	if root == "" {
		root = DefaultLabsDir
	}
	for _, c := range containers {
		for key := range c.Labels {
			if strings.HasPrefix(key, "netstudio.") {
				return nil, fmt.Errorf("%w: container %s carries the NetStudio label %s: it belongs to a lab NetStudio manages, "+
					"not to a lab started by hand", ErrInvalidPayload, c.Name, key)
			}
		}
		if file := c.Labels[labelClabTopo]; file != "" {
			if filepath.Clean(file) != p.TopologyFile {
				return nil, fmt.Errorf("%w: container %s names the topology file %s, not %s",
					ErrInvalidPayload, c.Name, file, p.TopologyFile)
			}
		} else if c.Labels[labelClabLab] == p.Lab {
			return nil, fmt.Errorf("%w: container %s does not name its topology file (label %s)",
				ErrInvalidPayload, c.Name, labelClabTopo)
		}
	}
	if within(root, p.TopologyFile) {
		return nil, fmt.Errorf("%w: %s is in the lab folders of NetStudio (%s)", ErrInvalidPayload, p.TopologyFile, root)
	}
	data, err := readLimited(l.hostPath(p.TopologyFile), MaxTopologyBytes)
	if err != nil {
		return nil, fmt.Errorf("the topology file %s of lab %s: %w", p.TopologyFile, p.Lab, err)
	}
	var t struct {
		Name string `yaml:"name"`
	}
	if err := yaml.Unmarshal(data, &t); err != nil {
		return nil, fmt.Errorf("the topology file %s of lab %s is not valid YAML: %v", p.TopologyFile, p.Lab, err)
	}
	if t.Name != p.Lab {
		return nil, fmt.Errorf("%w: the topology file %s is the one of lab %q, not %q",
			ErrInvalidPayload, p.TopologyFile, t.Name, p.Lab)
	}

	out.Progress(30, "destroying")
	out.Log("containerlab destroy -t %s (lab %s, %d container(s) in the group, volumes kept)",
		p.TopologyFile, p.Lab, len(containers))
	if err := l.Clab.DestroyKeep(ctx, p.TopologyFile); err != nil {
		return nil, fmt.Errorf("containerlab destroy of %s failed: %w", p.Lab, err)
	}

	var leftovers []string
	parked := 0
	for _, c := range containers {
		long := c.Labels[labelClabLong]
		if long == "" {
			long = c.Name
		}
		ns := clab.ParkPrefix + long
		removed, err := l.Clab.DeleteNetns(ns)
		if err != nil {
			leftovers = append(leftovers, fmt.Sprintf("netns %s: %v", ns, err))
		} else if removed {
			parked++
		}
	}
	if parked > 0 {
		out.Log("%d parking netns of paused nodes removed", parked)
	}
	left, err := l.groupContainers(ctx, names)
	if err != nil {
		return nil, err
	}
	if len(left) > 0 {
		var still []string
		for _, c := range left {
			still = append(still, fmt.Sprintf("%s (lab %s)", c.Name, c.Labels[labelClabLab]))
		}
		return nil, fmt.Errorf("lab %s destroyed, but containers of the group are still on the host: %s: "+
			"stop them yourself (`containerlab destroy --name <lab>`)", p.Lab, strings.Join(still, ", "))
	}
	out.Log("lab %s destroyed in %s, its volumes are kept", p.Lab, time.Since(start).Round(100*time.Millisecond))
	out.Progress(100, "destroyed")
	return DestroyResult{OK: len(leftovers) == 0, Leftovers: nonNil(leftovers)}, nil
}

// groupContainers lists the containers of every lab of names.
func (l *Labs) groupContainers(ctx context.Context, names []string) ([]docker.Container, error) {
	var all []docker.Container
	for _, name := range names {
		list, err := l.labContainers(ctx, name)
		if err != nil {
			return nil, err
		}
		all = append(all, list...)
	}
	return all, nil
}

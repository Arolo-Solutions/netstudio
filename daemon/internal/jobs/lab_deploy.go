package jobs

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"net/netip"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/clab"
	"netstudio/daemon/internal/docker"
)

// DeployCleanupTimeout bounds the destroy that follows a failed deploy. It runs even when the
// daemon is stopping, so the stop timeout of the systemd unit must be above it.
const DeployCleanupTimeout = 5 * time.Minute

// deployPayload is the payload of lab.deploy (tests/contract/README.md).
type deployPayload struct {
	LabID int64  `json:"lab_id"`
	Name  string `json:"name"`
	// YAML is the topology NetStudio generated, deployed as is.
	YAML  string        `json:"yaml"`
	Files []deployFile  `json:"files"`
	Net   deployNetwork `json:"network"`
	// Volumes are the app volumes of the lab.
	Volumes []deployVolume `json:"volumes"`
}

// deployFile is a file the topology refers to (a startup configuration), relative to the lab
// folder, its content in base64.
type deployFile struct {
	Path    string `json:"path"`
	Content string `json:"content"`
}

// deployNetwork holds the options of the lab bridge NetStudio decides; its name,
// subnet and gateway come from the mgmt section of the YAML.
type deployNetwork struct {
	// Outbound turns Docker's masquerade on for the lab subnet.
	Outbound bool `json:"outbound"`
	// External: mgmt.network is an existing Docker network of the host (an external
	// management network), used as is: not created, not isolated, never removed.
	// Optional: an older server leaves it out (a lab bridge lab-<name>).
	External bool `json:"external,omitempty"`
}

// deployVolume is an app volume; Recreate removes it first so that it starts empty.
type deployVolume struct {
	ID         int64  `json:"id"`
	DockerName string `json:"docker_name"`
	Recreate   bool   `json:"recreate"`
}

// Volume statuses of a lab.deploy result.
const (
	VolumeCreated  = "created"
	VolumeExisting = "existing"
)

// DeployResult is the result of lab.deploy: the nodes and what happened to each volume.
type DeployResult struct {
	Nodes   []NodeState      `json:"nodes"`
	Volumes []DeployedVolume `json:"volumes"`
}

// DeployedVolume says whether a volume was created (empty) or already there with its data.
type DeployedVolume struct {
	ID         int64  `json:"id"`
	DockerName string `json:"docker_name"`
	Status     string `json:"status"`
}

func (p *deployPayload) check() (topology, error) {
	if p.LabID <= 0 {
		return topology{}, fmt.Errorf("%w: lab_id is missing", ErrInvalidPayload)
	}
	t, err := parseTopology([]byte(p.YAML))
	if err != nil {
		return t, err
	}
	switch {
	case t.Name != p.Name:
		return t, fmt.Errorf("%w: the topology is named %q, the job %q", ErrInvalidPayload, t.Name, p.Name)
	case len(t.Topology.Nodes) == 0:
		return t, fmt.Errorf("%w: the topology has no node", ErrInvalidPayload)
	case t.Mgmt.ExternalAccess == nil || *t.Mgmt.ExternalAccess:
		// containerlab would add DOCKER-USER accept rules that break the isolation.
		return t, fmt.Errorf("%w: the topology must set mgmt.external-access: false", ErrInvalidPayload)
	}
	if _, _, err := t.gateway(); err != nil {
		return t, err
	}
	own := t.networkName(p.Name) == "lab-"+p.Name
	switch {
	case p.Net.External && own:
		return t, fmt.Errorf("%w: an external management network cannot be named lab-%s", ErrInvalidPayload, p.Name)
	case !p.Net.External && !own:
		return t, fmt.Errorf("%w: the lab bridge must be named lab-%s, not %q (an external network sets network.external)",
			ErrInvalidPayload, p.Name, t.networkName(p.Name))
	}
	if _, err := t.hostPorts(); err != nil {
		return t, err
	}
	topoFile := p.Name + ".clab.yml"
	for _, f := range p.Files {
		clean := filepath.Clean(filepath.FromSlash(f.Path))
		if !filepath.IsLocal(clean) || clean == topoFile || strings.HasPrefix(clean, "clab-"+p.Name) {
			return t, fmt.Errorf("%w: file path %q must stay inside the lab folder", ErrInvalidPayload, f.Path)
		}
		if _, err := base64.StdEncoding.DecodeString(f.Content); err != nil {
			return t, fmt.Errorf("%w: file %s is not base64: %v", ErrInvalidPayload, f.Path, err)
		}
	}
	for _, v := range p.Volumes {
		if !volumeName.MatchString(v.DockerName) || v.ID <= 0 {
			return t, fmt.Errorf("%w: volume %q (id %d) is not valid", ErrInvalidPayload, v.DockerName, v.ID)
		}
	}
	return t, nil
}

// deploy runs lab.deploy: check the host ports, destroy what is left of an earlier
// deployment, write the lab folder, create the volumes and the bridge, check the isolation,
// deploy, and report.
func (l *Labs) deploy(ctx context.Context, job api.Job, out Output) (any, error) {
	var p deployPayload
	if err := decode(job, &p, &p.Name); err != nil {
		return nil, err
	}
	t, err := p.check()
	if err != nil {
		return nil, err
	}
	unlock, err := l.lock(ctx, p.Name, out)
	if err != nil {
		return nil, err
	}
	defer unlock()
	start := time.Now()
	network := t.networkName(p.Name)

	out.Progress(5, "checking the host")
	wanted, _ := t.hostPorts() // checked by check()
	if err := l.checkPorts(ctx, p.Name, wanted, out); err != nil {
		return nil, err
	}
	// What is left under the name must be this lab's, or nothing is destroyed.
	if err := l.checkOwner(ctx, p.Name, p.LabID); err != nil {
		return nil, err
	}
	containers, err := l.labContainers(ctx, p.Name)
	if err != nil {
		return nil, err
	}
	if len(containers) > 0 {
		// Deploy reconciles a running lab in place: start from scratch instead.
		out.Log("lab %s still has %d containers: destroying them first", p.Name, len(containers))
		// Lab folder gone (daemon reinstalled): the topology of the job lets containerlab
		// destroy them, as lab.destroy does.
		if err := l.restoreTopology(p.Name, p.YAML, out); err != nil {
			return nil, err
		}
	}
	if leftovers, err := l.teardown(ctx, p.Name, network, out); err != nil {
		return nil, err
	} else if len(leftovers) > 0 {
		return nil, fmt.Errorf("an earlier deployment of lab %s could not be removed: %s",
			p.Name, strings.Join(leftovers, "; "))
	}

	out.Progress(10, "writing the lab folder")
	if err := l.writeLab(p); err != nil {
		return nil, err
	}
	out.Log("topology and %d file(s) written in %s", len(p.Files), l.labDir(p.Name))

	out.Progress(15, "volumes")
	volumes, err := l.ensureVolumes(ctx, p, out)
	if err != nil {
		return nil, err
	}

	out.Progress(25, "management network")
	deployed := func() {}
	if p.Net.External {
		deployed, err = l.useExternalNetwork(ctx, p, t, network, out)
	} else {
		err = l.createNetwork(ctx, p, t, network, out)
	}
	if err != nil {
		return nil, err
	}
	defer deployed()

	out.Progress(30, "deploying")
	out.Log("containerlab deploy of %s (%d nodes, %d links)", p.Name, len(t.Topology.Nodes), len(t.Topology.Links))
	if err := l.Clab.Deploy(ctx, l.topoPath(p.Name)); err != nil {
		out.Log("deploy failed: %v", err)
		deployed() // the cleanup may remove the forwarding rule
		// A failed deploy leaves a half-deployed lab: destroy with cleanup.
		cleanCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), DeployCleanupTimeout)
		defer cancel()
		if leftovers, derr := l.teardown(cleanCtx, p.Name, network, out); derr != nil {
			out.Log("cleanup after the failed deploy: %v", derr)
		} else if len(leftovers) > 0 {
			out.Log("left after the failed deploy: %s", strings.Join(leftovers, "; "))
		}
		return nil, deployError(err)
	}

	out.Progress(90, "reading the nodes")
	states, err := l.nodeStates(ctx, p.Name, t)
	if err != nil {
		return nil, err
	}
	out.Log("lab %s deployed in %s", p.Name, time.Since(start).Round(time.Second))
	logStates(out, states)
	out.Progress(100, "deployed")
	return DeployResult{Nodes: states, Volumes: volumes}, nil
}

// deployError maps the Docker messages of a host port taken during the deploy to
// ErrPortInUse.
func deployError(err error) error {
	msg := err.Error()
	if strings.Contains(msg, "address already in use") || strings.Contains(msg, "port is already allocated") {
		return fmt.Errorf("%w: %v", ErrPortInUse, err)
	}
	return fmt.Errorf("containerlab deploy failed: %w", err)
}

// writeLab replaces the lab folder with the topology and the files of the payload.
func (l *Labs) writeLab(p deployPayload) error {
	dir := l.labDir(p.Name)
	if err := os.RemoveAll(dir); err != nil {
		return fmt.Errorf("clear the lab folder: %w", err)
	}
	if err := l.makeLabDir(p.Name); err != nil {
		return fmt.Errorf("create the lab folder: %w", err)
	}
	if err := os.WriteFile(l.topoPath(p.Name), []byte(p.YAML), 0o644); err != nil {
		return fmt.Errorf("write the topology: %w", err)
	}
	for _, f := range p.Files {
		data, _ := base64.StdEncoding.DecodeString(f.Content) // checked by check()
		path := filepath.Join(dir, filepath.Clean(filepath.FromSlash(f.Path)))
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			return fmt.Errorf("write %s: %w", f.Path, err)
		}
		if err := os.WriteFile(path, data, 0o644); err != nil {
			return fmt.Errorf("write %s: %w", f.Path, err)
		}
	}
	return nil
}

// ensureVolumes creates each volume that does not exist, after removing the ones to recreate.
// An existing volume is reused as is.
func (l *Labs) ensureVolumes(ctx context.Context, p deployPayload, out Output) ([]DeployedVolume, error) {
	result := make([]DeployedVolume, 0, len(p.Volumes))
	for _, v := range p.Volumes {
		if v.Recreate {
			err := l.checkLabVolume(ctx, v.DockerName)
			if err == nil {
				err = l.Docker.VolumeRemove(ctx, v.DockerName)
			}
			switch {
			case err == nil:
				out.Log("volume %s removed, to be created empty", v.DockerName)
			case errors.Is(err, docker.ErrNotFound):
			case errors.Is(err, docker.ErrConflict):
				return nil, fmt.Errorf("%w: volume %s cannot be emptied, a container still uses it: %v",
					ErrVolumeInUse, v.DockerName, err)
			case errors.Is(err, ErrInvalidPayload):
				return nil, err
			default:
				return nil, fmt.Errorf("remove volume %s: %w", v.DockerName, err)
			}
		}
		status := VolumeExisting
		_, err := l.Docker.VolumeInspect(ctx, v.DockerName)
		switch {
		case errors.Is(err, docker.ErrNotFound):
			labels := map[string]string{
				labelLab:    strconv.FormatInt(p.LabID, 10),
				labelVolume: strconv.FormatInt(v.ID, 10),
			}
			if err := l.Docker.VolumeCreate(ctx, v.DockerName, labels); err != nil {
				return nil, fmt.Errorf("create volume %s: %w", v.DockerName, err)
			}
			status = VolumeCreated
		case err != nil:
			return nil, fmt.Errorf("inspect volume %s: %w", v.DockerName, err)
		}
		out.Log("volume %s %s", v.DockerName, status)
		result = append(result, DeployedVolume{ID: v.ID, DockerName: v.DockerName, Status: status})
	}
	return result, nil
}

// createNetwork creates the lab bridge with NetStudio's options and checks the isolation
// rules Docker wrote for it. The bridge is removed when the check fails.
func (l *Labs) createNetwork(ctx context.Context, p deployPayload, t topology, name string, out Output) error {
	subnet, gw, _ := t.gateway() // checked by check()
	options := map[string]string{optionMTU: "1500"}
	if !p.Net.Outbound {
		options[optionMasquerade] = "false"
	}
	id, err := l.Docker.NetworkCreate(ctx, docker.NetworkSpec{
		Name: name, Subnet: subnet.String(), Gateway: gw.String(), Options: options,
		Labels: map[string]string{labelLab: strconv.FormatInt(p.LabID, 10)},
	})
	if err != nil {
		return fmt.Errorf("create the lab network %s: %w", name, err)
	}
	outbound := "off"
	if p.Net.Outbound {
		outbound = "on"
	}
	out.Log("network %s created (%s, gateway %s, outbound access %s)", name, subnet, gw, outbound)
	if err := checkIsolation(ctx, l.Firewall, bridgeName(id)); err != nil {
		if rerr := l.Docker.NetworkRemove(ctx, name); rerr != nil {
			out.Log("remove network %s: %v", name, rerr)
		}
		return err
	}
	out.Log("isolation rules of %s checked", bridgeName(id))
	return nil
}

// useExternalNetwork checks the external management network of the lab: it
// exists, NetStudio did not create it for a lab, its subnet is the one of the topology, and
// no container outside the lab holds a fixed address of the topology. It is not created,
// labelled, isolated or masqueraded; the daemon only makes sure the traffic between the ports
// of its bridge is forwarded (ruleExternal), as containerlab does for its networks.
//
// The returned func ends the hold of the deploy on the forwarding rule: until it is called, a
// release by another lab keeps the rule.
func (l *Labs) useExternalNetwork(ctx context.Context, p deployPayload, t topology, name string, out Output) (func(), error) {
	err := l.checkExternalNetwork(ctx, p, t, name, out)
	if err != nil {
		return nil, err
	}
	n := l.externalNet(name)
	var once sync.Once
	return func() {
		once.Do(func() {
			n.mu.Lock()
			n.deploying--
			n.mu.Unlock()
		})
	}, nil
}

// checkExternalNetwork runs the checks of useExternalNetwork and writes the forwarding rule,
// counting the deploy on the rule in the same hold of its lock.
func (l *Labs) checkExternalNetwork(ctx context.Context, p deployPayload, t topology, name string, out Output) error {
	subnet, _, _ := t.gateway() // checked by check()
	n, err := l.Docker.NetworkInspect(ctx, name)
	switch {
	case errors.Is(err, docker.ErrNotFound):
		return fmt.Errorf("%w: Docker network %s does not exist on the host: an administrator creates it "+
			"(admin guide, external management networks)", ErrExternalNetwork, name)
	case err != nil:
		return fmt.Errorf("inspect the network %s: %w", name, err)
	}
	if n.Labels[labelLab] != "" {
		return fmt.Errorf("%w: %s is the management network of NetStudio lab %s", ErrExternalNetwork, name, n.Labels[labelLab])
	}
	if got, err := netip.ParsePrefix(n.Subnet()); err != nil || got.Masked() != subnet {
		return fmt.Errorf("%w: Docker network %s has the subnet %q, the lab %s", ErrExternalNetwork, name, n.Subnet(), subnet)
	}
	holders := map[string]string{}
	others := 0
	prefix := "clab-" + p.Name + "-"
	for _, e := range n.Containers {
		if strings.HasPrefix(e.Name, prefix) {
			continue
		}
		others++
		if e.IPv4() != "" {
			holders[e.IPv4()] = e.Name
		}
	}
	if gw := n.Gateway(); gw != "" {
		holders[gw] = "the host"
	}
	for _, node := range t.nodeNames() {
		addr := t.Topology.Nodes[node].MgmtIPv4
		if holder, ok := holders[addr]; ok && addr != "" {
			return fmt.Errorf("%w: %s, the address of node %s, is used by %s on %s", ErrExternalNetwork, addr, node, holder, name)
		}
	}
	bridge := n.Bridge()
	if bridge == "" {
		return fmt.Errorf("%w: Docker network %s is not a bridge network (driver %s)", ErrExternalNetwork, name, n.Driver)
	}
	ext := l.externalNet(name)
	ext.mu.Lock()
	defer ext.mu.Unlock()
	added, err := l.Firewall.Ensure(ctx, "DOCKER-USER", ruleExternal(bridge))
	if err != nil {
		return fmt.Errorf("%w: forwarding on %s: %v", ErrExternalNetwork, bridge, err)
	}
	ext.deploying++
	if added {
		out.Log("DOCKER-USER accepts the traffic between the ports of %s (%s)", bridge, name)
	}
	out.Log("external network %s used as is (%s, bridge %s, %d other container(s)): not created, not isolated, no NAT",
		name, subnet, bridge, others)
	return nil
}

// releaseExternalNetwork runs after the lab left the external network name: the network is
// never removed (other labs or the host use it); the forwarding rule of its bridge is removed
// once no container is attached any more.
func (l *Labs) releaseExternalNetwork(ctx context.Context, name string, out Output) []string {
	ext := l.externalNet(name)
	ext.mu.Lock()
	defer ext.mu.Unlock()
	n, err := l.Docker.NetworkInspect(ctx, name)
	switch {
	case errors.Is(err, docker.ErrNotFound):
		return nil
	case err != nil:
		return []string{fmt.Sprintf("network %s: %v", name, err)}
	}
	if len(n.Containers) > 0 {
		out.Log("external network %s kept: %d container(s) still on it", name, len(n.Containers))
		return nil
	}
	if ext.deploying > 0 {
		out.Log("external network %s kept with its forwarding rule: another lab is being deployed on it", name)
		return nil
	}
	bridge := n.Bridge()
	if bridge != "" {
		removed, err := l.Firewall.Delete(ctx, "DOCKER-USER", ruleExternal(bridge))
		if err != nil {
			return []string{fmt.Sprintf("DOCKER-USER rule of %s: %v", bridge, err)}
		}
		if removed {
			out.Log("DOCKER-USER rule of %s removed: no container left on %s", bridge, name)
		}
	}
	out.Log("external network %s kept (never removed by NetStudio)", name)
	return nil
}

// teardown removes a lab from the host: containerlab destroy with cleanup when its topology
// file is there, the parking netns of its nodes, and the lab bridge.
// Volumes stay. It returns what could not be removed.
func (l *Labs) teardown(ctx context.Context, name, network string, out Output) ([]string, error) {
	containers, err := l.labContainers(ctx, name)
	if err != nil {
		return nil, err
	}
	topo := l.topoPath(name)
	_, statErr := os.Stat(topo)
	hasTopo := statErr == nil
	if hasTopo {
		if t, err := l.readTopology(name); err == nil {
			network = t.networkName(name)
		}
	}
	switch {
	case hasTopo:
		err := l.Clab.Destroy(ctx, topo)
		switch {
		case err == nil:
			out.Log("containerlab destroy of %s done (%d containers)", name, len(containers))
		case errors.Is(err, clab.ErrLoad) && len(containers) == 0:
			// Nothing for containerlab to destroy: failing here would wedge the lab, every
			// later deploy and destroy failing on the same file. The folder and the bridge
			// are removed below and by the caller.
			out.Log("containerlab destroy of %s: %v; the lab has no container: its folder and bridge are removed directly",
				name, err)
			if rerr := os.RemoveAll(l.labDir(name)); rerr != nil {
				return nil, fmt.Errorf("remove the lab folder %s: %w", l.labDir(name), rerr)
			}
		default:
			return nil, fmt.Errorf("containerlab destroy of %s failed: %w", name, err)
		}
	case len(containers) > 0:
		return nil, fmt.Errorf("%w: lab %s has %d containers on the host but no topology file in %s: "+
			"destroy it with the topology (`containerlab destroy -t <file> --cleanup`)",
			ErrLabNotFound, name, len(containers), l.labDir(name))
	}

	var leftovers []string
	parked := 0
	for _, c := range containers {
		long := c.Labels[labelClabLong]
		if long == "" {
			long = c.Name
		}
		// containerlab 0.76+ leaves the parking netns of a paused lab.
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
	if network == "lab-"+name {
		switch err := l.Docker.NetworkRemove(ctx, network); {
		case err == nil:
			out.Log("network %s removed", network)
		case errors.Is(err, docker.ErrNotFound):
		default:
			leftovers = append(leftovers, fmt.Sprintf("network %s: %v", network, err))
		}
	} else {
		// An external management network: shared, never removed.
		leftovers = append(leftovers, l.releaseExternalNetwork(ctx, network, out)...)
	}
	left, err := l.labContainers(ctx, name)
	if err != nil {
		return nil, err
	}
	for _, c := range left {
		leftovers = append(leftovers, fmt.Sprintf("container %s (%s)", c.Name, c.State))
	}
	return leftovers, nil
}

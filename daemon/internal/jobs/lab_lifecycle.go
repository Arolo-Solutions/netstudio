package jobs

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/clab"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/labfs"
)

// labPayload is the payload of lab.destroy, lab.stop_nodes, lab.start_nodes and lab.inspect.
type labPayload struct {
	Name string `json:"name"`
}

// nodesPayload is the payload of lab.stop_nodes and lab.start_nodes. Nodes (optional)
// limits them to those nodes of the lab: one node stopped from NetStudio, or
// a resume that leaves such a node stopped; empty means every node (pause, resume).
type nodesPayload struct {
	Name  string   `json:"name"`
	Nodes []string `json:"nodes,omitempty"`
}

// destroyPayload is the payload of lab.destroy; YAML is optional: it is used only when the
// lab folder is gone (daemon reinstalled) and the lab still has containers.
//
// LabID (optional: an older server leaves it out) is the NetStudio lab the destroy is meant
// for. The job queued under a name can run after that name went to another lab (renamed and
// deployed while the host was offline): the daemon then refuses it (checkOwner).
type destroyPayload struct {
	Name  string `json:"name"`
	LabID int64  `json:"lab_id,omitempty"`
	YAML  string `json:"yaml,omitempty"`
}

// restartPayload is the payload of node.restart. Files (optional) are
// the startup configuration the node boots with when it changed since the deploy, as the
// files of lab.deploy: configs/<node>.cfg and the copy the kind reads at boot in the node
// folder (clab-<lab>/<node>/...). They are written before the restart.
//
// RestartPeers (optional) are peers of the node to restart after it when
// a link to them was recreated: a NOS that binds its interfaces at boot (cEOS) does not forward
// over a recreated end until it restarts. A peer whose link was not recreated is not restarted.
type restartPayload struct {
	Lab          string       `json:"lab"`
	Node         string       `json:"node"`
	Files        []deployFile `json:"files,omitempty"`
	RestartPeers []string     `json:"restart_peers,omitempty"`
}

// checkFiles refuses a restart file outside the lab folder, the topology file, a file of the
// node folder of another node, or a content that is not base64.
func (p *restartPayload) checkFiles() error {
	topoFile := p.Lab + ".clab.yml"
	nodeDir := filepath.Join("clab-"+p.Lab, p.Node) + string(filepath.Separator)
	for _, f := range p.Files {
		clean := filepath.Clean(filepath.FromSlash(f.Path))
		inClab := strings.HasPrefix(clean, "clab-"+p.Lab)
		if !filepath.IsLocal(clean) || clean == topoFile || (inClab && !strings.HasPrefix(clean, nodeDir)) {
			return fmt.Errorf("%w: file path %q must stay inside the lab folder or the folder of node %s",
				ErrInvalidPayload, f.Path, p.Node)
		}
		if _, err := base64.StdEncoding.DecodeString(f.Content); err != nil {
			return fmt.Errorf("%w: file %s is not base64: %v", ErrInvalidPayload, f.Path, err)
		}
	}
	return nil
}

// writeFiles writes the restart files in the lab folder of lab, creating their folders. The
// node folder is writable from inside the running node: labfs keeps every write in the lab
// folder and never follows a link planted there.
func (l *Labs) writeFiles(lab string, files []deployFile) error {
	root, err := os.OpenRoot(l.labDir(lab))
	if err != nil {
		return fmt.Errorf("open the lab folder: %w", err)
	}
	defer root.Close()
	for _, f := range files {
		data, _ := base64.StdEncoding.DecodeString(f.Content) // checked by checkFiles()
		if err := labfs.WriteFile(root, filepath.FromSlash(f.Path), data, 0o644); err != nil {
			return fmt.Errorf("write %s: %w", f.Path, err)
		}
	}
	return nil
}

// DestroyResult is the result of lab.destroy: OK when nothing of the lab is left on the host
// but its volumes, Leftovers otherwise.
type DestroyResult struct {
	OK        bool     `json:"ok"`
	Leftovers []string `json:"leftovers"`
}

// NodesResult is the result of lab.stop_nodes and lab.start_nodes.
type NodesResult struct {
	Nodes []NodeState `json:"nodes"`
}

// RestartResult is the result of node.restart.
type RestartResult struct {
	Node NodeState `json:"node"`
}

// Link is a link of the topology, as its two endpoints ("node:interface").
type Link struct {
	Endpoints []string `json:"endpoints"`
}

// InspectResult is the result of lab.inspect: every node with its state, and the links of
// the topology.
type InspectResult struct {
	Nodes []NodeState `json:"nodes"`
	Links []Link      `json:"links"`
}

// destroy runs lab.destroy: containerlab destroy with cleanup, parking
// netns and bridge removed, volumes kept, lab folder removed when nothing is left. A lab
// that is not on the host is destroyed already.
func (l *Labs) destroy(ctx context.Context, job api.Job, out Output) (any, error) {
	var p destroyPayload
	if err := decode(job, &p, &p.Name); err != nil {
		return nil, err
	}
	if p.LabID < 0 {
		return nil, fmt.Errorf("%w: lab_id %d is not a lab id", ErrInvalidPayload, p.LabID)
	}
	unlock, err := l.lock(ctx, p.Name, out)
	if err != nil {
		return nil, err
	}
	defer unlock()
	start := time.Now()

	if err := l.checkOwner(ctx, p.Name, p.LabID); err != nil {
		return nil, err
	}
	out.Progress(10, "destroying")
	if err := l.restoreTopology(p.Name, p.YAML, out); err != nil {
		return nil, err
	}
	leftovers, err := l.teardown(ctx, p.Name, "lab-"+p.Name, out)
	if err != nil {
		return nil, err
	}
	if len(leftovers) == 0 {
		if err := os.RemoveAll(l.labDir(p.Name)); err != nil {
			leftovers = append(leftovers, fmt.Sprintf("lab folder %s: %v", l.labDir(p.Name), err))
		}
	}
	if len(leftovers) > 0 {
		out.Log("lab %s destroyed, left on the host: %s", p.Name, strings.Join(leftovers, "; "))
	} else {
		out.Log("lab %s destroyed in %s, nothing left but its volumes", p.Name, time.Since(start).Round(100*time.Millisecond))
	}
	out.Progress(100, "destroyed")
	return DestroyResult{OK: len(leftovers) == 0, Leftovers: nonNil(leftovers)}, nil
}

// checkOwner refuses to act on lab name when what the host has under that name carries the
// NetStudio label (netstudio.lab) of another lab than id: a container of the lab (labelled by
// the topology of a deploy) or its lab bridge lab-<name> (labelled by the daemon). Nothing is
// checked without an id (a job of an older server), and an object without the label (a lab
// deployed before it, an external management network) does not refuse.
func (l *Labs) checkOwner(ctx context.Context, name string, id int64) error {
	if id <= 0 {
		return nil
	}
	want := strconv.FormatInt(id, 10)
	other := func(owner, what string) error {
		return fmt.Errorf("%w: %s of lab %s is NetStudio lab %s, not %s: nothing was removed",
			ErrOtherLab, what, name, owner, want)
	}
	containers, err := l.labContainers(ctx, name)
	if err != nil {
		return err
	}
	for _, c := range containers {
		if owner := c.Labels[labelLab]; owner != "" && owner != want {
			return other(owner, "container "+c.Name)
		}
	}
	network, err := l.Docker.NetworkInspect(ctx, "lab-"+name)
	switch {
	case errors.Is(err, docker.ErrNotFound):
		return nil
	case err != nil:
		return fmt.Errorf("inspect the network lab-%s: %w", name, err)
	}
	if owner := network.Labels[labelLab]; owner != "" && owner != want {
		return other(owner, "the network lab-"+name)
	}
	return nil
}

// restoreTopology writes yaml (the topology of the job) back as the topology file of lab name
// when its folder is gone (the daemon was reinstalled) and yaml is set, so that containerlab
// can destroy the containers the lab still has. Nothing to do when the file is there.
func (l *Labs) restoreTopology(name, yaml string, out Output) error {
	if _, err := os.Stat(l.topoPath(name)); !errors.Is(err, fs.ErrNotExist) || yaml == "" {
		return nil
	}
	t, err := parseTopology([]byte(yaml))
	if err != nil {
		return err
	}
	if t.Name != name {
		return fmt.Errorf("%w: the topology is named %q, the job %q", ErrInvalidPayload, t.Name, name)
	}
	if err := l.makeLabDir(name); err != nil {
		return err
	}
	if err := os.WriteFile(l.topoPath(name), []byte(yaml), 0o644); err != nil {
		return err
	}
	out.Log("lab folder was gone: topology of the job written to %s", l.labDir(name))
	return nil
}

// stopNodes runs lab.stop_nodes: pause every node, or stop the nodes of
// the payload.
func (l *Labs) stopNodes(ctx context.Context, job api.Job, out Output) (any, error) {
	return l.lifecycle(ctx, job, out, "stop", [2]string{"pausing", "paused"}, [2]string{"stopping", "stopped"},
		l.Clab.StopNodes)
}

// startNodes runs lab.start_nodes: resume every node, or start the nodes of the payload.
func (l *Labs) startNodes(ctx context.Context, job api.Job, out Output) (any, error) {
	return l.lifecycle(ctx, job, out, "start", [2]string{"resuming", "resumed"}, [2]string{"starting", "started"},
		l.Clab.StartNodes)
}

// lifecycle runs a node lifecycle call on every node (words all: doing, done) or on the nodes
// of the payload (words some), then reports the state of every node of the lab.
func (l *Labs) lifecycle(ctx context.Context, job api.Job, out Output, verb string, all, some [2]string,
	run func(context.Context, string, []string) error,
) (any, error) {
	var p nodesPayload
	if err := decode(job, &p, &p.Name); err != nil {
		return nil, err
	}
	unlock, err := l.lock(ctx, p.Name, out)
	if err != nil {
		return nil, err
	}
	defer unlock()
	t, err := l.readTopology(p.Name)
	if err != nil {
		return nil, err
	}
	words, what, which := all, fmt.Sprintf("%d nodes", len(t.Topology.Nodes)), "the nodes"
	var nodes []string
	if len(p.Nodes) > 0 {
		seen := map[string]bool{}
		for _, n := range p.Nodes {
			if !slices.Contains(t.nodeNames(), n) || seen[n] {
				return nil, fmt.Errorf("%w: %q is not a node of lab %s, or is listed twice", ErrInvalidPayload, n, p.Name)
			}
			seen[n] = true
		}
		nodes = slices.Clone(p.Nodes)
		slices.Sort(nodes)
		words, what = some, "node "+strings.Join(nodes, ", ")
		which = what
	}
	start := time.Now()
	out.Progress(10, words[0])
	out.Log("%s %s of lab %s", words[0], what, p.Name)
	if err := run(ctx, l.topoPath(p.Name), nodes); err != nil {
		return nil, fmt.Errorf("containerlab could not %s %s of %s: %w", verb, which, p.Name, err)
	}
	states, err := l.nodeStates(ctx, p.Name, t)
	if err != nil {
		return nil, err
	}
	out.Log("%s of lab %s %s in %s", what, p.Name, words[1], time.Since(start).Round(100*time.Millisecond))
	logStates(out, states)
	out.Progress(100, words[1])
	return NodesResult{Nodes: states}, nil
}

// restartNode runs node.restart: stop then start one node, links kept; the links of a
// node whose container had exited are recreated, and the job fails when the node still misses
// an interface of its links.
func (l *Labs) restartNode(ctx context.Context, job api.Job, out Output) (any, error) {
	var p restartPayload
	if err := decode(job, &p, &p.Lab); err != nil {
		return nil, err
	}
	unlock, err := l.lock(ctx, p.Lab, out)
	if err != nil {
		return nil, err
	}
	defer unlock()
	t, err := l.readTopology(p.Lab)
	if err != nil {
		return nil, err
	}
	if !slices.Contains(t.nodeNames(), p.Node) {
		return nil, fmt.Errorf("%w: lab %s has no node %q", ErrInvalidPayload, p.Lab, p.Node)
	}
	if err := p.checkFiles(); err != nil {
		return nil, err
	}
	for _, peer := range p.RestartPeers {
		if peer == p.Node || !slices.Contains(t.nodeNames(), peer) {
			return nil, fmt.Errorf("%w: %q is not another node of lab %s", ErrInvalidPayload, peer, p.Lab)
		}
	}
	start := time.Now()
	if len(p.Files) > 0 {
		if err := l.writeFiles(p.Lab, p.Files); err != nil {
			return nil, err
		}
		paths := make([]string, 0, len(p.Files))
		for _, f := range p.Files {
			paths = append(paths, f.Path)
		}
		out.Log("new startup configuration of %s written: %s", p.Node, strings.Join(paths, ", "))
	}
	out.Progress(10, "restarting "+p.Node)
	out.Log("restarting node %s of lab %s", p.Node, p.Lab)
	r, err := l.restartOne(ctx, p.Lab, p.Node, out)
	if err != nil {
		return nil, err
	}
	for _, peer := range p.RestartPeers {
		if !slices.Contains(r.Peers, peer) {
			out.Log("peer %s not restarted: no link to it was recreated", peer)
			continue
		}
		out.Progress(60, "restarting peer "+peer)
		out.Log("restarting peer %s: its link to %s was recreated", peer, p.Node)
		if _, err := l.restartOne(ctx, p.Lab, peer, out); err != nil {
			return nil, fmt.Errorf("%s restarted, but its peer %s did not: %w", p.Node, peer, err)
		}
	}
	states, err := l.nodeStates(ctx, p.Lab, t)
	if err != nil {
		return nil, err
	}
	var node NodeState
	for _, s := range states {
		if s.Name == p.Node {
			node = s
		}
	}
	out.Log("node %s restarted in %s", p.Node, time.Since(start).Round(100*time.Millisecond))
	logStates(out, []NodeState{node})
	out.Progress(100, "restarted")
	return RestartResult{Node: node}, nil
}

// restartOne restarts node of lab with clab.Runner.RestartNode, logs what it did to the links,
// and fails when containerlab does or when the node still misses an interface.
func (l *Labs) restartOne(ctx context.Context, lab, node string, out Output) (clab.Restart, error) {
	r, err := l.Clab.RestartNode(ctx, l.topoPath(lab), node)
	if r.Parked {
		out.Log("%s was stopped from NetStudio: its links come back from its parking netns", node)
	}
	if r.Exited {
		out.Log("%s had stopped: its network namespace and the veths of its links were gone, its links are recreated", node)
	}
	for _, link := range r.Recreated {
		out.Log("link %s recreated", link)
	}
	for _, wired := range r.Rewired {
		out.Log("tc wiring of a vrnetlab peer to its VM applied again: %s", wired)
	}
	for _, link := range r.Skipped {
		out.Log("link %s", link)
	}
	for _, note := range r.Notes {
		out.Log("%s", note)
	}
	if err != nil {
		return r, fmt.Errorf("containerlab could not restart node %s of %s: %w", node, lab, err)
	}
	if len(r.Missing) > 0 {
		return r, fmt.Errorf("node %s of %s started without interfaces %s: its links could not be recreated, redeploy the lab",
			node, lab, strings.Join(r.Missing, ", "))
	}
	return r, nil
}

// inspect runs lab.inspect: the state of every node of the topology (missing when it has no
// container) and the links. A lab with neither topology file nor container is not found.
func (l *Labs) inspect(ctx context.Context, job api.Job, out Output) (any, error) {
	var p labPayload
	if err := decode(job, &p, &p.Name); err != nil {
		return nil, err
	}
	unlock, err := l.lock(ctx, p.Name, out)
	if err != nil {
		return nil, err
	}
	defer unlock()
	t, err := l.readTopology(p.Name)
	if errors.Is(err, ErrLabNotFound) {
		containers, lerr := l.labContainers(ctx, p.Name)
		if lerr != nil {
			return nil, lerr
		}
		if len(containers) == 0 {
			return nil, err
		}
		out.Log("lab %s has no topology file: reporting its %d containers", p.Name, len(containers))
		t = topology{}
	} else if err != nil {
		return nil, err
	}
	states, err := l.nodeStates(ctx, p.Name, t)
	if err != nil {
		return nil, err
	}
	links := make([]Link, 0, len(t.Topology.Links))
	for _, link := range t.Topology.Links {
		links = append(links, Link{Endpoints: nonNil(link.Endpoints)})
	}
	logStates(out, states)
	return InspectResult{Nodes: states, Links: links}, nil
}

// Volume statuses of a volumes.remove result.
const (
	VolumeRemoved  = "removed"
	VolumeAbsent   = "absent"
	VolumeInUse    = "in_use"
	VolumeRemoveKO = "error"
)

// volumesPayload is the payload of volumes.remove.
type volumesPayload struct {
	Volumes []struct {
		DockerName string `json:"docker_name"`
	} `json:"volumes"`
}

// VolumesResult is the result of volumes.remove: one entry per volume of the payload.
type VolumesResult struct {
	Volumes []RemovedVolume `json:"volumes"`
}

// RemovedVolume is what happened to one volume; Error is set for in_use and error.
type RemovedVolume struct {
	DockerName string `json:"docker_name"`
	Status     string `json:"status"`
	Error      string `json:"error,omitempty"`
}

// removeVolumes runs volumes.remove: no force, a volume in use is refused
// (ErrVolumeInUse), a missing one counts as removed (absent). Like images.remove, the job
// fails when a volume ends in_use or error, and the result still lists every volume.
func (l *Labs) removeVolumes(ctx context.Context, job api.Job, out Output) (any, error) {
	var p volumesPayload
	if err := decode(job, &p, nil); err != nil {
		return nil, err
	}
	for _, v := range p.Volumes {
		if !volumeName.MatchString(v.DockerName) {
			return nil, fmt.Errorf("%w: volume name %q is not valid", ErrInvalidPayload, v.DockerName)
		}
	}
	result := VolumesResult{Volumes: make([]RemovedVolume, 0, len(p.Volumes))}
	var failures []string
	inUse := false
	for i, v := range p.Volumes {
		out.Progress(100*i/max(len(p.Volumes), 1), "removing "+v.DockerName)
		r := RemovedVolume{DockerName: v.DockerName, Status: VolumeRemoved}
		err := l.checkLabVolume(ctx, v.DockerName)
		if err == nil {
			err = l.Docker.VolumeRemove(ctx, v.DockerName)
		}
		switch {
		case err == nil:
		case errors.Is(err, docker.ErrNotFound):
			r.Status = VolumeAbsent
		case errors.Is(err, docker.ErrConflict):
			r.Status = VolumeInUse
			r.Error = fmt.Sprintf("%s is used by a container, destroy its lab first (%v)", v.DockerName, err)
			inUse = true
		default:
			r.Status = VolumeRemoveKO
			r.Error = fmt.Sprintf("%s: %v", v.DockerName, err)
		}
		out.Log("volume %s: %s %s", v.DockerName, r.Status, r.Error)
		if r.Error != "" {
			failures = append(failures, r.Error)
		}
		result.Volumes = append(result.Volumes, r)
	}
	out.Progress(100, "done")
	switch {
	case inUse:
		return result, fmt.Errorf("%w: %s", ErrVolumeInUse, strings.Join(failures, "; "))
	case len(failures) > 0:
		return result, fmt.Errorf("volumes not removed: %s", strings.Join(failures, "; "))
	}
	return result, nil
}

// checkLabVolume refuses a volume that is not labelled as the volume of a lab, as volume.read
// does: only those are NetStudio's to remove. A missing volume is docker.ErrNotFound.
func (l *Labs) checkLabVolume(ctx context.Context, name string) error {
	v, err := l.Docker.VolumeInspect(ctx, name)
	if err != nil {
		return err
	}
	if _, ours := v.Labels[labelLab]; !ours {
		return fmt.Errorf("%w: %s is not a volume of a lab, it is not removed", ErrInvalidPayload, name)
	}
	return nil
}

// nonNil turns a nil slice into an empty one, so that the result says [] rather than null.
func nonNil[T any](s []T) []T {
	if s == nil {
		return []T{}
	}
	return s
}

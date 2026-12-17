package jobs

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"net/netip"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"sync"

	"gopkg.in/yaml.v3"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/clab"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/ports"
)

// Lab job types.
const (
	LabDeploy     = "lab.deploy"
	LabDestroy    = "lab.destroy"
	LabStopNodes  = "lab.stop_nodes"
	LabStartNodes = "lab.start_nodes"
	NodeRestart   = "node.restart"
	LabInspect    = "lab.inspect"
	VolumesRemove = "volumes.remove"
	ConfigSave    = "config.save"
)

// DefaultLabsDir holds one folder per lab: topology file, startup files, containerlab lab
// directory. The daemon uses <data_dir>/labs (config.yaml), this by default.
const DefaultLabsDir = "/var/lib/netstudio-daemon/labs"

// Typed errors of the lab jobs. The job error is the wrapped message, which names
// the cause in words a user can act on.
var (
	ErrInvalidPayload = errors.New("invalid job")
	ErrLabNotFound    = errors.New("lab not found on the host")
	ErrIsolation      = errors.New("lab isolation cannot be enforced")
	ErrPortInUse      = errors.New("host port already in use")
	ErrVolumeInUse    = errors.New("volume in use")
	// ErrExternalNetwork: the external management network of the lab cannot be used (missing
	// on the host, another subnet, an address taken).
	ErrExternalNetwork = errors.New("external management network not usable")
	// ErrOtherLab: what the host has under the lab name of the job belongs to another
	// NetStudio lab (its netstudio.lab label): a lab renamed since the job was queued.
	ErrOtherLab = errors.New("the lab name belongs to another NetStudio lab")
)

// Labels of containerlab containers (containerlab constants package, which builds on Linux
// only) and of the objects the daemon creates.
const (
	labelClabLab     = "containerlab"
	labelClabNode    = "clab-node-name"
	labelClabLong    = "clab-node-longname"
	labelLab         = "netstudio.lab"
	labelVolume      = "netstudio.volume"
	optionMasquerade = "com.docker.network.bridge.enable_ip_masquerade"
	optionMTU        = "com.docker.network.driver.mtu"
)

// StateMissing is the state of a node of the topology that has no container.
const StateMissing = "missing"

// LabDocker is what the lab jobs need from Docker (docker.Socket implements it).
type LabDocker interface {
	NetworkInspect(ctx context.Context, name string) (docker.Network, error)
	NetworkCreate(ctx context.Context, spec docker.NetworkSpec) (string, error)
	NetworkRemove(ctx context.Context, name string) error
	VolumeInspect(ctx context.Context, name string) (docker.Volume, error)
	VolumeCreate(ctx context.Context, name string, labels map[string]string) error
	VolumeRemove(ctx context.Context, name string) error
	ContainerList(ctx context.Context, labels map[string]string) ([]docker.Container, error)
	TailLogs(ctx context.Context, container string, lines int) ([]byte, error)
	ExecRun(ctx context.Context, container string, cmd []string) (docker.ExecResult, error)
	ExecRunAs(ctx context.Context, container, user string, cmd []string) (docker.ExecResult, error)
}

// PortLister lists the host ports in use (ports.Lister).
type PortLister interface {
	Bound(ctx context.Context) ([]ports.Bound, error)
}

// Labs runs the lab and volume jobs. At most one lab job runs per lab at a time: a
// second one waits for the first.
type Labs struct {
	Docker   LabDocker
	Clab     clab.Runner
	Firewall Firewall
	// Ports lists the host ports in use, checked before a deploy; nil skips the
	// check (Docker then refuses a taken port during the deploy).
	Ports PortLister
	// SSH runs the commands of node.exec on the routers and firewalls (terminal.SSH); nil
	// fails their nodes.
	SSH NodeSSH
	// Dir holds one folder per lab (DefaultLabsDir).
	Dir string
	// HostRoot is prepended to the host paths lab.read_topology reads ("" on a host; a
	// temporary folder in tests).
	HostRoot string

	mu    sync.Mutex
	locks map[string]chan struct{}
	// external holds, per external management network, the lock of its forwarding rule and
	// the deploys that rely on it: lab locks do not order two labs on one network.
	external map[string]*externalNet
}

// externalNet is the state of the forwarding rule of one external network.
type externalNet struct {
	mu sync.Mutex
	// deploying counts the deploys between their Ensure of the rule and their end: their
	// nodes may not be on the network yet, the rule must stay.
	deploying int
}

// externalNet returns the state of the external network name.
func (l *Labs) externalNet(name string) *externalNet {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.external == nil {
		l.external = map[string]*externalNet{}
	}
	n, ok := l.external[name]
	if !ok {
		n = &externalNet{}
		l.external[name] = n
	}
	return n
}

// Register sets the handlers of the lab and volume job types on d.
func (l *Labs) Register(d *Dispatcher) {
	d.Register(LabDeploy, l.deploy)
	d.Register(LabDestroy, l.destroy)
	d.Register(LabStopNodes, l.stopNodes)
	d.Register(LabStartNodes, l.startNodes)
	d.Register(NodeRestart, l.restartNode)
	d.Register(LabRecreateNodes, l.recreateNodes)
	d.Register(ContainerLogs, l.containerLogs)
	d.Register(NodeExec, l.nodeExec)
	d.Register(VolumeList, l.listVolume)
	d.Register(VolumeRead, l.readVolume)
	d.Register(LabInspect, l.inspect)
	d.Register(VolumesRemove, l.removeVolumes)
	d.Register(ConfigSave, l.saveConfigs)
	d.Register(LabReadTopology, l.readHostTopology)
	d.Register(LabDestroyUnmanaged, l.destroyUnmanaged)
}

// lock waits until no other job of the lab runs, logging when it has to wait.
func (l *Labs) lock(ctx context.Context, name string, out Output) (func(), error) {
	l.mu.Lock()
	if l.locks == nil {
		l.locks = map[string]chan struct{}{}
	}
	ch, ok := l.locks[name]
	if !ok {
		ch = make(chan struct{}, 1)
		l.locks[name] = ch
	}
	l.mu.Unlock()
	select {
	case ch <- struct{}{}:
	default:
		out.Log("waiting for the job running on lab %s", name)
		select {
		case ch <- struct{}{}:
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	return func() { <-ch }, nil
}

// labName is what containerlab accepts as a lab name, and what is safe as a folder name.
var labName = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$`)

// volumeName is a Docker volume name.
var volumeName = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]+$`)

// decode reads the payload of job into p, refusing unknown keys, and checks the lab name in
// *name when name is not nil.
func decode(job api.Job, p any, name *string) error {
	dec := json.NewDecoder(bytes.NewReader(job.Payload))
	dec.DisallowUnknownFields()
	if err := dec.Decode(p); err != nil {
		return fmt.Errorf("%w: the %s payload cannot be read: %v", ErrInvalidPayload, job.Type, err)
	}
	if name != nil && !labName.MatchString(*name) {
		return fmt.Errorf("%w: lab name %q is not a valid containerlab lab name", ErrInvalidPayload, *name)
	}
	return nil
}

// labDir is the folder of a lab; topoPath its topology file.
func (l *Labs) labDir(name string) string {
	return filepath.Join(l.labsDir(), name)
}

func (l *Labs) labsDir() string {
	if l.Dir == "" {
		return DefaultLabsDir
	}
	return l.Dir
}

// makeLabDir creates the folder of lab name. The lab folders hold startup configurations and
// license files, written 0644 because a node may read them as a user other than root through
// its bind mounts. The labs folder above them is kept 0700 instead: no other host user gets
// in, while a bind mount does not need the folders above its source. An open labs folder
// left by an older daemon is closed here too.
func (l *Labs) makeLabDir(name string) error {
	if err := os.MkdirAll(l.labsDir(), 0o700); err != nil {
		return err
	}
	if err := os.Chmod(l.labsDir(), 0o700); err != nil {
		return err
	}
	return os.MkdirAll(l.labDir(name), 0o755)
}

func (l *Labs) topoPath(name string) string {
	return filepath.Join(l.labDir(name), name+".clab.yml")
}

// topology is the part of the generated containerlab file the daemon reads.
type topology struct {
	Name string `yaml:"name"`
	Mgmt struct {
		Network        string `yaml:"network"`
		IPv4Subnet     string `yaml:"ipv4-subnet"`
		IPv4Gateway    string `yaml:"ipv4-gw"`
		ExternalAccess *bool  `yaml:"external-access"`
	} `yaml:"mgmt"`
	Topology struct {
		Defaults struct {
			Kind string `yaml:"kind"`
		} `yaml:"defaults"`
		Nodes map[string]struct {
			Kind        string   `yaml:"kind"`
			MgmtIPv4    string   `yaml:"mgmt-ipv4"`
			NetworkMode string   `yaml:"network-mode"`
			Ports       []string `yaml:"ports"`
		} `yaml:"nodes"`
		Links []struct {
			Endpoints []string `yaml:"endpoints"`
		} `yaml:"links"`
	} `yaml:"topology"`
}

func parseTopology(data []byte) (topology, error) {
	var t topology
	if err := yaml.Unmarshal(data, &t); err != nil {
		return t, fmt.Errorf("%w: the topology YAML cannot be read: %v", ErrInvalidPayload, err)
	}
	return t, nil
}

// readTopology reads the topology file of a deployed lab; ErrLabNotFound when it is gone.
func (l *Labs) readTopology(name string) (topology, error) {
	data, err := os.ReadFile(l.topoPath(name))
	if errors.Is(err, fs.ErrNotExist) {
		return topology{}, fmt.Errorf("%w: lab %s has no topology file in %s (it was never deployed "+
			"by this daemon, or it was destroyed)", ErrLabNotFound, name, l.labDir(name))
	}
	if err != nil {
		return topology{}, err
	}
	return parseTopology(data)
}

// nodeNames returns the node names of the topology, sorted.
func (t topology) nodeNames() []string {
	names := make([]string, 0, len(t.Topology.Nodes))
	for n := range t.Topology.Nodes {
		names = append(names, n)
	}
	sort.Strings(names)
	return names
}

// gateway returns the gateway of the management subnet: ipv4-gw, or the first address.
func (t topology) gateway() (netip.Prefix, netip.Addr, error) {
	prefix, err := netip.ParsePrefix(t.Mgmt.IPv4Subnet)
	if err != nil || !prefix.Addr().Is4() {
		return prefix, netip.Addr{}, fmt.Errorf("%w: mgmt.ipv4-subnet %q is not an IPv4 subnet",
			ErrInvalidPayload, t.Mgmt.IPv4Subnet)
	}
	prefix = prefix.Masked()
	if t.Mgmt.IPv4Gateway == "" {
		return prefix, prefix.Addr().Next(), nil
	}
	gw, err := netip.ParseAddr(t.Mgmt.IPv4Gateway)
	if err != nil || !prefix.Contains(gw) {
		return prefix, gw, fmt.Errorf("%w: mgmt.ipv4-gw %q is not an address of %s",
			ErrInvalidPayload, t.Mgmt.IPv4Gateway, prefix)
	}
	return prefix, gw, nil
}

// networkName is the lab bridge: mgmt.network of the topology, lab-<name> by default.
func (t topology) networkName(lab string) string {
	if t.Mgmt.Network != "" {
		return t.Mgmt.Network
	}
	return "lab-" + lab
}

// NodeState is one node in a lab job result. Health is the Docker healthcheck status of a
// running container (starting, healthy, unhealthy), left out when the image has none or the
// container does not run (optional both ways).
type NodeState struct {
	Name        string `json:"name"`
	ContainerID string `json:"container_id"`
	State       string `json:"state"`
	MgmtIPv4    string `json:"mgmt_ipv4"`
	Health      string `json:"health,omitempty"`
}

// labContainers lists the containers of a lab.
func (l *Labs) labContainers(ctx context.Context, name string) ([]docker.Container, error) {
	list, err := l.Docker.ContainerList(ctx, map[string]string{labelClabLab: name})
	if err != nil {
		return nil, fmt.Errorf("list the containers of lab %s: %w", name, err)
	}
	return list, nil
}

// nodeStates gives one entry per node of the topology (state "missing" without a container)
// plus the lab containers the topology does not name, sorted by node name. The state is
// the container state, never derived from the address.
func (l *Labs) nodeStates(ctx context.Context, name string, t topology) ([]NodeState, error) {
	list, err := l.labContainers(ctx, name)
	if err != nil {
		return nil, err
	}
	network := t.networkName(name)
	byNode := map[string]NodeState{}
	for _, n := range t.nodeNames() {
		byNode[n] = NodeState{Name: n, State: StateMissing}
	}
	for _, c := range list {
		node := c.Labels[labelClabNode]
		if node == "" {
			node = c.Name
		}
		byNode[node] = NodeState{Name: node, ContainerID: c.ID, State: c.State, MgmtIPv4: c.Networks[network], Health: c.Health}
	}
	states := make([]NodeState, 0, len(byNode))
	for _, s := range byNode {
		states = append(states, s)
	}
	sort.Slice(states, func(i, j int) bool { return states[i].Name < states[j].Name })
	return states, nil
}

// logStates writes one log line per node.
func logStates(out Output, states []NodeState) {
	for _, s := range states {
		addr := s.MgmtIPv4
		if addr == "" {
			addr = "-"
		}
		id := s.ContainerID
		if len(id) > 12 {
			id = id[:12]
		}
		if id == "" {
			id = "-"
		}
		if s.Health != "" {
			out.Log("  %-16s %-12s %-8s %s (%s)", s.Name, id, s.State, addr, s.Health)
			continue
		}
		out.Log("  %-16s %-12s %-8s %s", s.Name, id, s.State, addr)
	}
}

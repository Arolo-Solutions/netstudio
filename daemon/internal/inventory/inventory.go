// Package inventory builds what the daemon tells NetStudio is on its host:
// images, containerlab labs and their containers, NetStudio volumes, and the host ports in
// use.
package inventory

import (
	"context"
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/ports"
	"netstudio/daemon/internal/readiness"
)

// untagged is how Docker lists an image without reference.
const untagged = "<none>:<none>"

// Labels read from Docker: containerlab's on the lab containers, NetStudio's on the lab
// bridge and the volumes.
const (
	labelClabLab  = "containerlab"
	labelClabNode = "clab-node-name"
	labelClabKind = "clab-node-kind"
	labelClabTopo = "clab-topo-file"
	labelLab      = "netstudio.lab"
)

// LabSource is what the lab part of the inventory needs from Docker (docker.Socket has it).
type LabSource interface {
	ContainerList(ctx context.Context, labels map[string]string) ([]docker.Container, error)
	NetworkInspect(ctx context.Context, name string) (docker.Network, error)
	VolumeList(ctx context.Context, labels map[string]string) ([]docker.Volume, error)
	VolumeUsage(ctx context.Context) (map[string]docker.VolumeUsage, error)
}

// NetworkLister lists the Docker networks of the host (docker.Socket has it). Optional: a
// LabSource without it sends no networks.
type NetworkLister interface {
	NetworkList(ctx context.Context) ([]docker.Network, error)
}

// PortLister lists the host ports in use (ports.Lister).
type PortLister interface {
	Bound(ctx context.Context) ([]ports.Bound, error)
}

// Collector reads the inventory from Docker and the host.
type Collector struct {
	Docker docker.Client
	// Labs reads the labs, containers and volumes; nil leaves those lists empty.
	Labs LabSource
	// Ports lists the host ports in use; nil sends none.
	Ports PortLister
	// BridgePorts lists the interfaces of a Linux bridge that are not container veths
	// (nil: /sys/class/net/<bridge>/brif).
	BridgePorts func(bridge string) []string
	// Rules reads the iptables rules of a chain, as `iptables -S <chain>` prints them
	// (jobs.IPTables has it); nil reports no containerlab rule on the networks.
	Rules RuleReader
	// Prober probes port 22 of the running lab nodes (readiness.Prober); nil probes none.
	Prober SSHProber
}

// SSHProber tells which addresses answer with an SSH banner, and which "host:port" targets
// accept a TCP connection (readiness.Prober).
type SSHProber interface {
	Probe(ctx context.Context, addrs []string) map[string]bool
	Open(ctx context.Context, targets []string) map[string]bool
	SNMP(ctx context.Context, addrs []string) map[string]bool
}

// RuleReader reads the rules of an iptables chain of the filter table.
type RuleReader interface {
	Rules(ctx context.Context, chain string) ([]string, error)
}

// commentClab is the comment of the DOCKER-USER rules containerlab writes for its
// management networks (-i <bridge> ACCEPT, -o <bridge> ACCEPT).
const commentClab = "set by containerlab"

// clabRules returns, per bridge, the DOCKER-USER rules commented "set by containerlab" that
// name it (-i or -o), as `iptables -S` prints them. They accept everything to or from the
// bridge: a segment bridged to the outside then reaches the isolated labs of the host.
// Nothing when the rules cannot be read.
func clabRules(ctx context.Context, reader RuleReader) map[string][]string {
	if reader == nil {
		return nil
	}
	rules, err := reader.Rules(ctx, "DOCKER-USER")
	if err != nil {
		return nil
	}
	out := map[string][]string{}
	for _, rule := range rules {
		if !strings.Contains(rule, commentClab) {
			continue
		}
		fields := strings.Fields(rule)
		seen := map[string]bool{}
		for i := 0; i+1 < len(fields); i++ {
			if (fields[i] == "-i" || fields[i] == "-o") && !seen[fields[i+1]] {
				seen[fields[i+1]] = true
				out[fields[i+1]] = append(out[fields[i+1]], rule)
			}
		}
	}
	return out
}

// Collect returns the inventory. An error means Docker did not answer: the caller must not
// send a partial inventory, NetStudio would mark every image absent and every lab gone.
func (c *Collector) Collect(ctx context.Context) (api.Inventory, error) {
	images, err := c.Docker.ListImages(ctx)
	if err != nil {
		return api.Inventory{}, fmt.Errorf("list the Docker images: %w", err)
	}
	inv := api.Inventory{
		Images:     []api.InventoryImage{},
		Labs:       []api.InventoryLab{},
		Containers: []api.InventoryContainer{},
		Volumes:    []api.InventoryVolume{},
		Ports:      []api.InventoryPort{},
	}
	for _, image := range images {
		for _, tag := range image.RepoTags {
			if tag == "" || tag == untagged {
				continue
			}
			inv.Images = append(inv.Images, api.InventoryImage{
				Reference: tag,
				ID:        image.ID,
				SizeBytes: image.Size,
				Layers:    image.Layers,
			})
		}
	}
	sort.Slice(inv.Images, func(i, j int) bool { return inv.Images[i].Reference < inv.Images[j].Reference })
	if c.Labs != nil {
		if err := c.collectLabs(ctx, &inv); err != nil {
			return api.Inventory{}, err
		}
		if err := c.collectVolumes(ctx, &inv); err != nil {
			return api.Inventory{}, err
		}
		if lister, ok := c.Labs.(NetworkLister); ok {
			networks, err := c.collectNetworks(ctx, lister)
			if err != nil {
				return api.Inventory{}, err
			}
			inv.Networks = &networks
		}
	}
	if c.Ports != nil {
		// A missing port would let NetStudio allocate it, and the deploy fail.
		bound, err := c.Ports.Bound(ctx)
		if err != nil {
			return api.Inventory{}, fmt.Errorf("list the host ports in use: %w", err)
		}
		for _, b := range bound {
			inv.Ports = append(inv.Ports, api.InventoryPort{Port: b.Port, Protocol: b.Protocol, Holder: b.Holder})
		}
	}
	return inv, nil
}

// collectLabs lists the containerlab containers and groups them by lab (drift of
// the NetStudio labs, unmanaged labs). A lab is NetStudio's when one of its networks carries
// the netstudio.lab label (the bridge the daemon creates). Each container carries its
// Docker health and, when a Prober is set, the SSH probe of its management address.
func (c *Collector) collectLabs(ctx context.Context, inv *api.Inventory) error {
	labs, containers, err := c.readLabs(ctx, true)
	if err != nil {
		return err
	}
	ssh := c.probe(ctx, labs, containers)
	services := c.probeServices(ctx, labs, containers)
	for i, ctr := range containers {
		name := ctr.Labels[labelClabLab]
		inv.Containers = append(inv.Containers, api.InventoryContainer{
			ID: ctr.ID, Name: ctr.Name, State: ctr.State, Lab: name, Node: nodeName(ctr),
			Kind: ctr.Labels[labelClabKind], ImageID: ctr.ImageID, TopologyFile: ctr.Labels[labelClabTopo],
			Health: ctr.Health, SSHReady: ssh[i], ServicePorts: services[i],
		})
	}
	for _, lab := range labs {
		inv.Labs = append(inv.Labs, *lab)
	}
	sort.Slice(inv.Labs, func(i, j int) bool { return inv.Labs[i].Name < inv.Labs[j].Name })
	sort.Slice(inv.Containers, func(i, j int) bool {
		a, b := inv.Containers[i], inv.Containers[j]
		if a.Lab != b.Lab {
			return a.Lab < b.Lab
		}
		return a.Node < b.Node
	})
	return nil
}

// Readiness returns the health and SSH probe of every lab container (POST /readiness):
// the inventory without images, volumes, ports and networks, and without
// reading the topology files.
func (c *Collector) Readiness(ctx context.Context) (api.ReadinessReport, error) {
	report := api.ReadinessReport{Containers: []api.ReadinessContainer{}}
	if c.Labs == nil {
		return report, nil
	}
	labs, containers, err := c.readLabs(ctx, false)
	if err != nil {
		return report, err
	}
	ssh := c.probe(ctx, labs, containers)
	services := c.probeServices(ctx, labs, containers)
	for i, ctr := range containers {
		name := ctr.Labels[labelClabLab]
		report.Containers = append(report.Containers, api.ReadinessContainer{
			ID: ctr.ID, Lab: name, LabID: labs[name].NetstudioLabID, Node: nodeName(ctr),
			State: ctr.State, Health: ctr.Health, SSHReady: ssh[i], ServicePorts: services[i],
		})
	}
	sort.Slice(report.Containers, func(i, j int) bool {
		a, b := report.Containers[i], report.Containers[j]
		if a.Lab != b.Lab {
			return a.Lab < b.Lab
		}
		return a.Node < b.Node
	})
	return report, nil
}

// ReadinessNodes returns what the tracker needs of the containers of a report.
func ReadinessNodes(containers []api.ReadinessContainer) []readiness.Node {
	nodes := make([]readiness.Node, 0, len(containers))
	for _, c := range containers {
		nodes = append(nodes, readiness.Node{
			ID: c.ID, Running: c.State == stateRunning,
			Booting:  c.Health == docker.HealthStarting || c.Health == docker.HealthUnhealthy,
			Probed:   c.SSHReady != nil,
			SSHReady: c.SSHReady != nil && *c.SSHReady,
		})
	}
	return nodes
}

// InventoryNodes returns what the tracker needs of the containers of an inventory.
func InventoryNodes(containers []api.InventoryContainer) []readiness.Node {
	items := make([]api.ReadinessContainer, 0, len(containers))
	for _, c := range containers {
		items = append(items, api.ReadinessContainer{ID: c.ID, State: c.State, Health: c.Health, SSHReady: c.SSHReady})
	}
	return ReadinessNodes(items)
}

// stateRunning is the Docker state of a running container.
const stateRunning = "running"

// nodeName is the containerlab node name of a container, its name without the label.
func nodeName(ctr docker.Container) string {
	if node := ctr.Labels[labelClabNode]; node != "" {
		return node
	}
	return ctr.Name
}

// probe returns, per container index, whether its management address answered SSH: only
// running containers with an address on the management network of their lab are probed;
// the others get nil. Nothing is probed without a Prober.
func (c *Collector) probe(ctx context.Context, labs map[string]*api.InventoryLab, containers []docker.Container) []*bool {
	out := make([]*bool, len(containers))
	if c.Prober == nil {
		return out
	}
	addrs := make([]string, len(containers))
	var list []string
	for i, ctr := range containers {
		lab := labs[ctr.Labels[labelClabLab]]
		if ctr.State != stateRunning || lab == nil || lab.Network == "" {
			continue
		}
		if addr := ctr.Networks[lab.Network]; addr != "" {
			addrs[i] = addr
			list = append(list, addr)
		}
	}
	if len(list) == 0 {
		return out
	}
	results := c.Prober.Probe(ctx, list)
	for i, addr := range addrs {
		if addr != "" {
			ready := results[addr]
			out[i] = &ready
		}
	}
	return out
}

// probeServices opens each published TCP node port of each running container on its
// management address: "57400/tcp" -> answered. A published
// 161/udp gets an SNMP GET of sysDescr.0: "161/udp" -> answered. A
// container that is not running, has no management address or publishes neither gets nil.
// Other UDP ports are not probed.
func (c *Collector) probeServices(ctx context.Context, labs map[string]*api.InventoryLab, containers []docker.Container) []map[string]bool {
	out := make([]map[string]bool, len(containers))
	if c.Prober == nil {
		return out
	}
	var targets, agents []string
	for _, ctr := range containers {
		lab := labs[ctr.Labels[labelClabLab]]
		if ctr.State != stateRunning || lab == nil || lab.Network == "" || ctr.Networks[lab.Network] == "" {
			continue
		}
		for _, port := range ctr.NodePorts {
			switch {
			case port.Protocol == "tcp":
				targets = append(targets, net.JoinHostPort(ctr.Networks[lab.Network], strconv.Itoa(port.Port)))
			case isSNMP(port):
				agents = append(agents, ctr.Networks[lab.Network])
			}
		}
	}
	if len(targets) == 0 && len(agents) == 0 {
		return out
	}
	results := map[string]bool{}
	if len(targets) > 0 {
		results = c.Prober.Open(ctx, targets)
	}
	snmp := map[string]bool{}
	if len(agents) > 0 {
		snmp = c.Prober.SNMP(ctx, agents)
	}
	for i, ctr := range containers {
		lab := labs[ctr.Labels[labelClabLab]]
		if ctr.State != stateRunning || lab == nil || lab.Network == "" || ctr.Networks[lab.Network] == "" {
			continue
		}
		for _, port := range ctr.NodePorts {
			if port.Protocol != "tcp" && !isSNMP(port) {
				continue
			}
			if out[i] == nil {
				out[i] = map[string]bool{}
			}
			if isSNMP(port) {
				out[i]["161/udp"] = snmp[ctr.Networks[lab.Network]]
				continue
			}
			target := net.JoinHostPort(ctr.Networks[lab.Network], strconv.Itoa(port.Port))
			out[i][fmt.Sprintf("%d/tcp", port.Port)] = results[target]
		}
	}
	return out
}

// isSNMP reports whether port is the SNMP agent of the node (161/udp).
func isSNMP(port docker.NodePort) bool {
	return port.Protocol == "udp" && port.Port == readiness.SNMPPort
}

// readLabs lists the containerlab containers and returns their labs by name, with the
// management network of each (the netstudio.lab one first, else the first by name) and, with
// topology, the nodes of the topology file of the labs NetStudio did not deploy.
func (c *Collector) readLabs(ctx context.Context, topology bool) (map[string]*api.InventoryLab, []docker.Container, error) {
	containers, err := c.Labs.ContainerList(ctx, map[string]string{labelClabLab: ""})
	if err != nil {
		return nil, nil, fmt.Errorf("list the lab containers: %w", err)
	}
	labs := map[string]*api.InventoryLab{}
	networks := map[string]map[string]bool{}
	for _, ctr := range containers {
		name := ctr.Labels[labelClabLab]
		lab, ok := labs[name]
		if !ok {
			lab = &api.InventoryLab{Name: name, Nodes: []string{}}
			labs[name] = lab
			networks[name] = map[string]bool{}
		}
		if lab.TopologyFile == "" {
			lab.TopologyFile = ctr.Labels[labelClabTopo]
		}
		lab.Nodes = append(lab.Nodes, nodeName(ctr))
		for network := range ctr.Networks {
			if network != "host" && network != "none" {
				networks[name][network] = true
			}
		}
	}
	inspected := map[string]*docker.Network{}
	for name, lab := range labs {
		sort.Strings(lab.Nodes)
		names := make([]string, 0, len(networks[name]))
		for n := range networks[name] {
			names = append(names, n)
		}
		sort.Strings(names)
		for _, networkName := range names {
			network, err := c.network(ctx, inspected, networkName)
			if err != nil {
				return nil, nil, err
			}
			if network == nil {
				continue
			}
			if id, err := strconv.ParseInt(network.Labels[labelLab], 10, 64); err == nil && id > 0 {
				lab.NetstudioLabID = &id
				lab.Network, lab.Subnet = networkName, network.Subnet()
				break
			}
			if lab.Network == "" {
				lab.Network, lab.Subnet = networkName, network.Subnet()
			}
		}
		if lab.NetstudioLabID != nil {
			lab.TopologyFile = ""
		} else if topology {
			lab.TopologyNodes = topologyNodes(lab.TopologyFile)
		}
	}
	return labs, containers, nil
}

// network inspects a network once per inventory; nil when it is gone meanwhile.
func (c *Collector) network(ctx context.Context, seen map[string]*docker.Network, name string) (*docker.Network, error) {
	if n, ok := seen[name]; ok {
		return n, nil
	}
	n, err := c.Labs.NetworkInspect(ctx, name)
	switch {
	case errors.Is(err, docker.ErrNotFound):
		seen[name] = nil
		return nil, nil
	case err != nil:
		return nil, fmt.Errorf("inspect network %s: %w", name, err)
	}
	seen[name] = &n
	return &n, nil
}

// collectVolumes lists the volumes labelled netstudio.lab with their size and reference count.
// A size or count Docker did not give is -1, every one of them when Docker could not
// count the sizes: NetStudio keeps the last size it had, and the rest of the inventory goes.
func (c *Collector) collectVolumes(ctx context.Context, inv *api.Inventory) error {
	volumes, err := c.Labs.VolumeList(ctx, map[string]string{labelLab: ""})
	if err != nil {
		return fmt.Errorf("list the volumes: %w", err)
	}
	if len(volumes) == 0 {
		return nil
	}
	usage, err := c.Labs.VolumeUsage(ctx)
	if err != nil {
		usage = nil
	}
	for _, v := range volumes {
		labID, _ := strconv.ParseInt(v.Labels[labelLab], 10, 64)
		u, ok := usage[v.Name]
		if !ok {
			u = docker.VolumeUsage{SizeBytes: -1, RefCount: -1}
		}
		inv.Volumes = append(inv.Volumes, api.InventoryVolume{
			Name: v.Name, LabID: labID, SizeBytes: u.SizeBytes, RefCount: u.RefCount,
		})
	}
	sort.Slice(inv.Volumes, func(i, j int) bool { return inv.Volumes[i].Name < inv.Volumes[j].Name })
	return nil
}

// Labels of the networks NetStudio creates itself: never offered as external networks.
const labelProbe = "netstudio.probe"

// collectNetworks lists the Docker networks a lab may use as its external management network:
// every network but the host, none and default bridge networks and the ones
// NetStudio creates (netstudio.lab, netstudio.probe), each inspected for its containers.
func (c *Collector) collectNetworks(ctx context.Context, lister NetworkLister) ([]api.InventoryNetwork, error) {
	list, err := lister.NetworkList(ctx)
	if err != nil {
		return nil, fmt.Errorf("list the networks: %w", err)
	}
	ports := c.BridgePorts
	if ports == nil {
		ports = sysBridgePorts
	}
	broad := clabRules(ctx, c.Rules)
	out := []api.InventoryNetwork{}
	for _, item := range list {
		if item.Driver == "host" || item.Driver == "null" || item.Name == "bridge" ||
			item.Labels[labelLab] != "" || item.Labels[labelProbe] != "" {
			continue
		}
		n, err := c.Labs.NetworkInspect(ctx, item.Name)
		switch {
		case errors.Is(err, docker.ErrNotFound):
			continue // removed meanwhile
		case err != nil:
			return nil, fmt.Errorf("inspect network %s: %w", item.Name, err)
		}
		entry := api.InventoryNetwork{
			Name: item.Name, Driver: n.Driver, Subnet: n.Subnet(), Gateway: n.Gateway(),
			IPRange: n.IPRange(), Bridge: n.Bridge(),
			Masquerade: n.Options["com.docker.network.bridge.enable_ip_masquerade"] != "false",
		}
		if entry.Bridge != "" {
			entry.Interfaces = ports(entry.Bridge)
			entry.ClabRules = broad[entry.Bridge]
		}
		for _, e := range n.Containers {
			entry.Containers = append(entry.Containers, api.InventoryEndpoint{Name: e.Name, IPv4: e.IPv4()})
		}
		sort.Slice(entry.Containers, func(i, j int) bool { return entry.Containers[i].Name < entry.Containers[j].Name })
		out = append(out, entry)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	return out, nil
}

// sysBridgePorts returns the ports of a Linux bridge that are not container veths, from
// /sys/class/net/<bridge>/brif (nothing when it cannot be read).
func sysBridgePorts(bridge string) []string {
	if strings.ContainsAny(bridge, "/.") {
		return nil
	}
	entries, err := os.ReadDir(filepath.Join("/sys/class/net", bridge, "brif"))
	if err != nil {
		return nil
	}
	var names []string
	for _, e := range entries {
		if !strings.HasPrefix(e.Name(), "veth") {
			names = append(names, e.Name())
		}
	}
	sort.Strings(names)
	return names
}

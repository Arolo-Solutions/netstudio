package inventory

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/ports"
	"netstudio/daemon/internal/readiness"
)

func TestCollectImagesOnePerReference(t *testing.T) {
	fake := &docker.Fake{}
	fake.Add(docker.Image{ID: "sha256:bb", RepoTags: []string{"nginx:1.29-alpine", "web:latest"}, Size: 50, Layers: []string{"sha256:l1"}})
	fake.Add(docker.Image{ID: "sha256:aa", RepoTags: []string{"<none>:<none>"}, Size: 10})
	fake.Add(docker.Image{ID: "sha256:cc", RepoTags: []string{"ghcr.io/nokia/srlinux:24.10"}, Size: 70, Layers: []string{"sha256:l2", "sha256:l3"}})

	inv, err := (&Collector{Docker: fake}).Collect(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	var refs []string
	for _, image := range inv.Images {
		refs = append(refs, image.Reference)
	}
	want := []string{"ghcr.io/nokia/srlinux:24.10", "nginx:1.29-alpine", "web:latest"}
	if len(refs) != len(want) {
		t.Fatalf("references %v", refs)
	}
	for i := range want {
		if refs[i] != want[i] {
			t.Fatalf("references %v, want %v", refs, want)
		}
	}
	srl := inv.Images[0]
	if srl.ID != "sha256:cc" || srl.SizeBytes != 70 || len(srl.Layers) != 2 {
		t.Errorf("srlinux item %+v", srl)
	}
	if inv.Labs == nil || inv.Containers == nil || inv.Volumes == nil || inv.Ports == nil {
		t.Error("the other lists must be empty, not null")
	}
}

func TestCollectWithoutDocker(t *testing.T) {
	_, err := (&Collector{Docker: &docker.Fake{Err: errors.New("no socket")}}).Collect(context.Background())
	if err == nil {
		t.Fatal("no error when Docker does not answer")
	}
}

type fakePorts struct {
	bound []ports.Bound
	err   error
}

func (f fakePorts) Bound(context.Context) ([]ports.Bound, error) { return f.bound, f.err }

func TestCollectPorts(t *testing.T) {
	c := &Collector{Docker: &docker.Fake{}, Ports: fakePorts{bound: []ports.Bound{
		{Port: 22, Protocol: "tcp", Holder: "sshd (pid 812)"},
		{Port: 20022, Protocol: "tcp", Holder: "container clab-demo-n1", Container: "clab-demo-n1", Lab: "demo"},
	}}}
	inv, err := c.Collect(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	want := []api.InventoryPort{{Port: 22, Protocol: "tcp", Holder: "sshd (pid 812)"},
		{Port: 20022, Protocol: "tcp", Holder: "container clab-demo-n1"}}
	if len(inv.Ports) != 2 || inv.Ports[0] != want[0] || inv.Ports[1] != want[1] {
		t.Errorf("ports %+v", inv.Ports)
	}
	c.Ports = fakePorts{err: errors.New("no /proc")}
	if _, err := c.Collect(context.Background()); err == nil {
		t.Error("no error when the ports cannot be read: a partial inventory would be sent")
	}
}

// fakeLabs is a LabSource with fixed containers, networks and volumes.
type fakeLabs struct {
	containers []docker.Container
	networks   map[string]docker.Network
	volumes    []docker.Volume
	usage      map[string]docker.VolumeUsage
	usageErr   error
	err        error
	inspects   int
}

func (f *fakeLabs) ContainerList(_ context.Context, labels map[string]string) ([]docker.Container, error) {
	if v, ok := labels["containerlab"]; !ok || v != "" {
		return nil, errors.New("the inventory lists every containerlab container")
	}
	return f.containers, f.err
}

func (f *fakeLabs) NetworkInspect(_ context.Context, name string) (docker.Network, error) {
	f.inspects++
	n, ok := f.networks[name]
	if !ok {
		return n, &docker.StatusError{Call: "network inspect", Status: 404, Message: "not found"}
	}
	n.Name = name
	return n, nil
}

func (f *fakeLabs) VolumeList(_ context.Context, labels map[string]string) ([]docker.Volume, error) {
	if v, ok := labels["netstudio.lab"]; !ok || v != "" {
		return nil, errors.New("the inventory lists every netstudio.lab volume")
	}
	return f.volumes, nil
}

func (f *fakeLabs) VolumeUsage(context.Context) (map[string]docker.VolumeUsage, error) {
	return f.usage, f.usageErr
}

func network(subnet string, labels map[string]string) docker.Network {
	var n docker.Network
	n.Labels = labels
	n.IPAM.Config = append(n.IPAM.Config, docker.IPAMConfig{Subnet: subnet})
	return n
}

func ctr(id, lab, node, state string, networks ...string) docker.Container {
	c := docker.Container{ID: id, Name: "clab-" + lab + "-" + node, State: state,
		Labels:   map[string]string{"containerlab": lab, "clab-node-name": node},
		Networks: map[string]string{}}
	for _, n := range networks {
		c.Networks[n] = ""
	}
	return c
}

func TestCollectLabsAndVolumes(t *testing.T) {
	labs := &fakeLabs{
		containers: []docker.Container{
			ctr("c3", "dc-fabric", "spine1", "running", "lab-dc-fabric"),
			ctr("c1", "scratch", "srl1", "running", "clab"),
			ctr("c2", "dc-fabric", "leaf1", "exited", "lab-dc-fabric"),
			ctr("c4", "dc-fabric", "app1", "running", "none"),
			ctr("c5", "gone", "n1", "exited", "deleted-net"),
		},
		networks: map[string]docker.Network{
			"lab-dc-fabric": network("172.20.0.0/24", map[string]string{"netstudio.lab": "12"}),
			"clab":          network("172.20.20.0/24", nil),
		},
		volumes: []docker.Volume{
			{Name: "netstudio-12-31", Labels: map[string]string{"netstudio.lab": "12", "netstudio.volume": "31"}},
			{Name: "netstudio-12-32", Labels: map[string]string{"netstudio.lab": "12"}},
		},
		usage: map[string]docker.VolumeUsage{"netstudio-12-31": {SizeBytes: 1024, RefCount: 1}},
	}
	inv, err := (&Collector{Docker: &docker.Fake{}, Labs: labs}).Collect(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if len(inv.Labs) != 3 {
		t.Fatalf("labs %+v", inv.Labs)
	}
	dc, gone, scratch := inv.Labs[0], inv.Labs[1], inv.Labs[2]
	if dc.Name != "dc-fabric" || dc.NetstudioLabID == nil || *dc.NetstudioLabID != 12 ||
		dc.Network != "lab-dc-fabric" || dc.Subnet != "172.20.0.0/24" ||
		strings.Join(dc.Nodes, ",") != "app1,leaf1,spine1" {
		t.Errorf("NetStudio lab %+v", dc)
	}
	if scratch.Name != "scratch" || scratch.NetstudioLabID != nil || scratch.Network != "clab" ||
		scratch.Subnet != "172.20.20.0/24" {
		t.Errorf("unmanaged lab %+v", scratch)
	}
	if gone.NetstudioLabID != nil || gone.Network != "" {
		t.Errorf("lab whose network is gone %+v", gone)
	}
	if labs.inspects != 3 {
		t.Errorf("%d network inspects, want one per network", labs.inspects)
	}
	if len(inv.Containers) != 5 {
		t.Fatalf("containers %+v", inv.Containers)
	}
	if c := inv.Containers[1]; c.Lab != "dc-fabric" || c.Node != "leaf1" || c.State != "exited" ||
		c.ID != "c2" || c.Name != "clab-dc-fabric-leaf1" {
		t.Errorf("container %+v", c)
	}
	if len(inv.Volumes) != 2 || inv.Volumes[0] != (api.InventoryVolume{Name: "netstudio-12-31", LabID: 12, SizeBytes: 1024, RefCount: 1}) ||
		inv.Volumes[1].SizeBytes != -1 {
		t.Errorf("volumes %+v", inv.Volumes)
	}
}

// TestCollectVolumesWithoutSizes: Docker did not count the volume sizes in time. The rest of
// the inventory (images, lab states, ports) still goes, the volumes with a size of -1, which
// NetStudio reads as "not counted" and keeps the last size it had.
func TestCollectVolumesWithoutSizes(t *testing.T) {
	labs := &fakeLabs{
		containers: []docker.Container{ctr("c1", "scratch", "srl1", "running", "clab")},
		volumes:    []docker.Volume{{Name: "netstudio-12-31", Labels: map[string]string{"netstudio.lab": "12"}}},
		usageErr:   errors.New("Docker disk usage: context deadline exceeded"),
	}
	inv, err := (&Collector{Docker: &docker.Fake{}, Labs: labs}).Collect(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if len(inv.Labs) != 1 || len(inv.Volumes) != 1 ||
		inv.Volumes[0] != (api.InventoryVolume{Name: "netstudio-12-31", LabID: 12, SizeBytes: -1, RefCount: -1}) {
		t.Errorf("labs %+v, volumes %+v", inv.Labs, inv.Volumes)
	}
}

func TestCollectLabsDockerError(t *testing.T) {
	labs := &fakeLabs{err: errors.New("socket closed")}
	if _, err := (&Collector{Docker: &docker.Fake{}, Labs: labs}).Collect(context.Background()); err == nil {
		t.Fatal("a partial inventory would make every lab look gone")
	}
}

func TestCollectHandRunLabTopology(t *testing.T) {
	dir := t.TempDir()
	topo := filepath.Join(dir, "topology.clab.yml")
	data := "name: multivendor\ntopology:\n  nodes:\n    r1-srl: {kind: nokia_srlinux}\n    r4-xe: {kind: cisco_c8000v}\n"
	if err := os.WriteFile(topo, []byte(data), 0o644); err != nil {
		t.Fatal(err)
	}
	r1 := ctr("c1", "multivendor", "r1-srl", "running", "clab-devmgmt")
	r1.ImageID = "sha256:aa"
	r1.Labels["clab-node-kind"] = "nokia_srlinux"
	r1.Labels["clab-topo-file"] = topo
	r4 := ctr("c2", "multivendor-r4", "r4-xe", "running", "clab-devmgmt")
	r4.Labels["clab-topo-file"] = filepath.Join(dir, "gone.clab.yml")
	ns := ctr("c3", "dc-fabric", "spine1", "running", "lab-dc-fabric")
	ns.Labels["clab-topo-file"] = topo
	labs := &fakeLabs{
		containers: []docker.Container{r1, r4, ns},
		networks: map[string]docker.Network{
			"clab-devmgmt":  network("172.31.0.0/24", nil),
			"lab-dc-fabric": network("172.20.0.0/24", map[string]string{"netstudio.lab": "12"}),
		},
	}
	inv, err := (&Collector{Docker: &docker.Fake{}, Labs: labs}).Collect(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	dc, mv, r4lab := inv.Labs[0], inv.Labs[1], inv.Labs[2]
	if dc.TopologyFile != "" || dc.TopologyNodes != nil {
		t.Errorf("a NetStudio lab has no topology fields: %+v", dc)
	}
	if mv.TopologyFile != topo || strings.Join(mv.TopologyNodes, ",") != "r1-srl,r4-xe" {
		t.Errorf("hand-run lab %+v", mv)
	}
	if r4lab.TopologyFile == "" || r4lab.TopologyNodes != nil {
		t.Errorf("a file that is gone gives no nodes: %+v", r4lab)
	}
	c := inv.Containers[1]
	if c.Node != "r1-srl" || c.Kind != "nokia_srlinux" || c.ImageID != "sha256:aa" || c.TopologyFile != topo {
		t.Errorf("container %+v", c)
	}
}

func TestTopologyNodesLimits(t *testing.T) {
	dir := t.TempDir()
	big := filepath.Join(dir, "big.clab.yml")
	if err := os.WriteFile(big, make([]byte, MaxTopologyBytes+1), 0o644); err != nil {
		t.Fatal(err)
	}
	bad := filepath.Join(dir, "bad.clab.yml")
	if err := os.WriteFile(bad, []byte("topology: ["), 0o644); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{"", "relative.clab.yml", big, bad, dir} {
		if got := topologyNodes(path); got != nil {
			t.Errorf("%q: %v", path, got)
		}
	}
}

// listingLabs is a fakeLabs that also lists its networks (NetworkLister).
type listingLabs struct {
	fakeLabs
}

func (f *listingLabs) NetworkList(context.Context) ([]docker.Network, error) {
	var out []docker.Network
	for name, n := range f.networks {
		n.Name = name
		n.Containers = nil
		out = append(out, n)
	}
	return out, nil
}

func TestCollectNetworks(t *testing.T) {
	ext := network("172.31.0.0/24", nil)
	ext.ID, ext.Driver = "9e0a2a7bb79a0123", "bridge"
	ext.IPAM.Config[0].Gateway = "172.31.0.250"
	ext.IPAM.Config[0].IPRange = "172.31.0.128/26"
	ext.Options = map[string]string{"com.docker.network.bridge.enable_ip_masquerade": "false"}
	ext.Containers = map[string]docker.NetworkEndpoint{
		"b": {Name: "pe2", IPv4Address: "172.31.0.30/24"},
		"a": {Name: "clab-multivendor-r1-srl", IPv4Address: "172.31.0.20/24"},
	}
	host := network("", nil)
	host.Driver = "host"
	labs := &listingLabs{fakeLabs{networks: map[string]docker.Network{
		"clab-devmgmt":              ext,
		"lab-dc-fabric":             network("172.20.0.0/24", map[string]string{"netstudio.lab": "12"}),
		"netstudio-isolation-check": network("", map[string]string{"netstudio.probe": "isolation"}),
		"bridge":                    network("172.17.0.0/16", nil),
		"host":                      host,
	}}}
	ports := func(bridge string) []string {
		if bridge == "br-9e0a2a7bb79a" {
			return []string{"ens19"}
		}
		return nil
	}
	rules := fakeRules{
		`-A DOCKER-USER -i br-9e0a2a7bb79a -m comment --comment "set by containerlab" -j ACCEPT`,
		`-A DOCKER-USER -o br-9e0a2a7bb79a -m comment --comment "set by containerlab" -j ACCEPT`,
		`-A DOCKER-USER -i br-9e0a2a7bb79a -o br-9e0a2a7bb79a -m comment --comment "set by netstudio" -j ACCEPT`,
		`-A DOCKER-USER -i br-other -m comment --comment "set by containerlab" -j ACCEPT`,
		`-A DOCKER-USER -j RETURN`,
	}
	inv, err := (&Collector{Docker: &docker.Fake{}, Labs: labs, BridgePorts: ports, Rules: rules}).Collect(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if got := (*inv.Networks)[0].ClabRules; len(got) != 2 || got[0] != rules[0] || got[1] != rules[1] {
		t.Errorf("containerlab rules %q", got)
	}
	inv, err = (&Collector{Docker: &docker.Fake{}, Labs: labs, BridgePorts: ports}).Collect(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if (*inv.Networks)[0].ClabRules != nil {
		t.Error("containerlab rules without a rule reader")
	}
	if inv.Networks == nil || len(*inv.Networks) != 1 {
		t.Fatalf("networks %+v", inv.Networks)
	}
	n := (*inv.Networks)[0]
	if n.Name != "clab-devmgmt" || n.Driver != "bridge" || n.Subnet != "172.31.0.0/24" || n.Gateway != "172.31.0.250" ||
		n.IPRange != "172.31.0.128/26" || n.Bridge != "br-9e0a2a7bb79a" || strings.Join(n.Interfaces, ",") != "ens19" || n.Masquerade {
		t.Errorf("network %+v", n)
	}
	if len(n.Containers) != 2 || n.Containers[0] != (api.InventoryEndpoint{Name: "clab-multivendor-r1-srl", IPv4: "172.31.0.20"}) {
		t.Errorf("containers %+v", n.Containers)
	}

	// A source that cannot list networks leaves them out (an older daemon's inventory).
	inv, err = (&Collector{Docker: &docker.Fake{}, Labs: &labs.fakeLabs}).Collect(context.Background())
	if err != nil || inv.Networks != nil {
		t.Errorf("networks without a lister: %+v %v", inv.Networks, err)
	}
}

// fakeRules answers `iptables -S DOCKER-USER` with its lines.
type fakeRules []string

func (f fakeRules) Rules(_ context.Context, chain string) ([]string, error) {
	if chain != "DOCKER-USER" {
		return nil, nil
	}
	return f, nil
}

// fakeProber answers SSH ready for the addresses of ready and records what it was asked.
type fakeProber struct {
	ready  map[string]bool
	asked  []string
	opened []string
}

func (f *fakeProber) Probe(_ context.Context, addrs []string) map[string]bool {
	f.asked = append(f.asked, addrs...)
	out := map[string]bool{}
	for _, a := range addrs {
		out[a] = f.ready[a]
	}
	return out
}

// Open answers the "host:port" targets listed in ready, false for the others.
func (f *fakeProber) Open(_ context.Context, targets []string) map[string]bool {
	f.opened = append(f.opened, targets...)
	out := map[string]bool{}
	for _, t := range targets {
		out[t] = f.ready[t]
	}
	return out
}

// SNMP answers the addresses listed in ready under "snmp:<addr>", false for the others.
func (f *fakeProber) SNMP(_ context.Context, addrs []string) map[string]bool {
	out := map[string]bool{}
	for _, a := range addrs {
		out[a] = f.ready["snmp:"+a]
	}
	return out
}

// readinessLabs is a NetStudio lab with a booting node, a ready one, one off the
// management network and an exited one, plus a hand-run lab.
func readinessLabs() *fakeLabs {
	booting := ctr("c1", "dc-fabric", "r4-xe", "running", "lab-dc-fabric")
	booting.Networks["lab-dc-fabric"] = "172.20.0.11"
	booting.Health = docker.HealthStarting
	ready := ctr("c2", "dc-fabric", "spine1", "running", "lab-dc-fabric")
	ready.Networks["lab-dc-fabric"] = "172.20.0.12"
	ready.Health = docker.HealthHealthy
	off := ctr("c3", "dc-fabric", "app1", "running", "none")
	exited := ctr("c4", "dc-fabric", "leaf1", "exited", "lab-dc-fabric")
	exited.Networks["lab-dc-fabric"] = "172.20.0.14"
	hand := ctr("c5", "scratch", "srl1", "running", "clab")
	hand.Networks["clab"] = "172.20.20.2"
	return &fakeLabs{
		containers: []docker.Container{booting, ready, off, exited, hand},
		networks: map[string]docker.Network{
			"lab-dc-fabric": network("172.20.0.0/24", map[string]string{"netstudio.lab": "12"}),
			"clab":          network("172.20.20.0/24", nil),
		},
	}
}

func TestCollectHealthAndSSH(t *testing.T) {
	prober := &fakeProber{ready: map[string]bool{"172.20.0.12": true, "172.20.20.2": true}}
	inv, err := (&Collector{Docker: &docker.Fake{}, Labs: readinessLabs(), Prober: prober}).Collect(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	got := map[string]api.InventoryContainer{}
	for _, c := range inv.Containers {
		got[c.Node] = c
	}
	if c := got["r4-xe"]; c.Health != "starting" || c.SSHReady == nil || *c.SSHReady {
		t.Errorf("booting node %+v", c)
	}
	if c := got["spine1"]; c.Health != "healthy" || c.SSHReady == nil || !*c.SSHReady {
		t.Errorf("ready node %+v", c)
	}
	if c := got["app1"]; c.Health != "" || c.SSHReady != nil {
		t.Errorf("a node off the management network is not probed: %+v", c)
	}
	if c := got["leaf1"]; c.SSHReady != nil {
		t.Errorf("an exited node is not probed: %+v", c)
	}
	if c := got["srl1"]; c.SSHReady == nil || !*c.SSHReady {
		t.Errorf("hand-run node %+v", c)
	}
	if strings.Join(prober.asked, ",") != "172.20.0.11,172.20.0.12,172.20.20.2" {
		t.Errorf("probed %v", prober.asked)
	}
	if !(&readiness.Tracker{}).Pending(InventoryNodes(inv.Containers)) {
		t.Error("a booting node keeps the fast cadence")
	}

	// Without a prober (tests, or a host without the probe) nothing is probed.
	inv, _ = (&Collector{Docker: &docker.Fake{}, Labs: readinessLabs()}).Collect(context.Background())
	for _, c := range inv.Containers {
		if c.SSHReady != nil {
			t.Errorf("probed without a prober: %+v", c)
		}
	}
}

func TestReadinessReport(t *testing.T) {
	labs := readinessLabs()
	prober := &fakeProber{ready: map[string]bool{"172.20.0.11": true, "172.20.0.12": true, "172.20.20.2": true}}
	c := &Collector{Docker: &docker.Fake{}, Labs: labs, Prober: prober}
	report, err := c.Readiness(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if len(report.Containers) != 5 {
		t.Fatalf("containers %+v", report.Containers)
	}
	first := report.Containers[0]
	if first.Lab != "dc-fabric" || first.Node != "app1" || first.LabID == nil || *first.LabID != 12 {
		t.Errorf("first %+v", first)
	}
	if last := report.Containers[4]; last.Lab != "scratch" || last.LabID != nil {
		t.Errorf("hand-run %+v", last)
	}
	tracker := &readiness.Tracker{}
	if !tracker.Pending(ReadinessNodes(report.Containers)) {
		t.Error("r4-xe answers SSH but its health is starting: still booting")
	}
	labs.containers[0].Health = docker.HealthHealthy
	report, _ = c.Readiness(context.Background())
	if tracker.Pending(ReadinessNodes(report.Containers)) {
		t.Errorf("every running node ready: %+v", report.Containers)
	}
	labs.err = errors.New("socket closed")
	if _, err := c.Readiness(context.Background()); err == nil {
		t.Error("no error when Docker does not answer")
	}
}

// TestCollectServicePorts: each published TCP node port of a running node on the management
// network is opened on its management address, 161/udp gets an SNMP GET; other UDP ports are
// not probed, nor a node off the network.
func TestCollectServicePorts(t *testing.T) {
	labs := readinessLabs()
	labs.containers[1].NodePorts = []docker.NodePort{{Port: 22, Protocol: "tcp"}, {Port: 57400, Protocol: "tcp"}, {Port: 161, Protocol: "udp"}, {Port: 53, Protocol: "udp"}}
	labs.containers[2].NodePorts = []docker.NodePort{{Port: 3000, Protocol: "tcp"}}
	prober := &fakeProber{ready: map[string]bool{"172.20.0.12": true, "172.20.0.12:22": true, "snmp:172.20.0.12": true}}
	collector := &Collector{Docker: &docker.Fake{}, Labs: labs, Prober: prober}
	inv, err := collector.Collect(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	got := map[string]api.InventoryContainer{}
	for _, c := range inv.Containers {
		got[c.Node] = c
	}
	want := map[string]bool{"22/tcp": true, "57400/tcp": false, "161/udp": true}
	if s := got["spine1"].ServicePorts; len(s) != 3 || s["22/tcp"] != want["22/tcp"] || s["57400/tcp"] != want["57400/tcp"] || s["161/udp"] != want["161/udp"] {
		t.Errorf("spine1 services %v, want %v", s, want)
	}
	if got["app1"].ServicePorts != nil || got["r4-xe"].ServicePorts != nil {
		t.Errorf("not probed: app1 %v, r4-xe %v", got["app1"].ServicePorts, got["r4-xe"].ServicePorts)
	}
	report, err := collector.Readiness(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range report.Containers {
		if c.Node == "spine1" && len(c.ServicePorts) != 3 {
			t.Errorf("readiness report %v", c.ServicePorts)
		}
	}
}

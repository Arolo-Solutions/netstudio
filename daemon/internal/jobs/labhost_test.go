//go:build linux && labhost

// Lab host check of the lab jobs on a lab host: the real handlers, with Docker, the
// containerlab library and iptables, on linux-3 (tests/topologies/linux-3.json as NetStudio
// renders it). Build it with
// `go test -c -tags labhost ./internal/jobs` and run the binary as root on a Linux lab host with
// Docker: `sudo ./jobs.test -test.run '^TestLabHost$'`.
package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/clab"
	"netstudio/daemon/internal/docker"
)

const (
	hostLab    = "m53-linux3"
	hostVolume = "netstudio-53-10"
	hostMarker = "/data/m53-keep.txt"
)

// hostTopology is linux-3 as render_clab_yaml writes it: every node on the
// management network has its address, n3 is an app off the network with a volume.
const hostTopology = `name: m53-linux3
prefix: clab
mgmt:
  network: lab-m53-linux3
  ipv4-subnet: 172.20.250.0/24
  ipv4-gw: 172.20.250.1
  external-access: false
topology:
  nodes:
    n1:
      kind: linux
      image: ghcr.io/srl-labs/network-multitool:latest
      mgmt-ipv4: 172.20.250.11
    n2:
      kind: linux
      image: ghcr.io/srl-labs/network-multitool:latest
      mgmt-ipv4: 172.20.250.12
    n3:
      kind: linux
      image: ghcr.io/srl-labs/network-multitool:latest
      network-mode: none
      volumes:
        - netstudio-53-10:/data
  links:
    - endpoints: ["n1:eth1", "n2:eth1"]
    - endpoints: ["n2:eth2", "n3:eth1"]
`

// otherLab is a second lab on its own bridge: two labs must not reach each other.
const otherLab = "m53-other"

const otherTopology = `name: m53-other
prefix: clab
mgmt:
  network: lab-m53-other
  ipv4-subnet: 172.20.251.0/24
  ipv4-gw: 172.20.251.1
  external-access: false
topology:
  nodes:
    o1:
      kind: linux
      image: ghcr.io/srl-labs/network-multitool:latest
      mgmt-ipv4: 172.20.251.11
`

func (r *labHostRun) deployOther() DeployResult {
	r.t.Helper()
	return r.must(LabDeploy, map[string]any{
		"lab_id": 54, "name": otherLab, "yaml": otherTopology, "files": []any{},
		"network": map[string]any{"outbound": false}, "volumes": []any{},
	}).(DeployResult)
}

// execIn runs a shell command in a node of lab, like exec.
func (r *labHostRun) execIn(lab, node, cmd string, wantOK bool) string {
	r.t.Helper()
	out, err := exec.Command("docker", "exec", "clab-"+lab+"-"+node, "sh", "-c", cmd).CombinedOutput()
	if (err == nil) != wantOK {
		r.t.Fatalf("%s/%s: %q: error %v (want ok %v): %s", lab, node, cmd, err, wantOK, out)
	}
	r.t.Logf("M53: %s/%s: %s -> ok %v", lab, node, cmd, err == nil)
	return strings.TrimSpace(string(out))
}

// stepLog prints the job log lines as they come.
type stepLog struct{ t *testing.T }

func (o stepLog) Log(format string, args ...any) { o.t.Logf("    | "+format, args...) }
func (o stepLog) Progress(int, string)           {}

type labHostRun struct {
	t    *testing.T
	labs *Labs
	d    *docker.Socket
	// tag starts the log lines (M53 when empty).
	tag string
}

func (r *labHostRun) prefix() string {
	if r.tag == "" {
		return "M53"
	}
	return r.tag
}

func (r *labHostRun) job(jobType string, payload any) (any, error) {
	r.t.Helper()
	data, _ := json.Marshal(payload)
	dispatcher := NewDispatcher(nil, quiet())
	r.labs.Register(dispatcher)
	start := time.Now()
	r.t.Logf("%s: %s %s", r.prefix(), jobType, data[:min(len(data), 120)])
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
	defer cancel()
	res, err := dispatcher.handlers[jobType](ctx, api.Job{ID: 1, Type: jobType, Payload: data}, stepLog{r.t})
	out, _ := json.Marshal(res)
	r.t.Logf("%s: %s done in %s, error %v, result %s", r.prefix(), jobType, time.Since(start).Round(100*time.Millisecond), err, out)
	return res, err
}

func (r *labHostRun) must(jobType string, payload any) any {
	r.t.Helper()
	res, err := r.job(jobType, payload)
	if err != nil {
		r.t.Fatalf("%s: %v", jobType, err)
	}
	return res
}

// exec runs a shell command in a node and returns its output; it fails the test when the
// exit code is not the expected one.
func (r *labHostRun) exec(node, cmd string, wantOK bool) string {
	r.t.Helper()
	out, err := exec.Command("docker", "exec", "clab-"+hostLab+"-"+node, "sh", "-c", cmd).CombinedOutput()
	if (err == nil) != wantOK {
		r.t.Fatalf("%s: %q: error %v (want ok %v): %s", node, cmd, err, wantOK, out)
	}
	r.t.Logf("M53: %s: %s -> ok %v", node, cmd, err == nil)
	return strings.TrimSpace(string(out))
}

func (r *labHostRun) deploy(recreate bool) DeployResult {
	r.t.Helper()
	return r.must(LabDeploy, map[string]any{
		"lab_id": 53, "name": hostLab, "yaml": hostTopology, "files": []any{},
		"network": map[string]any{"outbound": false},
		"volumes": []map[string]any{{"id": 10, "docker_name": hostVolume, "recreate": recreate}},
	}).(DeployResult)
}

func (r *labHostRun) destroyed() {
	r.t.Helper()
	res := r.must(LabDestroy, map[string]any{"name": hostLab}).(DestroyResult)
	if !res.OK || len(res.Leftovers) > 0 {
		r.t.Fatalf("destroy left %v", res.Leftovers)
	}
	ctx := context.Background()
	if list, _ := r.d.ContainerList(ctx, map[string]string{labelClabLab: hostLab}); len(list) > 0 {
		r.t.Fatalf("containers left: %+v", list)
	}
	if _, err := r.d.NetworkInspect(ctx, "lab-"+hostLab); !errors.Is(err, docker.ErrNotFound) {
		r.t.Fatalf("network left: %v", err)
	}
	if ns := parkNetns(r.t); len(ns) > 0 {
		r.t.Fatalf("parking netns left: %v", ns)
	}
	if _, err := r.d.VolumeInspect(ctx, hostVolume); err != nil {
		r.t.Fatalf("destroy removed the volume: %v", err)
	}
	r.t.Logf("M53: destroyed: no container, no network, no parking netns; volume %s kept", hostVolume)
}

func parkNetns(t *testing.T) []string {
	entries, err := os.ReadDir("/run/netns")
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		t.Fatal(err)
	}
	var names []string
	for _, e := range entries {
		if strings.HasPrefix(e.Name(), clab.ParkPrefix+"clab-"+hostLab+"-") {
			names = append(names, e.Name())
		}
	}
	return names
}

func states(nodes []NodeState) map[string]NodeState {
	m := map[string]NodeState{}
	for _, n := range nodes {
		m[n.Name] = n
	}
	return m
}

func wantStates(t *testing.T, nodes []NodeState, state string) map[string]NodeState {
	t.Helper()
	m := states(nodes)
	for _, n := range []string{"n1", "n2", "n3"} {
		if m[n].State != state || m[n].ContainerID == "" {
			t.Fatalf("node %s: %+v, want %s", n, m[n], state)
		}
	}
	return m
}

func TestLabHost(t *testing.T) {
	if os.Geteuid() != 0 {
		t.Fatal("run as root: containerlab creates veths and namespaces")
	}
	dir, err := filepath.Abs("labs")
	if err != nil {
		t.Fatal(err)
	}
	d := docker.NewSocket(docker.DefaultSocket)
	r := &labHostRun{t: t, d: d, labs: &Labs{Docker: d, Clab: clab.Library{}, Firewall: IPTables{}, Dir: dir}}
	t.Cleanup(func() {
		if t.Failed() {
			t.Log("M53: failed: destroying what is left")
			_, _ = r.job(LabDestroy, map[string]any{"name": hostLab})
			_, _ = r.job(LabDestroy, map[string]any{"name": otherLab, "yaml": otherTopology})
		}
	})
	ctx := context.Background()

	// 1. Deploy: bridge with NetStudio's options, volume created, nodes with their addresses.
	res := r.deploy(false)
	if len(res.Volumes) != 1 || res.Volumes[0].Status != VolumeCreated {
		t.Fatalf("volumes %+v", res.Volumes)
	}
	first := wantStates(t, res.Nodes, "running")
	if first["n1"].MgmtIPv4 != "172.20.250.11" || first["n2"].MgmtIPv4 != "172.20.250.12" || first["n3"].MgmtIPv4 != "" {
		t.Fatalf("addresses %+v", first)
	}
	n, err := d.NetworkInspect(ctx, "lab-"+hostLab)
	if err != nil || n.Labels[labelLab] != "53" || n.Options[optionMasquerade] != "false" ||
		n.Options["com.docker.network.bridge.gateway_mode_ipv4"] != "" {
		t.Fatalf("network %+v %v", n, err)
	}
	t.Logf("M53: network %s: labels %v, options %v", n.Name, n.Labels, n.Options)
	mounts, _ := exec.Command("docker", "inspect", "-f", "{{range .Mounts}}{{.Type}} {{.Name}} {{.Destination}}{{end}}",
		"clab-"+hostLab+"-n3").CombinedOutput()
	if got := strings.TrimSpace(string(mounts)); got != "volume "+hostVolume+" /data" {
		t.Fatalf("n3 mounts %q", got)
	}
	t.Logf("M53: n3 mount: %s", strings.TrimSpace(string(mounts)))
	r.exec("n1", "ping -c 2 -W 2 n2", true)
	r.exec("n1", "ping -c 1 -W 2 1.1.1.1", false)
	r.exec("n1", "ip addr add 10.0.12.1/30 dev eth1", true)
	r.exec("n2", "ip addr add 10.0.12.2/30 dev eth1", true)
	r.exec("n1", "ping -c 2 -W 2 10.0.12.2", true)
	r.exec("n3", "echo m53-kept > "+hostMarker, true)

	// 1b. A second lab on its own bridge: no node of one lab answers from the other, in either
	// direction (Docker drops what is forwarded between the bridges). The gateways are
	// left out: they are addresses of the lab host itself, which every node reaches (INPUT, not
	// forwarded), whichever bridge the address is on.
	wantOther := states(r.deployOther().Nodes)
	if wantOther["o1"].State != "running" || wantOther["o1"].MgmtIPv4 != "172.20.251.11" {
		t.Fatalf("other lab %+v", wantOther)
	}
	r.execIn(otherLab, "o1", "ping -c 2 -W 2 172.20.251.1", true)
	r.exec("n1", "ping -c 2 -W 2 172.20.251.11", false)
	r.exec("n2", "ping -c 2 -W 2 172.20.251.11", false)
	r.execIn(otherLab, "o1", "ping -c 2 -W 2 172.20.250.11", false)
	r.execIn(otherLab, "o1", "ping -c 2 -W 2 172.20.250.12", false)
	t.Log("M53: two labs: no ping across the lab bridges")
	// The lab folder of the other lab is gone (daemon reinstalled) while its containers run: a
	// new deploy writes the topology of the job back and replaces them (lab.deploy teardown).
	if err := os.RemoveAll(filepath.Join(dir, otherLab)); err != nil {
		t.Fatal(err)
	}
	if again := states(r.deployOther().Nodes); again["o1"].State != "running" ||
		again["o1"].ContainerID == wantOther["o1"].ContainerID {
		t.Fatalf("deploy without the lab folder %+v", again)
	}
	if res := r.must(LabDestroy, map[string]any{"name": otherLab}).(DestroyResult); !res.OK {
		t.Fatalf("destroy of the other lab left %v", res.Leftovers)
	}
	if list, _ := d.ContainerList(ctx, map[string]string{labelClabLab: otherLab}); len(list) > 0 {
		t.Fatalf("containers of the other lab left: %+v", list)
	}

	// 2. Inspect.
	inspect := r.must(LabInspect, map[string]any{"name": hostLab}).(InspectResult)
	wantStates(t, inspect.Nodes, "running")
	if len(inspect.Links) != 2 {
		t.Fatalf("links %+v", inspect.Links)
	}

	// 3. A volume in use is refused.
	res3, err := r.job(VolumesRemove, map[string]any{"volumes": []map[string]string{{"docker_name": hostVolume}}})
	if vols, _ := res3.(VolumesResult); !errors.Is(err, ErrVolumeInUse) || len(vols.Volumes) != 1 || vols.Volumes[0].Status != VolumeInUse {
		t.Fatalf("remove while running: %+v %v", res3, err)
	}

	// 4. Pause and resume: same containers, links parked then back.
	paused := wantStates(t, r.must(LabStopNodes, map[string]any{"name": hostLab}).(NodesResult).Nodes, "exited")
	if ns := parkNetns(t); len(ns) != 3 {
		t.Fatalf("parking netns after pause: %v", ns)
	}
	resumed := wantStates(t, r.must(LabStartNodes, map[string]any{"name": hostLab}).(NodesResult).Nodes, "running")
	for _, node := range []string{"n1", "n2", "n3"} {
		if paused[node].ContainerID != first[node].ContainerID || resumed[node].ContainerID != first[node].ContainerID ||
			resumed[node].MgmtIPv4 != first[node].MgmtIPv4 {
			t.Fatalf("node %s changed: %+v %+v %+v", node, first[node], paused[node], resumed[node])
		}
	}
	if ns := parkNetns(t); len(ns) != 0 {
		t.Fatalf("parking netns after resume: %v", ns)
	}
	r.exec("n1", "ping -c 2 -W 2 n2", true)
	if got := r.exec("n3", "cat "+hostMarker, true); got != "m53-kept" {
		t.Fatalf("file after resume %q", got)
	}

	// 5. Node restart.
	restarted := r.must(NodeRestart, map[string]any{"lab": hostLab, "node": "n2"}).(RestartResult)
	if restarted.Node.State != "running" || restarted.Node.ContainerID != first["n2"].ContainerID {
		t.Fatalf("restart %+v", restarted)
	}
	r.exec("n1", "ping -c 2 -W 2 n2", true)

	// 5b. A node whose container exited outside containerlab: its netns
	// went, and the veths of its links with it, on both sides. The restart recreates them.
	if out, err := exec.Command("docker", "stop", "-t", "1", "clab-"+hostLab+"-n2").CombinedOutput(); err != nil {
		t.Fatalf("docker stop n2: %v %s", err, out)
	}
	r.exec("n1", "ip link show eth1", false)
	relinked := r.must(NodeRestart, map[string]any{"lab": hostLab, "node": "n2"}).(RestartResult)
	if relinked.Node.State != "running" || relinked.Node.ContainerID != first["n2"].ContainerID {
		t.Fatalf("restart of an exited node %+v", relinked)
	}
	r.exec("n2", "ip link show eth1", true)
	r.exec("n2", "ip link show eth2", true)
	r.exec("n3", "ip link show eth1", true)
	// The addresses set by hand went with the old veths.
	r.exec("n1", "ip addr add 10.0.12.1/30 dev eth1", true)
	r.exec("n2", "ip addr add 10.0.12.2/30 dev eth1", true)
	r.exec("n1", "ping -c 2 -W 2 10.0.12.2", true)
	t.Log("M53: exited node restarted with its links recreated")

	// 6. Destroy a paused lab: nothing left but the volume.
	r.must(LabStopNodes, map[string]any{"name": hostLab})
	r.destroyed()

	// 7. Deploy again: the volume and its file are back.
	res = r.deploy(false)
	if res.Volumes[0].Status != VolumeExisting {
		t.Fatalf("volumes %+v", res.Volumes)
	}
	if got := r.exec("n3", "cat "+hostMarker, true); got != "m53-kept" {
		t.Fatalf("file after destroy and deploy %q", got)
	}
	r.destroyed()

	// 8. Deploy with the volume recreated empty.
	res = r.deploy(true)
	if res.Volumes[0].Status != VolumeCreated {
		t.Fatalf("volumes %+v", res.Volumes)
	}
	r.exec("n3", "test -e "+hostMarker, false)
	r.destroyed()

	// 9. Remove the volume, then again.
	vols := r.must(VolumesRemove, map[string]any{"volumes": []map[string]string{{"docker_name": hostVolume}}}).(VolumesResult)
	if vols.Volumes[0].Status != VolumeRemoved {
		t.Fatalf("remove %+v", vols)
	}
	vols = r.must(VolumesRemove, map[string]any{"volumes": []map[string]string{{"docker_name": hostVolume}}}).(VolumesResult)
	if vols.Volumes[0].Status != VolumeAbsent {
		t.Fatalf("remove again %+v", vols)
	}
	if _, err := os.Stat(filepath.Join(dir, hostLab)); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("lab folder left: %v", err)
	}
	t.Log("M53: OK")
}

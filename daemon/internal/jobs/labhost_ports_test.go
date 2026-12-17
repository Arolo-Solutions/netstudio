//go:build linux && labhost

// Lab host check of the host port reporting on a lab host: the port
// listing of the inventory sees a port taken by `nc -l` and the ports of a lab, lab.deploy
// refuses a taken port at once, and a conflict the check cannot see (check off) still gives
// ErrPortInUse from Docker. Build it with
// `go test -c -tags labhost ./internal/jobs` and run the binary as root on a Linux lab host with
// Docker:
// `sudo ./jobs.test -test.run TestLabHostPorts`.
package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"netstudio/daemon/internal/clab"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/inventory"
	"netstudio/daemon/internal/ports"
)

const (
	portsLabA  = "m63-ports-a"
	portsLabB  = "m63-ports-b"
	portTaken  = 20901 // nc -l, TCP
	portUDP    = 20902 // nc -u -l, UDP
	portLab    = 20903 // published by lab A, TCP
	portLabUDP = 20904 // published by lab A, UDP
)

// portsTopology is a one-node lab publishing the given ports.
func portsTopology(name string, subnet int, ports ...string) string {
	quoted := make([]string, len(ports))
	for i, p := range ports {
		quoted[i] = fmt.Sprintf("%q", p)
	}
	return fmt.Sprintf(`name: %[1]s
prefix: clab
mgmt:
  network: lab-%[1]s
  ipv4-subnet: 172.20.%[2]d.0/24
  ipv4-gw: 172.20.%[2]d.1
  external-access: false
topology:
  nodes:
    n1:
      kind: linux
      image: ghcr.io/srl-labs/network-multitool:latest
      mgmt-ipv4: 172.20.%[2]d.11
      ports: [%[3]s]
`, name, subnet, strings.Join(quoted, ", "))
}

func portsPayloadFor(name string, labID, subnet int, ports ...string) map[string]any {
	return map[string]any{
		"lab_id": labID, "name": name, "yaml": portsTopology(name, subnet, ports...), "files": []any{},
		"network": map[string]any{"outbound": false}, "volumes": []any{},
	}
}

// holder returns the holder of port/protocol in the listing, "" when the port is free.
func holder(t *testing.T, l *ports.Lister, port int, protocol string) ports.Bound {
	t.Helper()
	bound, err := l.Bound(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	for _, b := range bound {
		if b.Port == port && b.Protocol == protocol {
			return b
		}
	}
	return ports.Bound{}
}

// startNC runs nc listening on a port and returns a function that stops it.
func startNC(t *testing.T, args ...string) func() {
	t.Helper()
	cmd := exec.Command("nc", args...)
	if err := cmd.Start(); err != nil {
		t.Fatalf("nc %v: %v", args, err)
	}
	stop := func() {
		_ = cmd.Process.Kill()
		_ = cmd.Wait()
	}
	t.Cleanup(stop)
	time.Sleep(500 * time.Millisecond)
	t.Logf("M63: nc %s started (pid %d)", strings.Join(args, " "), cmd.Process.Pid)
	return stop
}

// noLab checks that a lab left nothing on the host.
func noLab(t *testing.T, d *docker.Socket, name string) {
	t.Helper()
	ctx := context.Background()
	if list, _ := d.ContainerList(ctx, map[string]string{labelClabLab: name}); len(list) > 0 {
		t.Fatalf("lab %s: containers left: %+v", name, list)
	}
	if _, err := d.NetworkInspect(ctx, "lab-"+name); !errors.Is(err, docker.ErrNotFound) {
		t.Fatalf("lab %s: network left: %v", name, err)
	}
}

func TestLabHostPorts(t *testing.T) {
	if os.Geteuid() != 0 {
		t.Fatal("run as root: the sockets of every process and containerlab")
	}
	dir, err := filepath.Abs("labs")
	if err != nil {
		t.Fatal(err)
	}
	d := docker.NewSocket(docker.DefaultSocket)
	lister := &ports.Lister{Docker: d}
	r := &labHostRun{t: t, d: d, tag: "M63",
		labs: &Labs{Docker: d, Clab: clab.Library{}, Firewall: IPTables{}, Ports: lister, Dir: dir}}
	t.Cleanup(func() {
		for _, name := range []string{portsLabA, portsLabB} {
			_, _ = r.job(LabDestroy, map[string]any{"name": name})
		}
	})
	tcpA := fmt.Sprintf("%d:22/tcp", portLab)
	udpA := fmt.Sprintf("%d:7001/udp", portLabUDP)

	// 1. A port taken by nc -l (TCP and UDP) is in the listing, with the process.
	stopTCP := startNC(t, "-l", fmt.Sprint(portTaken))
	stopUDP := startNC(t, "-u", "-l", fmt.Sprint(portUDP))
	for _, p := range []struct {
		port     int
		protocol string
	}{{portTaken, "tcp"}, {portUDP, "udp"}} {
		b := holder(t, lister, p.port, p.protocol)
		if !strings.HasPrefix(b.Holder, "nc (pid ") || b.Container != "" {
			t.Fatalf("%d/%s: %+v, want held by nc", p.port, p.protocol, b)
		}
		t.Logf("M63: listing: %s held by %s", b.Key(), b.Holder)
	}
	inv, err := (&inventory.Collector{Docker: d, Ports: lister}).Collect(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	found := 0
	for _, p := range inv.Ports {
		if (p.Port == portTaken && p.Protocol == "tcp") || (p.Port == portUDP && p.Protocol == "udp") {
			data, _ := json.Marshal(p)
			t.Logf("M63: inventory ports item %s", data)
			found++
		}
	}
	if found != 2 {
		t.Fatalf("inventory ports %+v: the nc ports are missing", inv.Ports)
	}
	t.Logf("M63: inventory: %d ports in use on the host", len(inv.Ports))

	// 2. A deploy on the taken ports is refused at once, nothing created.
	start := time.Now()
	_, err = r.job(LabDeploy, portsPayloadFor(portsLabB, 632, 241, fmt.Sprintf("%d:22/tcp", portTaken),
		fmt.Sprintf("%d:7001/udp", portUDP)))
	if !errors.Is(err, ErrPortInUse) || !strings.Contains(err.Error(), "is held by nc (pid ") ||
		time.Since(start) > 5*time.Second {
		t.Fatalf("deploy on ports taken by nc: %v after %s", err, time.Since(start))
	}
	noLab(t, d, portsLabB)
	stopTCP()
	stopUDP()
	if b := holder(t, lister, portTaken, "tcp"); b.Holder != "" {
		t.Fatalf("port still held after nc stopped: %+v", b)
	}

	// 3. Lab A publishes its ports: the listing names its container, not docker-proxy.
	res := r.must(LabDeploy, portsPayloadFor(portsLabA, 631, 240, tcpA, udpA)).(DeployResult)
	if len(res.Nodes) != 1 || res.Nodes[0].State != "running" {
		t.Fatalf("deploy A %+v", res)
	}
	for _, p := range []struct {
		port     int
		protocol string
	}{{portLab, "tcp"}, {portLabUDP, "udp"}} {
		b := holder(t, lister, p.port, p.protocol)
		if b.Container != "clab-"+portsLabA+"-n1" || b.Lab != portsLabA {
			t.Fatalf("%d/%s: %+v, want held by lab A", p.port, p.protocol, b)
		}
		t.Logf("M63: listing: %s held by %s (lab %s)", b.Key(), b.Holder, b.Lab)
	}
	if out, _ := exec.Command("ss", "-Hltnp", "sport", "=", fmt.Sprintf(":%d", portLab)).CombinedOutput(); len(out) > 0 {
		t.Logf("M63: ss -ltnp sport %d:\n%s", portLab, strings.TrimSpace(string(out)))
	}

	// 4. Lab B on a port of lab A is refused at once.
	start = time.Now()
	_, err = r.job(LabDeploy, portsPayloadFor(portsLabB, 632, 241, fmt.Sprintf("%d:22/tcp", portLab)))
	if !errors.Is(err, ErrPortInUse) || !strings.Contains(err.Error(), "held by container clab-"+portsLabA+"-n1") ||
		time.Since(start) > 5*time.Second {
		t.Fatalf("deploy B on a port of A: %v after %s", err, time.Since(start))
	}
	noLab(t, d, portsLabB)

	// 5. Forced conflict: without the check, Docker refuses the node and the error is still
	// ErrPortInUse; the half-deployed lab B is destroyed.
	unchecked := &labHostRun{t: t, d: d, tag: "M63",
		labs: &Labs{Docker: d, Clab: clab.Library{}, Firewall: IPTables{}, Dir: dir}}
	start = time.Now()
	_, err = unchecked.job(LabDeploy, portsPayloadFor(portsLabB, 632, 241, fmt.Sprintf("%d:22/tcp", portLab)))
	if !errors.Is(err, ErrPortInUse) || !strings.Contains(err.Error(), "port is already allocated") {
		t.Fatalf("forced conflict: %v", err)
	}
	t.Logf("M63: forced conflict refused by Docker after %s", time.Since(start).Round(time.Second))
	noLab(t, d, portsLabB)

	// 6. Lab A deployed again over itself: its own ports are not a conflict.
	r.must(LabDeploy, portsPayloadFor(portsLabA, 631, 240, tcpA, udpA))

	// 7. Destroy releases the ports.
	r.must(LabDestroy, map[string]any{"name": portsLabA})
	noLab(t, d, portsLabA)
	for _, p := range []struct {
		port     int
		protocol string
	}{{portLab, "tcp"}, {portLabUDP, "udp"}} {
		if b := holder(t, lister, p.port, p.protocol); b.Holder != "" {
			t.Fatalf("%d/%s still held after destroy: %+v", p.port, p.protocol, b)
		}
	}
	t.Log("M63: ports released by destroy")
	t.Log("M63: OK")
}

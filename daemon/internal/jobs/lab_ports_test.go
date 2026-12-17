package jobs

import (
	"context"
	"errors"
	"strings"
	"testing"

	"netstudio/daemon/internal/ports"
)

// fakePorts is the host port listing of a fake host.
type fakePorts struct {
	bound []ports.Bound
	err   error
	calls int
}

func (f *fakePorts) Bound(context.Context) ([]ports.Bound, error) {
	f.calls++
	return f.bound, f.err
}

// linux3Ports is linux-3 with forwards: n1 SSH and n2 SNMP.
var linux3Ports = strings.NewReplacer(
	"n1: {kind: linux, mgmt-ipv4: 172.20.3.11}",
	`n1: {kind: linux, mgmt-ipv4: 172.20.3.11, ports: ["20022:22/tcp", "20080:80"]}`,
	"n2: {kind: linux, mgmt-ipv4: 172.20.3.12}",
	`n2: {kind: linux, mgmt-ipv4: 172.20.3.12, ports: ["20161:161/udp"]}`,
).Replace(linux3)

func portsPayload() map[string]any {
	p := deployPayloadFor(false, false)
	p["yaml"] = linux3Ports
	return p
}

func TestDeployChecksHostPorts(t *testing.T) {
	h := newLabHost(t)
	fake := &fakePorts{bound: []ports.Bound{
		{Port: 22, Protocol: "tcp", Holder: "sshd (pid 812)"},
		{Port: 20161, Protocol: "tcp", Holder: "nc (pid 4242)"}, // other protocol
		{Port: 20022, Protocol: "udp", Holder: "nc (pid 4243)"}, // other protocol
	}}
	h.labs.Ports = fake
	_, err, out := runJob(t, h.labs, LabDeploy, portsPayload())
	if err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	if fake.calls != 1 || !strings.Contains(out.text(), "host ports free: 20022/tcp 20080/tcp 20161/udp") {
		t.Errorf("calls %d, log:\n%s", fake.calls, out.text())
	}
}

func TestDeployRefusesPortHeldByProcess(t *testing.T) {
	h := newLabHost(t)
	h.labs.Ports = &fakePorts{bound: []ports.Bound{
		{Port: 20080, Protocol: "tcp", Holder: "nc (pid 4242)"},
		{Port: 20161, Protocol: "udp", Holder: "container web", Container: "web"},
	}}
	_, err, _ := runJob(t, h.labs, LabDeploy, portsPayload())
	if !errors.Is(err, ErrPortInUse) {
		t.Fatalf("error %v", err)
	}
	for _, want := range []string{"20080/tcp (node n1) is held by nc (pid 4242)", "20161/udp (node n2) is held by container web"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("error %q does not say %q", err, want)
		}
	}
	// Refused before anything changed on the host.
	if calls := h.clab.CallList(); len(calls) != 0 {
		t.Errorf("containerlab calls %v", calls)
	}
	for _, call := range h.docker.calls {
		if !strings.HasPrefix(call, "container list") && !strings.HasPrefix(call, "network inspect") {
			t.Errorf("Docker call %q before the refusal", call)
		}
	}
}

func TestDeployRefusesPortOfAnotherLab(t *testing.T) {
	h := newLabHost(t)
	h.labs.Ports = &fakePorts{bound: []ports.Bound{
		{Port: 20022, Protocol: "tcp", Holder: "container clab-other-n1", Container: "clab-other-n1", Lab: "other"},
	}}
	if _, err, _ := runJob(t, h.labs, LabDeploy, portsPayload()); !errors.Is(err, ErrPortInUse) ||
		!strings.Contains(err.Error(), "held by container clab-other-n1") {
		t.Fatalf("error %v", err)
	}
}

func TestRedeployKeepsItsOwnPorts(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, portsPayload()); err != nil {
		t.Fatal(err)
	}
	// The running lab holds its ports: the teardown releases them.
	h.labs.Ports = &fakePorts{bound: []ports.Bound{
		{Port: 20022, Protocol: "tcp", Holder: "container clab-linux-3-n1", Container: "clab-linux-3-n1", Lab: "linux-3"},
	}}
	if _, err, out := runJob(t, h.labs, LabDeploy, portsPayload()); err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
}

func TestDeployWithoutPortListing(t *testing.T) {
	h := newLabHost(t)
	h.labs.Ports = &fakePorts{err: errors.New("read /proc/net/tcp: permission denied")}
	_, err, out := runJob(t, h.labs, LabDeploy, portsPayload())
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out.text(), "host ports not checked before the deploy: read /proc/net/tcp") {
		t.Errorf("log:\n%s", out.text())
	}
	// Without forward, nothing to read.
	fake := &fakePorts{}
	h.labs.Ports = fake
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil || fake.calls != 0 {
		t.Errorf("error %v, calls %d", err, fake.calls)
	}
}

func TestDeployRefusesBadPorts(t *testing.T) {
	for name, ports := range map[string]string{
		"range":         `["20000-20010:80/tcp"]`,
		"random":        `["80"]`,
		"protocol":      `["20022:22/sctp"]`,
		"not a number":  `["ssh:22/tcp"]`,
		"zero":          `["0:22/tcp"]`,
		"too high":      `["70000:22/tcp"]`,
		"twice":         `["20022:22/tcp", "20022:2222/tcp"]`,
		"too many cols": `["a:b:20022:22/tcp"]`,
	} {
		t.Run(name, func(t *testing.T) {
			h := newLabHost(t)
			h.labs.Ports = &fakePorts{}
			p := deployPayloadFor(false, false)
			p["yaml"] = strings.Replace(linux3, "n1: {kind: linux, mgmt-ipv4: 172.20.3.11}",
				"n1: {kind: linux, mgmt-ipv4: 172.20.3.11, ports: "+ports+"}", 1)
			if _, err, _ := runJob(t, h.labs, LabDeploy, p); !errors.Is(err, ErrInvalidPayload) {
				t.Fatalf("error %v", err)
			}
		})
	}
	// The same host port on two nodes.
	h := newLabHost(t)
	p := portsPayload()
	p["yaml"] = strings.Replace(linux3Ports, "20161:161/udp", "20022:23/tcp", 1)
	if _, err, _ := runJob(t, h.labs, LabDeploy, p); !errors.Is(err, ErrInvalidPayload) ||
		!strings.Contains(err.Error(), "published by nodes n1 and n2") {
		t.Fatalf("error %v", err)
	}
	// A host address first is accepted.
	h = newLabHost(t)
	p = deployPayloadFor(false, false)
	p["yaml"] = strings.Replace(linux3, "n1: {kind: linux, mgmt-ipv4: 172.20.3.11}",
		`n1: {kind: linux, mgmt-ipv4: 172.20.3.11, ports: ["0.0.0.0:20022:22/tcp"]}`, 1)
	if _, err, _ := runJob(t, h.labs, LabDeploy, p); err != nil {
		t.Fatal(err)
	}
}

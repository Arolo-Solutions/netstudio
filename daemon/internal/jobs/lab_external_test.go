package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
	"strings"
	"testing"

	"netstudio/daemon/internal/docker"
)

// linux3External is linux-3 on the external management network clab-devmgmt.
var linux3External = strings.Replace(linux3,
	"network: lab-linux-3\n  ipv4-subnet: 172.20.3.0/24\n  ipv4-gw: 172.20.3.1",
	"network: clab-devmgmt\n  ipv4-subnet: 172.20.3.0/24\n  ipv4-gw: 172.20.3.254", 1)

// externalHost is a fake host with the Docker network clab-devmgmt, a NIC bridged in, the
// host at .250 and a router of the segment at .5 (outside any lab).
func externalHost(t *testing.T) *labHost {
	t.Helper()
	h := newLabHost(t)
	h.mgmt = "clab-devmgmt"
	h.docker.networks["clab-devmgmt"] = docker.Network{
		ID: "9e0a2a7bb79a" + strings.Repeat("0", 52), Name: "clab-devmgmt", Driver: "bridge",
		Options: map[string]string{optionMasquerade: "false"},
		IPAM:    docker.NetworkIPAM{Config: []docker.IPAMConfig{{Subnet: "172.20.3.0/24", Gateway: "172.20.3.250"}}},
	}
	h.docker.attached = map[string]map[string]docker.NetworkEndpoint{
		"clab-devmgmt": {"pe": {Name: "pe1", IPv4Address: "172.20.3.5/24"}},
	}
	return h
}

func externalPayload() map[string]any {
	if !strings.Contains(linux3External, "clab-devmgmt") {
		panic("linux3External: the mgmt block of linux3 changed")
	}
	p := deployPayloadFor(false, false)
	p["yaml"] = linux3External
	p["network"] = map[string]any{"outbound": false, "external": true}
	return p
}

func TestDeployExternalNetwork(t *testing.T) {
	h := externalHost(t)
	res, err, out := runJob(t, h.labs, LabDeploy, externalPayload())
	if err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	if slices.ContainsFunc(h.docker.calls, func(c string) bool { return strings.HasPrefix(c, "network create") }) {
		t.Errorf("an external network is never created: %v", h.docker.calls)
	}
	n := h.docker.networks["clab-devmgmt"]
	if n.Labels[labelLab] != "" || n.Options[optionMasquerade] != "false" {
		t.Errorf("external network changed: %+v", n)
	}
	rule := "DOCKER-USER -i br-9e0a2a7bb79a -o br-9e0a2a7bb79a -m comment --comment set by netstudio -j ACCEPT"
	if !slices.Equal(h.fw.added, []string{rule}) {
		t.Errorf("rules %v", h.fw.added)
	}
	r := res.(DeployResult)
	if r.Nodes[0].MgmtIPv4 != "172.20.3.11" {
		t.Errorf("nodes %+v", r.Nodes)
	}
	if !strings.Contains(out.text(), "external network clab-devmgmt used as is (172.20.3.0/24, bridge br-9e0a2a7bb79a, 1 other container(s))") {
		t.Errorf("log:\n%s", out.text())
	}

	// Destroy while a container outside the lab is still on it: network and rule kept.
	if _, err, out := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3"}); err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	} else if !strings.Contains(out.text(), "external network clab-devmgmt kept: 1 container(s) still on it") {
		t.Errorf("log:\n%s", out.text())
	}
	if _, ok := h.docker.networks["clab-devmgmt"]; !ok || len(h.fw.added) != 1 {
		t.Errorf("network or rule removed: %v %v", h.docker.networks, h.fw.added)
	}

	// Deploy again, then destroy once nothing else is attached: the rule goes, the network stays.
	if _, err, out := runJob(t, h.labs, LabDeploy, externalPayload()); err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	h.docker.attached = nil
	res2, err, out := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3"})
	if err != nil || !res2.(DestroyResult).OK {
		t.Fatalf("%+v %v\n%s", res2, err, out.text())
	}
	if _, ok := h.docker.networks["clab-devmgmt"]; !ok || len(h.fw.added) != 0 {
		t.Errorf("after the last lab: networks %v, rules %v", h.docker.networks, h.fw.added)
	}
	if slices.Contains(h.docker.calls, "network remove clab-devmgmt") {
		t.Errorf("the external network was removed: %v", h.docker.calls)
	}
}

func TestDeployExternalNetworkRefused(t *testing.T) {
	cases := map[string]struct {
		setup func(h *labHost)
		want  string
	}{
		"missing": {func(h *labHost) { delete(h.docker.networks, "clab-devmgmt") },
			"external management network not usable: Docker network clab-devmgmt does not exist on the host"},
		"other subnet": {func(h *labHost) {
			n := h.docker.networks["clab-devmgmt"]
			n.IPAM.Config[0].Subnet = "172.31.0.0/24"
			h.docker.networks["clab-devmgmt"] = n
		}, `Docker network clab-devmgmt has the subnet "172.31.0.0/24", the lab 172.20.3.0/24`},
		"address taken": {func(h *labHost) {
			h.docker.attached["clab-devmgmt"]["x"] = docker.NetworkEndpoint{Name: "clab-multivendor-r1", IPv4Address: "172.20.3.12/24"}
		}, "172.20.3.12, the address of node n2, is used by clab-multivendor-r1 on clab-devmgmt"},
		"host address": {func(h *labHost) {
			n := h.docker.networks["clab-devmgmt"]
			n.IPAM.Config[0].Gateway = "172.20.3.11"
			h.docker.networks["clab-devmgmt"] = n
		}, "172.20.3.11, the address of node n1, is used by the host"},
		"lab bridge": {func(h *labHost) {
			n := h.docker.networks["clab-devmgmt"]
			n.Labels = map[string]string{labelLab: "4"}
			h.docker.networks["clab-devmgmt"] = n
		}, "clab-devmgmt is the management network of NetStudio lab 4"},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			h := externalHost(t)
			c.setup(h)
			_, err, _ := runJob(t, h.labs, LabDeploy, externalPayload())
			if !errors.Is(err, ErrExternalNetwork) || !strings.Contains(err.Error(), c.want) {
				t.Fatalf("error %v, want %q", err, c.want)
			}
			deployed := slices.ContainsFunc(h.clab.CallList(), func(c string) bool { return strings.HasPrefix(c, "deploy ") })
			if deployed || len(h.fw.added) != 0 {
				t.Errorf("deployed anyway: %v %v", h.clab.CallList(), h.fw.added)
			}
		})
	}
}

func TestDeployExternalFlagMatchesNetwork(t *testing.T) {
	h := externalHost(t)
	p := externalPayload()
	p["network"] = map[string]any{"outbound": false}
	if _, err, _ := runJob(t, h.labs, LabDeploy, p); !errors.Is(err, ErrInvalidPayload) {
		t.Errorf("external network without the flag: %v", err)
	}
	p = deployPayloadFor(false, false)
	p["network"] = map[string]any{"outbound": false, "external": true}
	if _, err, _ := runJob(t, h.labs, LabDeploy, p); !errors.Is(err, ErrInvalidPayload) {
		t.Errorf("lab bridge with the flag: %v", err)
	}
}

// TestExternalNetworkContract runs the payloads of tests/contract/external-network.json on a
// host with the external network and checks the recorded results.
func TestExternalNetworkContract(t *testing.T) {
	h := externalHost(t)
	cases := contractFile(t, "external-network.json")
	if len(cases) != 2 {
		t.Fatalf("%d jobs in external-network.json", len(cases))
	}
	for _, c := range cases {
		got, err, out := runJob(t, h.labs, c.jobType, c.payload)
		if err != nil {
			t.Fatalf("%s: %v\nlog:\n%s", c.name, err, out.text())
		}
		data, _ := json.Marshal(got)
		if !jsonEqual(t, data, c.result) {
			t.Errorf("%s: result\n  %s\nwant\n  %s", c.name, data, c.result)
		}
	}
	if _, ok := h.docker.networks["clab-devmgmt"]; !ok {
		t.Error("the external network was removed")
	}
}

// TestExternalRuleKeptWhileAnotherLabDeploys: lab locks are per lab, so the destroy of
// another lab on the same external network can end while this deploy runs, after the
// forwarding rule is written and before the nodes are on the network. It must not remove the
// rule the deploy relies on.
func TestExternalRuleKeptWhileAnotherLabDeploys(t *testing.T) {
	h := externalHost(t)
	h.docker.attached = nil
	h.clab.OnCall = func(call string) {
		if call == "deploy" {
			// The other lab's destroy ends now: nothing is on the network yet.
			h.labs.releaseExternalNetwork(context.Background(), "clab-devmgmt", &testOutput{})
		}
		h.onClab(call)
	}
	if _, err, out := runJob(t, h.labs, LabDeploy, externalPayload()); err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	if len(h.fw.added) != 1 {
		t.Errorf("the forwarding rule of the deploying lab was removed: %v", h.fw.added)
	}
	// Once the deploy has ended, the last lab to leave removes it as before.
	h.clab.OnCall = h.onClab
	if _, err, _ := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3"}); err != nil || len(h.fw.added) != 0 {
		t.Errorf("after the destroy: %v, rules %v", err, h.fw.added)
	}
}

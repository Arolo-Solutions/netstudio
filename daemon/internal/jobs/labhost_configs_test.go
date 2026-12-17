//go:build linux && labhost

// Lab host check of config.save on a lab host with srl-2
// (tests/topologies/srl-2.json as NetStudio renders it): the real handler saves the SR Linux
// configuration and refuses the Linux node, a paused node is refused, and the saved file
// boots again as startup-config through lab.deploy. Build it with
// `go test -c -tags labhost ./internal/jobs` and run the binary as root on a Linux lab host with
// Docker:
// `sudo ./jobs.test -test.run TestLabHostConfigs`.
package jobs

import (
	"encoding/base64"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"netstudio/daemon/internal/clab"
	"netstudio/daemon/internal/docker"
)

const (
	configLab = "m71-srl2"
	srCli     = "/opt/srlinux/bin/sr_cli"
)

// configTopology is srl-2 as render_clab_yaml writes it; startup is the
// startup-config line of srl1, empty for the first deploy.
func configTopology(startup string) string {
	return `name: m71-srl2
prefix: clab
mgmt:
  network: lab-m71-srl2
  ipv4-subnet: 172.20.249.0/24
  ipv4-gw: 172.20.249.1
  external-access: false
topology:
  nodes:
    srl1:
      kind: nokia_srlinux
      image: ghcr.io/nokia/srlinux:25.10.5
` + startup + `      cpu: 1
      memory: 2048MB
    l1:
      kind: linux
      image: ghcr.io/srl-labs/network-multitool:latest
      cpu: 0.5
      memory: 512MB
  links:
    - endpoints: ["srl1:e1-1", "l1:eth1"]
`
}

// srl runs sr_cli in srl1 with args and input on stdin, and returns its output.
func srl(t *testing.T, input string, args ...string) string {
	t.Helper()
	cmd := exec.Command("docker", append([]string{"exec", "-i", "clab-" + configLab + "-srl1", srCli}, args...)...)
	cmd.Stdin = strings.NewReader(input)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("sr_cli %v: %v: %s", args, err, out)
	}
	return strings.TrimSpace(string(out))
}

func TestLabHostConfigs(t *testing.T) {
	if os.Geteuid() != 0 {
		t.Fatal("run as root: containerlab creates veths and namespaces")
	}
	dir, err := filepath.Abs("labs")
	if err != nil {
		t.Fatal(err)
	}
	d := docker.NewSocket(docker.DefaultSocket)
	r := &labHostRun{t: t, d: d, tag: "M71", labs: &Labs{Docker: d, Clab: clab.Library{}, Firewall: IPTables{}, Dir: dir}}
	t.Cleanup(func() {
		if t.Failed() {
			t.Log("M71: failed: destroying what is left")
			_, _ = r.job(LabDestroy, map[string]any{"name": configLab})
		}
	})
	deploy := func(startup string, files []map[string]string) {
		res := r.must(LabDeploy, map[string]any{
			"lab_id": 71, "name": configLab, "yaml": configTopology(startup), "files": files,
			"network": map[string]any{"outbound": false}, "volumes": []any{},
		}).(DeployResult)
		for _, n := range res.Nodes {
			if n.State != "running" {
				t.Fatalf("node %+v", n)
			}
		}
	}
	destroy := func() {
		if res := r.must(LabDestroy, map[string]any{"name": configLab}).(DestroyResult); !res.OK {
			t.Fatalf("destroy left %v", res.Leftovers)
		}
	}
	save := func() map[string]SavedConfig {
		res := r.must(ConfigSave, map[string]any{"lab": configLab, "nodes": []string{"srl1", "l1"}}).(ConfigsResult)
		got := map[string]SavedConfig{}
		for _, n := range res.Nodes {
			got[n.Name] = n
		}
		return got
	}

	// 1. Deploy srl-2, change the running configuration of srl1 (committed, not saved).
	start := time.Now()
	deploy("", []map[string]string{})
	t.Logf("M71: deployed in %s", time.Since(start).Round(time.Second))
	marker := fmt.Sprintf("M71-%s", time.Now().Format("20060102-150405"))
	srl(t, "set / system information location "+marker+"\ncommit now\n", "-ed")
	t.Logf("M71: srl1 location set to %s", marker)

	// 2. config.save: srl1 saved with the marker, l1 refused (Linux).
	got := save()
	content, err := base64.StdEncoding.DecodeString(got["srl1"].Content)
	if err != nil || got["srl1"].Error != "" || !strings.Contains(string(content), marker) ||
		!strings.HasPrefix(string(content), "{") {
		t.Fatalf("srl1: %q %v, %d bytes", got["srl1"].Error, err, len(content))
	}
	t.Logf("M71: srl1 saved: %d bytes of JSON with the marker", len(content))
	if got["l1"].Content != "" || !strings.Contains(got["l1"].Error, "Linux nodes have no configuration") {
		t.Fatalf("l1: %+v", got["l1"])
	}
	t.Logf("M71: l1: %s", got["l1"].Error)

	// 3. A paused node is not saved.
	r.must(LabStopNodes, map[string]any{"name": configLab})
	paused := save()
	if paused["srl1"].Content != "" || !strings.Contains(paused["srl1"].Error, "the node is exited") {
		t.Fatalf("paused srl1: %+v", paused["srl1"])
	}
	t.Logf("M71: paused srl1: %s", paused["srl1"].Error)
	destroy()

	// 4. Deploy again with the saved file as startup-config (configs/<node>.cfg).
	start = time.Now()
	deploy("      startup-config: configs/srl1.cfg\n", []map[string]string{
		{"path": "configs/srl1.cfg", "content": got["srl1"].Content},
	})
	t.Logf("M71: deployed again in %s", time.Since(start).Round(time.Second))
	if out := srl(t, "", "-d", "info from running / system information location"); !strings.Contains(out, marker) {
		t.Fatalf("srl1 booted without the marker: %s", out)
	}
	t.Logf("M71: srl1 booted with the saved configuration: location %s", marker)
	destroy()
	if _, err := os.Stat(filepath.Join(dir, configLab)); !os.IsNotExist(err) {
		t.Fatalf("lab folder left: %v", err)
	}
	t.Log("M71: OK")
}

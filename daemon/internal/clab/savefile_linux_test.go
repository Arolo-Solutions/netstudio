//go:build linux

package clab

import (
	"os"
	"path/filepath"
	"testing"

	clabcore "github.com/srl-labs/containerlab/core"
)

// The fields vrSaveFile reads are those of the containerlab library: a topology with
// vrnetlab kinds, MikroTik RouterOS and kinds that write no host file, loaded as Library does
// (no container is created).
func TestVRSaveFileOfLibraryNodes(t *testing.T) {
	dir := t.TempDir()
	topo := filepath.Join(dir, "x.clab.yml")
	content := `name: x
topology:
  nodes:
    n9k: {kind: cisco_n9kv, image: vrnetlab/n9kv:1}
    fgt: {kind: fortinet_fortigate, image: vrnetlab/fortigate:1}
    ros: {kind: mikrotik_ros, image: vrnetlab/ros:1}
    crpd: {kind: juniper_crpd, image: crpd:1}
    srl: {kind: nokia_srlinux, image: srlinux:1}
    l: {kind: linux, image: alpine:3}
`
	if err := os.WriteFile(topo, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	lab, err := clabcore.NewContainerLab(clabcore.WithTopoPath(topo, nil))
	if err != nil {
		t.Skipf("containerlab cannot load the topology here: %v", err)
	}
	for name, want := range map[string]string{
		"n9k": "config/startup-config.cfg", "fgt": "config/startup-config.cfg",
		"ros": "ftpboot/config.auto.rsc", "crpd": "", "srl": "", "l": "",
	} {
		node, ok := lab.Nodes[name]
		if !ok {
			t.Fatalf("no node %s", name)
		}
		if got := vrSaveFile(node); got != want {
			t.Errorf("%s (%T): %q, want %q", name, node, got, want)
		}
	}
}

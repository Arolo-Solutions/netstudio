package inventory

import (
	"os"
	"path/filepath"
	"sort"

	"gopkg.in/yaml.v3"
)

// MaxTopologyBytes bounds the topology file read for a lab started by hand (the limit of
// lab.read_topology).
const MaxTopologyBytes = 1 << 20

// topologyNodes returns the node names the topology file at path declares, sorted, or nil
// when there is no path or the file cannot be read: the grouping of the labs started by hand
// is a help, an unreadable file must not stop the inventory.
func topologyNodes(path string) []string {
	if path == "" || !filepath.IsAbs(path) {
		return nil
	}
	if info, err := os.Stat(path); err != nil || !info.Mode().IsRegular() || info.Size() > MaxTopologyBytes {
		return nil
	}
	data, err := os.ReadFile(path)
	if err != nil || len(data) > MaxTopologyBytes {
		return nil
	}
	var doc struct {
		Topology struct {
			Nodes map[string]yaml.Node `yaml:"nodes"`
		} `yaml:"topology"`
	}
	if yaml.Unmarshal(data, &doc) != nil || len(doc.Topology.Nodes) == 0 {
		return nil
	}
	names := make([]string, 0, len(doc.Topology.Nodes))
	for name := range doc.Topology.Nodes {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}

package jobs

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"syscall"
	"unicode/utf8"

	"gopkg.in/yaml.v3"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/configs"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/labfs"
)

// LabReadTopology reads the topology file of a lab started by hand, for Manage.
const LabReadTopology = "lab.read_topology"

// MaxTopologyBytes is the largest topology file lab.read_topology reads.
const MaxTopologyBytes = 1 << 20

// MaxNodeFileBytes is the largest file bound into a node (binds:) or license file that
// lab.read_topology reads: the largest node file of NetStudio.
const MaxNodeFileBytes = 1 << 20

// Labels containerlab puts on the containers of a lab, beside labelClabLab and labelClabNode.
const labelClabTopo = "clab-topo-file"

// defaultClabNetwork is the management network containerlab uses without mgmt.network.
const defaultClabNetwork = "clab"

// readTopologyPayload is the payload of lab.read_topology: the containerlab lab whose
// topology file is read, and the other hand-run labs grouped with it (their nodes are in
// that file), whose containers give their image and address too.
type readTopologyPayload struct {
	Lab  string   `json:"lab"`
	Also []string `json:"also"`
}

// HostTopology is the result of lab.read_topology (tests/contract/read-topology.json).
// Configs holds the startup-config file of each node that has one, as text; a file that
// cannot be taken (outside the folder of the topology, too large, not text, unreadable) is in
// ConfigErrors instead. Images and Addresses come from the containers: the image id and the
// address on the management network of each node.
type HostTopology struct {
	TopologyFile string            `json:"topology_file"`
	Topology     string            `json:"topology"`
	Configs      map[string]string `json:"configs"`
	ConfigErrors map[string]string `json:"config_errors"`
	Images       map[string]string `json:"images"`
	Addresses    map[string]string `json:"addresses"`
	// Files holds, by the reference written in the topology, the content (base64) of each
	// file next to the topology that a node binds (host side of binds:) or names as its
	// license; FileErrors why one could not be taken. Same path checks as the configs, at
	// most MaxNodeFileBytes each. Optional: left out when the topology names none.
	Files      map[string]string `json:"files,omitempty"`
	FileErrors map[string]string `json:"file_errors,omitempty"`
}

// handTopology is the part of a hand-written containerlab file lab.read_topology reads.
type handTopology struct {
	Mgmt struct {
		Network string `yaml:"network"`
	} `yaml:"mgmt"`
	Topology struct {
		Defaults handNode            `yaml:"defaults"`
		Kinds    map[string]handNode `yaml:"kinds"`
		Nodes    map[string]handNode `yaml:"nodes"`
	} `yaml:"topology"`
}

type handNode struct {
	Kind          string `yaml:"kind"`
	StartupConfig string `yaml:"startup-config"`
	// Binds and License are read loosely (any YAML value): a value of another shape is
	// skipped, never a reason to refuse the file.
	Binds   any `yaml:"binds"`
	License any `yaml:"license"`
}

// kindOf returns the kind node uses (its own, else the default one), and that kind's
// settings.
func (t handTopology) kindOf(node handNode) handNode {
	kind := node.Kind
	if kind == "" {
		kind = t.Topology.Defaults.Kind
	}
	return t.Topology.Kinds[kind]
}

// nodeFileRefs returns the files node names next to the topology: the host side of its
// binds (its own, its kind's and the default ones) and its license (its own, else its
// kind's, else the default one). Inline licenses, URLs, ~ and containerlab variables are
// left out: they are not files of the folder.
func (t handTopology) nodeFileRefs(node handNode) []string {
	var refs []string
	for _, n := range []handNode{node, t.kindOf(node), t.Topology.Defaults} {
		items, _ := n.Binds.([]any)
		if s, ok := n.Binds.(string); ok {
			items = []any{s}
		}
		for _, item := range items {
			bind, ok := item.(string)
			if !ok {
				continue
			}
			host, _, found := strings.Cut(bind, ":")
			if found && host != "" {
				refs = append(refs, host)
			}
		}
	}
	for _, n := range []handNode{node, t.kindOf(node), t.Topology.Defaults} {
		if license, ok := n.License.(string); ok && license != "" {
			refs = append(refs, license)
			break
		}
	}
	kept := refs[:0]
	for _, ref := range refs {
		if strings.Contains(ref, "\n") || strings.Contains(ref, "://") || strings.HasPrefix(ref, "~") ||
			strings.Contains(ref, "__clab") || strings.Contains(ref, "$") {
			continue
		}
		kept = append(kept, ref)
	}
	return kept
}

// startupConfig returns the startup-config of node: its own, else its kind's, else the
// default one.
func (t handTopology) startupConfig(node handNode) string {
	if node.StartupConfig != "" {
		return node.StartupConfig
	}
	kind := node.Kind
	if kind == "" {
		kind = t.Topology.Defaults.Kind
	}
	if k, ok := t.Topology.Kinds[kind]; ok && k.StartupConfig != "" {
		return k.StartupConfig
	}
	return t.Topology.Defaults.StartupConfig
}

// readHostTopology runs lab.read_topology (for Manage): it finds the containers of
// the lab, reads their clab-topo-file label, then the topology file and the startup-config
// files it names, only under the folder of that file. Nothing on the host changes.
func (l *Labs) readHostTopology(ctx context.Context, job api.Job, out Output) (any, error) {
	var p readTopologyPayload
	if err := decode(job, &p, &p.Lab); err != nil {
		return nil, err
	}
	for _, name := range p.Also {
		if !labName.MatchString(name) {
			return nil, fmt.Errorf("%w: lab name %q is not a valid containerlab lab name", ErrInvalidPayload, name)
		}
	}
	containers, err := l.labContainers(ctx, p.Lab)
	if err != nil {
		return nil, err
	}
	if len(containers) == 0 {
		return nil, fmt.Errorf("%w: no container of lab %s is left on the host", ErrLabNotFound, p.Lab)
	}
	file := ""
	for _, c := range containers {
		if file = c.Labels[labelClabTopo]; file != "" {
			break
		}
	}
	if file == "" || !filepath.IsAbs(file) {
		return nil, fmt.Errorf("%w: the containers of lab %s do not name their topology file (label %s)",
			ErrLabNotFound, p.Lab, labelClabTopo)
	}
	file = filepath.Clean(file)
	out.Progress(10, "reading the topology file")
	out.Log("reading %s, the topology file of lab %s", file, p.Lab)
	data, err := readLimited(l.hostPath(file), MaxTopologyBytes)
	if err != nil {
		return nil, fmt.Errorf("the topology file %s of lab %s: %w", file, p.Lab, err)
	}
	var t handTopology
	if err := yaml.Unmarshal(data, &t); err != nil {
		return nil, fmt.Errorf("the topology file %s of lab %s is not valid YAML: %v", file, p.Lab, err)
	}
	result := HostTopology{
		TopologyFile: file, Topology: string(data), Configs: map[string]string{},
		ConfigErrors: map[string]string{}, Images: map[string]string{}, Addresses: map[string]string{},
	}

	out.Progress(40, "reading the startup configurations")
	names := make([]string, 0, len(t.Topology.Nodes))
	for name := range t.Topology.Nodes {
		names = append(names, name)
	}
	sort.Strings(names)
	for _, name := range names {
		ref := t.startupConfig(t.Topology.Nodes[name])
		if ref == "" {
			continue
		}
		text, err := l.readStartupConfig(file, ref)
		if err != nil {
			result.ConfigErrors[name] = err.Error()
			out.Log("  %-16s %v", name, err)
			continue
		}
		result.Configs[name] = text
		out.Log("  %-16s %s, %d bytes", name, ref, len(text))
	}

	out.Progress(60, "reading the node files")
	for _, name := range names {
		for _, ref := range t.nodeFileRefs(t.Topology.Nodes[name]) {
			if _, done := result.Files[ref]; done {
				continue
			}
			if _, done := result.FileErrors[ref]; done {
				continue
			}
			data, err := l.readFolderFile(file, ref, MaxNodeFileBytes)
			if err != nil {
				if result.FileErrors == nil {
					result.FileErrors = map[string]string{}
				}
				result.FileErrors[ref] = err.Error()
				out.Log("  %-16s %v", name, err)
				continue
			}
			if result.Files == nil {
				result.Files = map[string]string{}
			}
			result.Files[ref] = base64.StdEncoding.EncodeToString(data)
			out.Log("  %-16s %s, %d bytes", name, ref, len(data))
		}
	}

	out.Progress(80, "reading the containers")
	network := t.Mgmt.Network
	if network == "" {
		network = defaultClabNetwork
	}
	for _, lab := range p.Also {
		more, err := l.labContainers(ctx, lab)
		if err != nil {
			return nil, err
		}
		containers = append(containers, more...)
	}
	for _, c := range containers {
		node := c.Labels[labelClabNode]
		if node == "" {
			node = c.Name
		}
		if c.ImageID != "" {
			result.Images[node] = c.ImageID
		}
		if addr := containerAddress(c, network); addr != "" {
			result.Addresses[node] = addr
		}
	}
	out.Log("lab %s: %d node(s) in the topology, %d startup configuration(s), %d node file(s), %d container(s)",
		p.Lab, len(names), len(result.Configs), len(result.Files), len(containers))
	out.Progress(100, "read")
	return result, nil
}

// containerAddress returns the address of c on the management network, else its only address.
func containerAddress(c docker.Container, network string) string {
	if addr := c.Networks[network]; addr != "" {
		return addr
	}
	found := ""
	for _, addr := range c.Networks {
		if addr != "" {
			if found != "" {
				return ""
			}
			found = addr
		}
	}
	return found
}

// readStartupConfig returns the startup-config ref of a node of the topology file: inline
// text, or a file relative to the folder of the topology (an absolute path must be in it).
func (l *Labs) readStartupConfig(topoFile, ref string) (string, error) {
	if strings.Contains(ref, "\n") {
		// containerlab takes an inline configuration as well as a path.
		return ref, nil
	}
	data, err := l.readFolderFile(topoFile, ref, configs.MaxBytes)
	if err != nil {
		return "", err
	}
	if !utf8.Valid(data) {
		return "", fmt.Errorf("%s is not a text file", ref)
	}
	return string(data), nil
}

// readFolderFile reads the file ref (relative to the folder of topoFile, or absolute) only
// when it stays in that folder after cleaning and after resolving links, at most limit bytes.
func (l *Labs) readFolderFile(topoFile, ref string, limit int64) ([]byte, error) {
	dir := filepath.Dir(topoFile)
	path := ref
	if !filepath.IsAbs(path) {
		path = filepath.Join(dir, path)
	}
	path = filepath.Clean(path)
	if !within(dir, path) {
		return nil, fmt.Errorf("%s is outside the folder of the topology file (%s)", ref, dir)
	}
	// A link must not lead out of the folder either. os.Root checks every component at the
	// open itself: resolving the links first and opening after would leave a window in which
	// a node writing in its folder (under this one) swaps a file for a link.
	root, err := os.OpenRoot(l.hostPath(dir))
	if err != nil {
		return nil, fmt.Errorf("%s: %w", ref, describe(err))
	}
	defer root.Close()
	rel, err := filepath.Rel(dir, path)
	if err != nil {
		return nil, fmt.Errorf("%s: %w", ref, err)
	}
	f, info, err := labfs.OpenRegular(root, rel)
	switch {
	case err != nil && strings.Contains(err.Error(), "escapes from parent"):
		return nil, fmt.Errorf("%s leads outside the folder of the topology file (%s)", ref, dir)
	case errors.Is(err, labfs.ErrNotRegular):
		return nil, fmt.Errorf("%s: not a regular file", ref)
	case err != nil:
		return nil, fmt.Errorf("%s: %w", ref, describe(err))
	}
	defer f.Close()
	data, err := readOpen(f, info, limit)
	if err != nil {
		return nil, fmt.Errorf("%s: %w", ref, err)
	}
	return data, nil
}

// hostPath is path on the host file system (under HostRoot in tests).
func (l *Labs) hostPath(path string) string {
	if l.HostRoot == "" {
		return path
	}
	return filepath.Join(l.HostRoot, path)
}

// within reports whether path is dir or under it (both clean).
func within(dir, path string) bool {
	rel, err := filepath.Rel(dir, path)
	return err == nil && rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator))
}

// readLimited reads a regular file of at most limit bytes. The open does not block, so a FIFO
// is refused instead of waiting for a writer for ever.
func readLimited(path string, limit int64) ([]byte, error) {
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, describe(err)
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil, describe(err)
	}
	if !info.Mode().IsRegular() {
		return nil, errors.New("not a regular file")
	}
	return readOpen(f, info, limit)
}

// readOpen reads the open regular file f (info is its Stat) when it holds at most limit bytes.
func readOpen(f *os.File, info fs.FileInfo, limit int64) ([]byte, error) {
	if info.Size() > limit {
		return nil, fmt.Errorf("file too large (%d bytes, at most %d)", info.Size(), limit)
	}
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err != nil {
		return nil, describe(err)
	}
	if int64(len(data)) > limit {
		return nil, fmt.Errorf("file too large (more than %d bytes)", limit)
	}
	return data, nil
}

// describe words a file error for the user: gone, unreadable, or the error itself.
func describe(err error) error {
	switch {
	case errors.Is(err, fs.ErrNotExist):
		return errors.New("file gone from the host")
	case errors.Is(err, fs.ErrPermission):
		return errors.New("file unreadable (permission denied)")
	}
	return err
}

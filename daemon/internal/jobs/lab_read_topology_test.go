package jobs

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/configs"
	"netstudio/daemon/internal/docker"
)

// readTopologyCase is the lab.read_topology job of tests/contract/read-topology.json.
func readTopologyCase(t *testing.T) (json.RawMessage, HostTopology, json.RawMessage) {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "contract", "read-topology.json"))
	if err != nil {
		t.Fatal(err)
	}
	var s struct {
		Steps []struct {
			Server  string          `json:"server"`
			Type    string          `json:"type"`
			Payload json.RawMessage `json:"payload"`
			Request *struct {
				Path string `json:"path"`
				Body struct {
					Result json.RawMessage `json:"result"`
				} `json:"body"`
			} `json:"request"`
		} `json:"steps"`
	}
	if err := json.Unmarshal(data, &s); err != nil {
		t.Fatal(err)
	}
	var payload, raw json.RawMessage
	for _, step := range s.Steps {
		switch {
		case step.Server == "queue_job" && step.Type == LabReadTopology:
			payload = step.Payload
		case step.Request != nil && strings.HasSuffix(step.Request.Path, "/result"):
			raw = step.Request.Body.Result
		}
	}
	var want HostTopology
	if payload == nil || json.Unmarshal(raw, &want) != nil {
		t.Fatal("no lab.read_topology job in read-topology.json")
	}
	return payload, want, raw
}

// handRunHost writes the topology file and the configurations of want under a temporary
// host root, and gives the fake Docker one container per node of want.Images: the nodes of
// the topology file are in lab multivendor, except r4-xe, in multivendor-r4.
func handRunHost(t *testing.T, want HostTopology) (*Labs, *fakeDocker) {
	t.Helper()
	root := t.TempDir()
	write := func(path, text string) {
		full := filepath.Join(root, path)
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte(text), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	dir := filepath.Dir(want.TopologyFile)
	write(want.TopologyFile, want.Topology)
	for node, text := range want.Configs {
		write(filepath.Join(dir, "configs", node+".cfg"), text)
	}
	for ref, content := range want.Files {
		data, err := base64.StdEncoding.DecodeString(content)
		if err != nil {
			t.Fatal(err)
		}
		write(filepath.Join(dir, ref), string(data))
	}
	// The file a node names outside the folder exists: only the path check keeps it out.
	write("/etc/shadow", "root:secret\n")
	d := newFakeDocker()
	for node, image := range want.Images {
		lab := "multivendor"
		if node == "r4-xe" {
			lab = "multivendor-r4"
		}
		d.containers = append(d.containers, docker.Container{
			ID: "id-" + node, Name: "clab-" + lab + "-" + node, State: "running", ImageID: image,
			Labels: map[string]string{
				labelClabLab: lab, labelClabNode: node, "clab-node-kind": "linux",
				labelClabTopo: want.TopologyFile,
			},
			Networks: map[string]string{"clab-devmgmt": want.Addresses[node]},
		})
	}
	return &Labs{Docker: d, HostRoot: root}, d
}

func runReadTopology(l *Labs, payload string) (any, error) {
	d := NewDispatcher(nil, quiet())
	l.Register(d)
	job := api.Job{ID: 1, Type: LabReadTopology, Payload: json.RawMessage(payload)}
	return d.handlers[LabReadTopology](context.Background(), job, &testOutput{})
}

// TestReadTopologyContract runs the payload of tests/contract/read-topology.json and checks
// the recorded result.
func TestReadTopologyContract(t *testing.T) {
	payload, want, raw := readTopologyCase(t)
	l, _ := handRunHost(t, want)
	got, err := runReadTopology(l, string(payload))
	if err != nil {
		t.Fatal(err)
	}
	gotJSON, _ := json.Marshal(got)
	if !jsonEqual(t, gotJSON, raw) {
		t.Errorf("result\n  %s\nwant\n  %s", gotJSON, raw)
	}
}

// TestReadTopologyWithoutAlso leaves out the grouped lab: its node keeps no image.
func TestReadTopologyWithoutAlso(t *testing.T) {
	_, want, _ := readTopologyCase(t)
	l, _ := handRunHost(t, want)
	got, err := runReadTopology(l, `{"lab": "multivendor"}`)
	if err != nil {
		t.Fatal(err)
	}
	res := got.(HostTopology)
	if _, ok := res.Images["r4-xe"]; ok || len(res.Images) != 2 {
		t.Errorf("images %v", res.Images)
	}
}

func TestReadTopologyErrors(t *testing.T) {
	_, want, _ := readTopologyCase(t)
	cases := []struct {
		name, payload, want string
		change              func(l *Labs, d *fakeDocker)
	}{
		{"bad name", `{"lab": "../x"}`, "invalid job", nil},
		{"bad grouped name", `{"lab": "multivendor", "also": ["a b"]}`, "invalid job", nil},
		{"unknown key", `{"lab": "multivendor", "x": 1}`, "invalid job", nil},
		{"no container", `{"lab": "other"}`, "lab not found on the host: no container of lab other", nil},
		{"no label", `{"lab": "multivendor"}`, "do not name their topology file", func(_ *Labs, d *fakeDocker) {
			for i := range d.containers {
				delete(d.containers[i].Labels, labelClabTopo)
			}
		}},
		{"file gone", `{"lab": "multivendor"}`, "file gone from the host", func(l *Labs, _ *fakeDocker) {
			os.Remove(l.hostPath(want.TopologyFile))
		}},
		{"too large", `{"lab": "multivendor"}`, "file too large", func(l *Labs, _ *fakeDocker) {
			os.WriteFile(l.hostPath(want.TopologyFile), make([]byte, MaxTopologyBytes+1), 0o644)
		}},
		{"not YAML", `{"lab": "multivendor"}`, "is not valid YAML", func(l *Labs, _ *fakeDocker) {
			os.WriteFile(l.hostPath(want.TopologyFile), []byte("topology: ["), 0o644)
		}},
		{"a folder", `{"lab": "multivendor"}`, "not a regular file", func(l *Labs, _ *fakeDocker) {
			p := l.hostPath(want.TopologyFile)
			os.Remove(p)
			os.Mkdir(p, 0o755)
		}},
		{"docker", `{"lab": "multivendor"}`, "list the containers of lab multivendor", func(_ *Labs, d *fakeDocker) {
			d.errs["container list"] = errors.New("socket closed")
		}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			l, d := handRunHost(t, want)
			if c.change != nil {
				c.change(l, d)
			}
			_, err := runReadTopology(l, c.payload)
			if err == nil || !strings.Contains(err.Error(), c.want) {
				t.Errorf("error %v, want %q", err, c.want)
			}
		})
	}
}

// TestReadTopologyConfigs covers the startup-config paths: inline text, kind and default
// values, absolute paths in the folder, links leading out, size, binary files.
func TestReadTopologyConfigs(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "lab")
	outside := filepath.Join(root, "secret.cfg")
	for path, data := range map[string]string{
		filepath.Join(dir, "configs", "a.cfg"):   "hostname a\n",
		filepath.Join(dir, "kind.cfg"):           "kind default\n",
		filepath.Join(dir, "default.cfg"):        "global default\n",
		filepath.Join(dir, "binary.cfg"):         "\xff\xfe\x00",
		filepath.Join(dir, "sub", "abs.cfg"):     "absolute\n",
		outside:                                  "secret\n",
		filepath.Join(dir, "configs", "big.cfg"): strings.Repeat("x", configs.MaxBytes+1),
	} {
		os.MkdirAll(filepath.Dir(path), 0o755)
		if err := os.WriteFile(path, []byte(data), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Symlink(outside, filepath.Join(dir, "link.cfg")); err != nil {
		t.Fatal(err)
	}
	topo := `name: t
topology:
  defaults:
    startup-config: default.cfg
  kinds:
    arista_ceos:
      startup-config: kind.cfg
  nodes:
    a: {kind: linux, startup-config: configs/a.cfg}
    b: {kind: arista_ceos}
    c: {kind: linux}
    d:
      kind: linux
      startup-config: |
        inline line 1
        inline line 2
    e: {kind: linux, startup-config: link.cfg}
    f: {kind: linux, startup-config: binary.cfg}
    g: {kind: linux, startup-config: /lab/sub/abs.cfg}
    h: {kind: linux, startup-config: configs/big.cfg}
    i: {kind: linux, startup-config: configs/none.cfg}
`
	if err := os.WriteFile(filepath.Join(dir, "t.clab.yml"), []byte(topo), 0o644); err != nil {
		t.Fatal(err)
	}
	d := newFakeDocker()
	d.containers = []docker.Container{{ID: "1", Name: "clab-t-a", State: "exited",
		Labels: map[string]string{labelClabLab: "t", labelClabNode: "a", labelClabTopo: "/lab/t.clab.yml"}}}
	got, err := runReadTopology(&Labs{Docker: d, HostRoot: root}, `{"lab": "t"}`)
	if err != nil {
		t.Fatal(err)
	}
	res := got.(HostTopology)
	wantConfigs := map[string]string{
		"a": "hostname a\n", "b": "kind default\n", "c": "global default\n",
		"d": "inline line 1\ninline line 2\n", "g": "absolute\n",
	}
	for node, text := range wantConfigs {
		if res.Configs[node] != text {
			t.Errorf("config of %s %q, want %q", node, res.Configs[node], text)
		}
	}
	wantErrors := map[string]string{
		"e": "leads outside the folder", "f": "not a text file", "h": "file too large",
		"i": "file gone from the host",
	}
	for node, text := range wantErrors {
		if !strings.Contains(res.ConfigErrors[node], text) {
			t.Errorf("error of %s %q, want %q", node, res.ConfigErrors[node], text)
		}
	}
	if len(res.Configs) != len(wantConfigs) || len(res.ConfigErrors) != len(wantErrors) {
		t.Errorf("configs %v errors %v", res.Configs, res.ConfigErrors)
	}
	if len(res.Addresses) != 0 || len(res.Images) != 0 {
		t.Errorf("a container without address or image id: %v %v", res.Addresses, res.Images)
	}
}

func TestContainerAddress(t *testing.T) {
	c := docker.Container{Networks: map[string]string{"clab": "172.20.20.2", "other": ""}}
	if got := containerAddress(c, "clab-devmgmt"); got != "172.20.20.2" {
		t.Errorf("only address %q", got)
	}
	c.Networks["other"] = "10.0.0.2"
	if got := containerAddress(c, "clab-devmgmt"); got != "" {
		t.Errorf("two addresses, none on the network: %q", got)
	}
	if got := containerAddress(c, "other"); got != "10.0.0.2" {
		t.Errorf("address on the network %q", got)
	}
}

// TestReadTopologyNodeFiles covers the files of binds: and license: node,
// kind and default binds, the license of the kind, binary content, paths out of the folder,
// links leading out, folders, size, and the references that are not files of the folder.
func TestReadTopologyNodeFiles(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "lab")
	outside := filepath.Join(root, "secret")
	for path, data := range map[string]string{
		filepath.Join(dir, "launch.py"):         "print('patched')\n",
		filepath.Join(dir, "files", "map.json"): "{}\n",
		filepath.Join(dir, "kind.txt"):          "kind\n",
		filepath.Join(dir, "all.bin"):           "\x00\xff",
		filepath.Join(dir, "srl.key"):           "license\n",
		filepath.Join(dir, "big.bin"):           strings.Repeat("x", MaxNodeFileBytes+1),
		filepath.Join(dir, "sub", "keep"):       "x",
		outside:                                 "secret\n",
	} {
		os.MkdirAll(filepath.Dir(path), 0o755)
		if err := os.WriteFile(path, []byte(data), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Symlink(outside, filepath.Join(dir, "link")); err != nil {
		t.Fatal(err)
	}
	topo := `name: t
topology:
  defaults:
    binds: [all.bin:/all.bin]
  kinds:
    nokia_srlinux:
      license: srl.key
      binds: [kind.txt:/kind.txt:ro]
  nodes:
    a:
      kind: linux
      binds:
        - launch.py:/launch.py:ro
        - ./files/map.json:/map.json
        - /lab/sub:/sub
        - ../secret:/secret
        - link:/link
        - big.bin:/big
        - ~/home:/home
        - __clabDir__/x:/x
    b: {kind: nokia_srlinux}
    c:
      kind: linux
      license: |
        inline
        license
`
	if err := os.WriteFile(filepath.Join(dir, "t.clab.yml"), []byte(topo), 0o644); err != nil {
		t.Fatal(err)
	}
	d := newFakeDocker()
	d.containers = []docker.Container{{ID: "1", Name: "clab-t-a", State: "running",
		Labels: map[string]string{labelClabLab: "t", labelClabNode: "a", labelClabTopo: "/lab/t.clab.yml"}}}
	got, err := runReadTopology(&Labs{Docker: d, HostRoot: root}, `{"lab": "t"}`)
	if err != nil {
		t.Fatal(err)
	}
	res := got.(HostTopology)
	wantFiles := map[string]string{
		"launch.py": "print('patched')\n", "./files/map.json": "{}\n", "kind.txt": "kind\n",
		"all.bin": "\x00\xff", "srl.key": "license\n",
	}
	for ref, text := range wantFiles {
		data, _ := base64.StdEncoding.DecodeString(res.Files[ref])
		if string(data) != text {
			t.Errorf("file %s %q, want %q", ref, data, text)
		}
	}
	wantErrors := map[string]string{
		"/lab/sub": "not a regular file", "../secret": "outside the folder",
		"link": "leads outside the folder", "big.bin": "file too large",
	}
	for ref, text := range wantErrors {
		if !strings.Contains(res.FileErrors[ref], text) {
			t.Errorf("error of %s %q, want %q", ref, res.FileErrors[ref], text)
		}
	}
	if len(res.Files) != len(wantFiles) || len(res.FileErrors) != len(wantErrors) {
		t.Errorf("files %v errors %v", res.Files, res.FileErrors)
	}
}

// TestReadTopologyFIFO: a FIFO named as the topology file or as a startup configuration is
// refused, not waited on for ever.
func TestReadTopologyFIFO(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "lab")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	fifo := filepath.Join(dir, "fifo.cfg")
	if err := syscall.Mkfifo(fifo, 0o644); err != nil {
		t.Skipf("no FIFO here: %v", err)
	}
	l := &Labs{HostRoot: root}
	err := withinSeconds(t, fifo, func() error {
		_, err := l.readFolderFile("/lab/t.clab.yml", "fifo.cfg", 100)
		return err
	})
	if err == nil || !strings.Contains(err.Error(), "not a regular file") {
		t.Errorf("startup config: %v", err)
	}
	err = withinSeconds(t, fifo, func() error {
		_, err := readLimited(fifo, 100)
		return err
	})
	if err == nil || !strings.Contains(err.Error(), "not a regular file") {
		t.Errorf("topology file: %v", err)
	}
}

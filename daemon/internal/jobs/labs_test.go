package jobs

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/clab"
	"netstudio/daemon/internal/docker"
)

// fakeDocker keeps networks, volumes and containers in memory.
type fakeDocker struct {
	mu         sync.Mutex
	calls      []string
	networks   map[string]docker.Network
	nextID     int
	volumes    map[string]map[string]string
	inUse      map[string]string // volume -> container id
	containers []docker.Container
	// attached are containers outside any lab on a network (an external network).
	attached map[string]map[string]docker.NetworkEndpoint
	// errs[call] is returned by that call ("network remove", "volume create"...).
	errs map[string]error
	// mountpoints are the host folders of the volumes (volume inspect), logs the text of a
	// container by id (TailLogs).
	mountpoints map[string]string
	logs        map[string]string
	// execs is what a command prints in a container, by container id (ExecRun).
	execs map[string]docker.ExecResult
}

func newFakeDocker() *fakeDocker {
	return &fakeDocker{
		networks: map[string]docker.Network{}, volumes: map[string]map[string]string{},
		inUse: map[string]string{}, errs: map[string]error{},
	}
}

func (f *fakeDocker) record(call string) error {
	f.calls = append(f.calls, call)
	return f.errs[strings.SplitN(call, " ", 3)[0]+" "+strings.SplitN(call, " ", 3)[1]]
}

func notFound(call, msg string) error {
	return &docker.StatusError{Call: call, Status: 404, Message: msg}
}

func (f *fakeDocker) NetworkInspect(_ context.Context, name string) (docker.Network, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.record("network inspect " + name); err != nil {
		return docker.Network{}, err
	}
	n, ok := f.networks[name]
	if !ok {
		return n, notFound("network inspect", "network "+name+" not found")
	}
	stored := n.Containers
	n.Containers = map[string]docker.NetworkEndpoint{}
	for k, e := range stored {
		n.Containers[k] = e
	}
	for _, c := range f.containers {
		if ip, on := c.Networks[name]; on {
			n.Containers[c.ID] = docker.NetworkEndpoint{Name: c.Name, IPv4Address: ip + "/24"}
		}
	}
	for id, e := range f.attached[name] {
		n.Containers[id] = e
	}
	return n, nil
}

func (f *fakeDocker) NetworkCreate(_ context.Context, spec docker.NetworkSpec) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.record("network create " + spec.Name); err != nil {
		return "", err
	}
	if _, ok := f.networks[spec.Name]; ok {
		return "", &docker.StatusError{Call: "network create", Status: 409, Message: "network with name " + spec.Name + " already exists"}
	}
	f.nextID++
	id := fmt.Sprintf("%012x%s", f.nextID, strings.Repeat("0", 52))
	opts := map[string]string{"subnet": spec.Subnet, "gateway": spec.Gateway}
	for k, v := range spec.Options {
		opts[k] = v
	}
	f.networks[spec.Name] = docker.Network{ID: id, Name: spec.Name, Driver: "bridge", Options: opts, Labels: spec.Labels}
	return id, nil
}

func (f *fakeDocker) NetworkRemove(_ context.Context, name string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.record("network remove " + name); err != nil {
		return err
	}
	if _, ok := f.networks[name]; !ok {
		return notFound("network remove", "network "+name+" not found")
	}
	delete(f.networks, name)
	return nil
}

func (f *fakeDocker) VolumeInspect(_ context.Context, name string) (docker.Volume, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.record("volume inspect " + name); err != nil {
		return docker.Volume{}, err
	}
	labels, ok := f.volumes[name]
	if !ok {
		return docker.Volume{}, notFound("volume inspect", "get "+name+": no such volume")
	}
	return docker.Volume{Name: name, Labels: labels, Mountpoint: f.mountpoints[name]}, nil
}

func (f *fakeDocker) ExecRun(_ context.Context, container string, cmd []string) (docker.ExecResult, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	// The result goes with an error too: ExecRun gives a cut output with ErrExecOutputCut.
	err := f.record("exec run " + container + " " + strings.Join(cmd, " "))
	return f.execs[container], err
}

func (f *fakeDocker) ExecRunAs(_ context.Context, container, user string, cmd []string) (docker.ExecResult, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	call := "exec run " + container + " " + strings.Join(cmd, " ")
	if user != "" {
		call = "exec run as " + user + " " + container + " " + strings.Join(cmd, " ")
	}
	err := f.record(call)
	return f.execs[container], err
}

func (f *fakeDocker) TailLogs(_ context.Context, container string, lines int) ([]byte, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.record("container logs " + container); err != nil {
		return nil, err
	}
	all := strings.SplitAfter(strings.TrimSuffix(f.logs[container], "\n"), "\n")
	all[len(all)-1] += "\n"
	if len(all) > lines {
		all = all[len(all)-lines:]
	}
	return []byte(strings.Join(all, "")), nil
}

func (f *fakeDocker) VolumeCreate(_ context.Context, name string, labels map[string]string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.record("volume create " + name); err != nil {
		return err
	}
	f.volumes[name] = labels
	return nil
}

func (f *fakeDocker) VolumeRemove(_ context.Context, name string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.record("volume remove " + name); err != nil {
		return err
	}
	if _, ok := f.volumes[name]; !ok {
		return notFound("volume remove", "get "+name+": no such volume")
	}
	if id := f.inUse[name]; id != "" {
		return &docker.StatusError{Call: "volume remove", Status: 409,
			Message: "remove " + name + ": volume is in use - [" + id[:12] + "]"}
	}
	delete(f.volumes, name)
	return nil
}

func (f *fakeDocker) ContainerList(_ context.Context, labels map[string]string) ([]docker.Container, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.record("container list"); err != nil {
		return nil, err
	}
	var out []docker.Container
	for _, c := range f.containers {
		match := true
		for k, v := range labels {
			if c.Labels[k] != v {
				match = false
			}
		}
		if match {
			out = append(out, c)
		}
	}
	return out, nil
}

// fakeFirewall writes the rules Docker 28+ writes for each network of the fake Docker,
// plus extra ones.
type fakeFirewall struct {
	docker   *fakeDocker
	noDrop   bool
	userRule string
	err      error
	// added are the rules Ensure wrote, as "<chain> <rule>".
	added []string
}

func (f *fakeFirewall) Ensure(_ context.Context, chain string, rule []string) (bool, error) {
	if f.err != nil {
		return false, f.err
	}
	line := chain + " " + strings.Join(rule, " ")
	if slices.Contains(f.added, line) {
		return false, nil
	}
	f.added = append(f.added, line)
	return true, nil
}

func (f *fakeFirewall) Delete(_ context.Context, chain string, rule []string) (bool, error) {
	if f.err != nil {
		return false, f.err
	}
	line := chain + " " + strings.Join(rule, " ")
	i := slices.Index(f.added, line)
	if i < 0 {
		return false, nil
	}
	f.added = slices.Delete(f.added, i, i+1)
	return true, nil
}

func (f *fakeFirewall) Rules(_ context.Context, chain string) ([]string, error) {
	if f.err != nil {
		return nil, f.err
	}
	f.docker.mu.Lock()
	defer f.docker.mu.Unlock()
	var rules []string
	switch chain {
	case "DOCKER":
		rules = append(rules, "-N DOCKER")
		for _, n := range f.docker.networks {
			br := bridgeName(n.ID)
			verdict := "DROP"
			if f.noDrop {
				verdict = "ACCEPT"
			}
			rules = append(rules, fmt.Sprintf("-A DOCKER ! -i %s -o %s -j %s", br, br, verdict))
		}
	case "DOCKER-USER":
		rules = append(rules, "-N DOCKER-USER")
		for _, line := range f.added {
			if rule, ok := strings.CutPrefix(line, "DOCKER-USER "); ok {
				rules = append(rules, "-A DOCKER-USER "+rule)
			}
		}
		if f.userRule != "" {
			for _, n := range f.docker.networks {
				rules = append(rules, fmt.Sprintf(f.userRule, bridgeName(n.ID)))
			}
		}
	}
	return rules, nil
}

// testOutput keeps the log lines and the last progress.
type testOutput struct {
	mu      sync.Mutex
	lines   []string
	percent int
}

func (o *testOutput) Log(format string, args ...any) {
	o.mu.Lock()
	defer o.mu.Unlock()
	o.lines = append(o.lines, fmt.Sprintf(format, args...))
}

func (o *testOutput) Progress(percent int, _ string) {
	o.mu.Lock()
	defer o.mu.Unlock()
	o.percent = percent
}

func (o *testOutput) text() string {
	o.mu.Lock()
	defer o.mu.Unlock()
	return strings.Join(o.lines, "\n")
}

// Container ids of the contract scenario (tests/contract/labs.json).
var contractIDs = map[string]string{
	"n1": "e886cf1bcdad4f0e9b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d1e2f3a",
	"n2": "a7f502ce5f534f0e9b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d1e2f3a",
	"n3": "92c91c6e4d6e4f0e9b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d1e2f3a",
}

// labHost is a fake host: the containerlab fake creates, stops and removes the containers of
// the linux-3 test topology in the Docker fake, as the library would.
type labHost struct {
	labs   *Labs
	docker *fakeDocker
	clab   *clab.Fake
	fw     *fakeFirewall
	dir    string
	// mgmt is the management network the fake deploy attaches n1 and n2 to.
	mgmt string
}

func newLabHost(t *testing.T) *labHost {
	t.Helper()
	d := newFakeDocker()
	c := &clab.Fake{Errs: map[string]error{}}
	h := &labHost{docker: d, clab: c, fw: &fakeFirewall{docker: d}, dir: t.TempDir(), mgmt: "lab-linux-3"}
	h.labs = &Labs{Docker: d, Clab: c, Firewall: h.fw, Dir: h.dir}
	c.OnCall = h.onClab
	return h
}

func (h *labHost) onClab(call string) {
	if h.clab.Errs[call] != nil {
		return
	}
	d := h.docker
	d.mu.Lock()
	defer d.mu.Unlock()
	switch call {
	case "deploy":
		d.containers = nil
		for _, n := range []string{"n1", "n2", "n3"} {
			nets := map[string]string{h.mgmt: map[string]string{"n1": "172.20.3.11", "n2": "172.20.3.12"}[n]}
			if n == "n3" {
				nets = map[string]string{"none": ""}
				d.inUse["netstudio-12-31"] = contractIDs[n]
			}
			d.containers = append(d.containers, docker.Container{
				ID: contractIDs[n], Name: "clab-linux-3-" + n, State: "running", Networks: nets,
				Labels: map[string]string{labelClabLab: "linux-3", labelClabNode: n, labelClabLong: "clab-linux-3-" + n},
			})
		}
	case "destroy":
		d.containers = nil
		delete(d.inUse, "netstudio-12-31")
	case "stop", "start", "restart":
		// The nodes of the call ("stop <topo> [n2]"), every node without a list.
		only := map[string]bool{}
		if calls := h.clab.Calls; len(calls) > 0 {
			last := calls[len(calls)-1]
			if i := strings.LastIndex(last, " ["); i >= 0 && strings.HasSuffix(last, "]") {
				for _, n := range strings.Fields(last[i+2 : len(last)-1]) {
					only[n] = true
				}
			}
		}
		state := map[string]string{"stop": "exited", "start": "running", "restart": "running"}[call]
		for i, c := range d.containers {
			if len(only) > 0 && !only[c.Labels[labelClabNode]] {
				continue
			}
			d.containers[i].State = state
			park := clab.ParkPrefix + c.Name
			h.clab.Netns = slices.DeleteFunc(h.clab.Netns, func(n string) bool { return n == park })
			if call == "stop" {
				h.clab.Netns = append(h.clab.Netns, park)
			}
		}
	}
}

func runJob(t *testing.T, l *Labs, jobType string, payload any) (any, error, *testOutput) {
	t.Helper()
	data, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	d := NewDispatcher(nil, quiet())
	l.Register(d)
	out := &testOutput{}
	result, err := d.handlers[jobType](context.Background(), api.Job{ID: 1, Type: jobType, Payload: data}, out)
	return result, err, out
}

// contractCase is one lab job of tests/contract/labs.json: its payload and recorded result.
type contractCase struct {
	name    string
	jobType string
	payload json.RawMessage
	status  string
	result  json.RawMessage
	err     string
}

func contractCases(t *testing.T) []contractCase {
	t.Helper()
	cases := contractFile(t, "labs.json")
	if len(cases) < 7 {
		t.Fatalf("%d lab jobs in labs.json", len(cases))
	}
	return cases
}

// contractFile reads the lab jobs of one scenario of tests/contract.
func contractFile(t *testing.T, name string) []contractCase {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "contract", name))
	if err != nil {
		t.Fatal(err)
	}
	var s struct {
		Steps []struct {
			Name    string          `json:"name"`
			Server  string          `json:"server"`
			Type    string          `json:"type"`
			Payload json.RawMessage `json:"payload"`
			Request *struct {
				Path string `json:"path"`
				Body struct {
					Status string          `json:"status"`
					Result json.RawMessage `json:"result"`
					Error  string          `json:"error"`
				} `json:"body"`
			} `json:"request"`
		} `json:"steps"`
	}
	if err := json.Unmarshal(data, &s); err != nil {
		t.Fatal(err)
	}
	var cases []contractCase
	for _, step := range s.Steps {
		switch {
		case step.Server == "queue_job":
			cases = append(cases, contractCase{name: step.Name, jobType: step.Type, payload: step.Payload})
		case step.Request != nil && strings.HasSuffix(step.Request.Path, "/result"):
			c := &cases[len(cases)-1]
			c.status, c.result, c.err = step.Request.Body.Status, step.Request.Body.Result, step.Request.Body.Error
		}
	}
	return cases
}

// TestContractScenario runs the payloads of tests/contract/labs.json, in order, on a fake
// host and checks that each handler gives the recorded result (or error).
func TestContractScenario(t *testing.T) {
	h := newLabHost(t)
	for _, c := range contractCases(t) {
		if c.err != "" && strings.Contains(c.err, "host port") {
			h.clab.Errs["deploy"] = errors.New("Error response from daemon: failed to set up container networking: " +
				"driver failed programming external connectivity on endpoint clab-linux-3-n1: failed to bind host " +
				"port 0.0.0.0:20022/tcp: address already in use")
		}
		d := NewDispatcher(nil, quiet())
		h.labs.Register(d)
		out := &testOutput{}
		got, err := d.handlers[c.jobType](context.Background(), api.Job{ID: 1, Type: c.jobType, Payload: c.payload}, out)
		if c.status == api.JobFailed {
			if err == nil || err.Error() != c.err {
				t.Fatalf("%s: error\n  %v\nwant\n  %s", c.name, err, c.err)
			}
			if got == nil {
				got = map[string]any{}
			}
		} else if err != nil {
			t.Fatalf("%s: %v\nlog:\n%s", c.name, err, out.text())
		}
		data, _ := json.Marshal(got)
		if !jsonEqual(t, data, c.result) {
			t.Errorf("%s: result\n  %s\nwant\n  %s", c.name, data, c.result)
		}
	}
	// The failed deploy cleaned up: no container, no network; the volume was recreated.
	if len(h.docker.containers) != 0 || len(h.docker.networks) != 0 {
		t.Errorf("left after the failed deploy: %+v %+v", h.docker.containers, h.docker.networks)
	}
	if _, ok := h.docker.volumes["netstudio-12-31"]; !ok {
		t.Error("volume removed by the failed deploy")
	}
}

func jsonEqual(t *testing.T, a, b []byte) bool {
	t.Helper()
	var x, y any
	if err := json.Unmarshal(a, &x); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(b, &y); err != nil {
		t.Fatal(err)
	}
	ja, _ := json.Marshal(x)
	jb, _ := json.Marshal(y)
	return bytes.Equal(ja, jb)
}

const linux3 = `name: linux-3
prefix: clab
mgmt:
  network: lab-linux-3
  ipv4-subnet: 172.20.3.0/24
  ipv4-gw: 172.20.3.1
  external-access: false
topology:
  nodes:
    n1: {kind: linux, mgmt-ipv4: 172.20.3.11}
    n2: {kind: linux, mgmt-ipv4: 172.20.3.12}
    n3: {kind: linux, network-mode: none, volumes: ["netstudio-12-31:/data"]}
  links:
    - endpoints: ["n1:eth1", "n2:eth1"]
    - endpoints: ["n2:eth2", "n3:eth1"]
`

func deployPayloadFor(outbound, recreate bool) map[string]any {
	return map[string]any{
		"lab_id": 12, "name": "linux-3", "yaml": linux3,
		"files":   []map[string]any{{"path": "configs/n1.cfg", "content": "aG9zdG5hbWUgbjEK"}},
		"network": map[string]any{"outbound": outbound},
		"volumes": []map[string]any{{"id": 31, "docker_name": "netstudio-12-31", "recreate": recreate}},
	}
}

func TestDeployCreatesNetworkVolumesAndFiles(t *testing.T) {
	h := newLabHost(t)
	res, err, out := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false))
	if err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	n := h.docker.networks["lab-linux-3"]
	if n.Options[optionMasquerade] != "false" || n.Options[optionMTU] != "1500" || n.Labels[labelLab] != "12" ||
		n.Options["subnet"] != "172.20.3.0/24" || n.Options["gateway"] != "172.20.3.1" {
		t.Errorf("network %+v", n)
	}
	if _, ok := n.Options["com.docker.network.bridge.gateway_mode_ipv4"]; ok {
		t.Error("gateway mode set: must stay Docker's default (nat)")
	}
	if l := h.docker.volumes["netstudio-12-31"]; l[labelLab] != "12" || l[labelVolume] != "31" {
		t.Errorf("volume labels %v", l)
	}
	topo, err := os.ReadFile(filepath.Join(h.dir, "linux-3", "linux-3.clab.yml"))
	if err != nil || string(topo) != linux3 {
		t.Errorf("topology %q %v", topo, err)
	}
	if cfg, err := os.ReadFile(filepath.Join(h.dir, "linux-3", "configs", "n1.cfg")); err != nil || string(cfg) != "hostname n1\n" {
		t.Errorf("startup file %q %v", cfg, err)
	}
	r := res.(DeployResult)
	if len(r.Nodes) != 3 || r.Nodes[0].State != "running" || r.Nodes[0].MgmtIPv4 != "172.20.3.11" ||
		r.Volumes[0].Status != VolumeCreated {
		t.Errorf("result %+v", r)
	}
	if want := "deploy " + filepath.Join(h.dir, "linux-3", "linux-3.clab.yml"); !slices.Contains(h.clab.CallList(), want) {
		t.Errorf("calls %v", h.clab.CallList())
	}
	for _, line := range []string{"network lab-linux-3 created (172.20.3.0/24, gateway 172.20.3.1, outbound access off)",
		"volume netstudio-12-31 created", "isolation rules of br-"} {
		if !strings.Contains(out.text(), line) {
			t.Errorf("log has no %q:\n%s", line, out.text())
		}
	}
	if out.percent != 100 {
		t.Errorf("progress %d", out.percent)
	}

	// Deploy again on a running lab: destroyed first, volume reused with its data.
	res, err, out = runJob(t, h.labs, LabDeploy, deployPayloadFor(true, false))
	if err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	if !strings.Contains(out.text(), "still has 3 containers: destroying them first") {
		t.Errorf("log:\n%s", out.text())
	}
	if res.(DeployResult).Volumes[0].Status != VolumeExisting {
		t.Errorf("volume %+v", res.(DeployResult).Volumes)
	}
	if _, ok := h.docker.networks["lab-linux-3"].Options[optionMasquerade]; ok {
		t.Error("masquerade option set with outbound access on")
	}
}

func TestDeployRecreatesVolume(t *testing.T) {
	h := newLabHost(t)
	h.docker.volumes["netstudio-12-31"] = map[string]string{labelLab: "12"}
	res, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, true))
	if err != nil {
		t.Fatal(err)
	}
	if res.(DeployResult).Volumes[0].Status != VolumeCreated {
		t.Errorf("result %+v", res)
	}
	if !slices.Contains(h.docker.calls, "volume remove netstudio-12-31") {
		t.Errorf("calls %v", h.docker.calls)
	}
}

func TestDeployRecreateRefusedWhileInUse(t *testing.T) {
	h := newLabHost(t)
	h.docker.volumes["netstudio-12-31"] = map[string]string{labelLab: "12"}
	h.docker.inUse["netstudio-12-31"] = contractIDs["n3"]
	_, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, true))
	if !errors.Is(err, ErrVolumeInUse) {
		t.Fatalf("error %v", err)
	}
}

func TestDeployIsolation(t *testing.T) {
	for name, fw := range map[string]fakeFirewall{
		"no drop rule":        {noDrop: true},
		"DOCKER-USER accepts": {userRule: "-A DOCKER-USER -i %s -m comment --comment \"set by containerlab\" -j ACCEPT"},
		"iptables missing":    {err: errors.New("exec: \"iptables\": executable file not found in $PATH")},
	} {
		t.Run(name, func(t *testing.T) {
			h := newLabHost(t)
			*h.fw = fw
			h.fw.docker = h.docker
			_, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false))
			if !errors.Is(err, ErrIsolation) {
				t.Fatalf("error %v", err)
			}
			if len(h.docker.networks) != 0 {
				t.Errorf("network left: %v", h.docker.networks)
			}
			if slices.ContainsFunc(h.clab.CallList(), func(c string) bool { return strings.HasPrefix(c, "deploy") }) {
				t.Error("deployed anyway")
			}
		})
	}
	// A DOCKER-USER rule that only names another bridge is fine.
	h := newLabHost(t)
	h.fw.userRule = "-A DOCKER-USER -i br-other%.0s -j ACCEPT"
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
}

func TestDeployFailureCleansUp(t *testing.T) {
	h := newLabHost(t)
	h.clab.Errs["deploy"] = errors.New("node n1 failed: image not found")
	_, err, out := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false))
	if err == nil || errors.Is(err, ErrPortInUse) || !strings.Contains(err.Error(), "containerlab deploy failed: node n1 failed") {
		t.Fatalf("error %v", err)
	}
	calls := h.clab.CallList()
	if len(calls) != 2 || !strings.HasPrefix(calls[1], "destroy ") {
		t.Errorf("calls %v", calls)
	}
	if len(h.docker.networks) != 0 {
		t.Errorf("network left")
	}
	if !strings.Contains(out.text(), "deploy failed: node n1 failed") {
		t.Errorf("log:\n%s", out.text())
	}
	// A port taken by a container is ErrPortInUse too.
	h.clab.Errs["deploy"] = errors.New("Bind for 0.0.0.0:20022 failed: port is already allocated")
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); !errors.Is(err, ErrPortInUse) {
		t.Errorf("error %v", err)
	}
}

func TestDeployRefusesBadPayloads(t *testing.T) {
	for name, change := range map[string]func(p map[string]any){
		"no lab id":    func(p map[string]any) { delete(p, "lab_id") },
		"unknown key":  func(p map[string]any) { p["extra"] = 1 },
		"bad lab name": func(p map[string]any) { p["name"] = "../etc" },
		"name differs": func(p map[string]any) { p["name"] = "linux-4" },
		"external access": func(p map[string]any) {
			p["yaml"] = strings.Replace(linux3, "external-access: false", "external-access: true", 1)
		},
		"external access unset": func(p map[string]any) { p["yaml"] = strings.Replace(linux3, "  external-access: false\n", "", 1) },
		"bad subnet":            func(p map[string]any) { p["yaml"] = strings.Replace(linux3, "172.20.3.0/24", "fd00::/64", 1) },
		"gateway outside": func(p map[string]any) {
			p["yaml"] = strings.Replace(linux3, "ipv4-gw: 172.20.3.1", "ipv4-gw: 10.0.0.1", 1)
		},
		"not yaml":           func(p map[string]any) { p["yaml"] = "name: [" },
		"file outside":       func(p map[string]any) { p["files"] = []map[string]any{{"path": "../x.cfg", "content": ""}} },
		"absolute file":      func(p map[string]any) { p["files"] = []map[string]any{{"path": "/etc/passwd", "content": ""}} },
		"file over topology": func(p map[string]any) { p["files"] = []map[string]any{{"path": "linux-3.clab.yml", "content": ""}} },
		"file not base64":    func(p map[string]any) { p["files"] = []map[string]any{{"path": "a.cfg", "content": "%%%"}} },
		"bad volume name":    func(p map[string]any) { p["volumes"] = []map[string]any{{"id": 1, "docker_name": "a/b"}} },
	} {
		t.Run(name, func(t *testing.T) {
			h := newLabHost(t)
			p := deployPayloadFor(false, false)
			change(p)
			_, err, _ := runJob(t, h.labs, LabDeploy, p)
			if !errors.Is(err, ErrInvalidPayload) {
				t.Fatalf("error %v", err)
			}
			if len(h.docker.calls) != 0 || len(h.clab.CallList()) != 0 {
				t.Errorf("acted on a bad payload: %v %v", h.docker.calls, h.clab.CallList())
			}
		})
	}
}

func TestDestroyPausedLab(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	if _, err, _ := runJob(t, h.labs, LabStopNodes, map[string]any{"name": "linux-3"}); err != nil {
		t.Fatal(err)
	}
	if len(h.clab.Netns) != 3 {
		t.Fatalf("parking netns %v", h.clab.Netns)
	}
	res, err, out := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3"})
	if err != nil {
		t.Fatal(err)
	}
	if r := res.(DestroyResult); !r.OK || len(r.Leftovers) != 0 {
		t.Errorf("result %+v", r)
	}
	if len(h.clab.Netns) != 0 {
		t.Errorf("parking netns left: %v", h.clab.Netns)
	}
	if len(h.docker.networks) != 0 {
		t.Errorf("network left")
	}
	if _, ok := h.docker.volumes["netstudio-12-31"]; !ok {
		t.Error("destroy removed the volume")
	}
	if _, err := os.Stat(filepath.Join(h.dir, "linux-3")); !os.IsNotExist(err) {
		t.Errorf("lab folder left: %v", err)
	}
	if !strings.Contains(out.text(), "nothing left but its volumes") ||
		!strings.Contains(out.text(), "3 parking netns of paused nodes removed") {
		t.Errorf("log:\n%s", out.text())
	}

	// Destroying again (force stop cleanup after a destroy): nothing to do, ok.
	res, err, _ = runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3"})
	if err != nil || !res.(DestroyResult).OK {
		t.Fatalf("%+v %v", res, err)
	}
}

func TestDestroyLeftovers(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	h.docker.errs["network remove"] = &docker.StatusError{Call: "network remove", Status: 403, Message: "network lab-linux-3 has active endpoints"}
	h.clab.Errs["netns-delete"] = errors.New("device or resource busy")
	res, err, _ := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3"})
	if err != nil {
		t.Fatal(err)
	}
	r := res.(DestroyResult)
	if r.OK || len(r.Leftovers) != 4 || !strings.Contains(strings.Join(r.Leftovers, "|"), "network lab-linux-3: Docker network remove: 403") ||
		!strings.Contains(r.Leftovers[0], "netns clab-park-clab-linux-3-n1: device or resource busy") {
		t.Errorf("result %+v", r)
	}
	if _, err := os.Stat(filepath.Join(h.dir, "linux-3", "linux-3.clab.yml")); err != nil {
		t.Errorf("lab folder removed with leftovers: %v", err)
	}
}

func TestDestroyWithoutLabFolder(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	if err := os.RemoveAll(filepath.Join(h.dir, "linux-3")); err != nil {
		t.Fatal(err)
	}
	_, err, _ := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3"})
	if !errors.Is(err, ErrLabNotFound) || !strings.Contains(err.Error(), "has 3 containers on the host but no topology file") {
		t.Fatalf("error %v", err)
	}
	// With the YAML in the payload the daemon writes it back and destroys.
	res, err, out := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3", "yaml": linux3})
	if err != nil || !res.(DestroyResult).OK {
		t.Fatalf("%+v %v", res, err)
	}
	if !strings.Contains(out.text(), "lab folder was gone") || len(h.docker.containers) != 0 {
		t.Errorf("log:\n%s", out.text())
	}
}

// labelContainers gives the containers of the fake host the NetStudio lab label of lab id
// (what the topology of a deploy sets); "" removes it (a lab deployed before the label).
func (h *labHost) labelContainers(id string) {
	h.docker.mu.Lock()
	defer h.docker.mu.Unlock()
	for i := range h.docker.containers {
		labels := maps.Clone(h.docker.containers[i].Labels)
		if id == "" {
			delete(labels, labelLab)
		} else {
			labels[labelLab] = id
		}
		h.docker.containers[i].Labels = labels
	}
}

// TestDestroyChecksTheLabID: a lab.destroy queued for lab 7 under the name linux-3, run once
// lab 12 deployed under that name, must not remove the containers of lab 12. The containers
// carry the lab id (netstudio.lab), and so does the lab bridge of a deploy.
func TestDestroyChecksTheLabID(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	h.labelContainers("12")
	_, err, _ := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3", "lab_id": 7})
	if !errors.Is(err, ErrOtherLab) || !strings.Contains(err.Error(), "NetStudio lab 12, not 7") {
		t.Fatalf("error %v", err)
	}
	if len(h.docker.containers) != 3 || len(h.clab.CallList()) != 1 {
		t.Fatalf("acted on the other lab: %v", h.clab.CallList())
	}
	// A lab deployed before the container label: its lab bridge still names it.
	h.labelContainers("")
	if _, err, _ := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3", "lab_id": 7}); !errors.Is(err, ErrOtherLab) {
		t.Fatalf("error %v", err)
	}
	// Its own id destroys it.
	res, err, _ := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3", "lab_id": 12})
	if err != nil || !res.(DestroyResult).OK || len(h.docker.containers) != 0 {
		t.Fatalf("%+v %v", res, err)
	}
}

// TestDestroyWithoutLabID: a payload of an older server (no lab_id) and containers of an
// older deploy (no label) destroy as before.
func TestDestroyWithoutLabID(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	h.labelContainers("12")
	if res, err, _ := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3"}); err != nil || !res.(DestroyResult).OK {
		t.Fatalf("%+v %v", res, err)
	}
	// An external management network has no lab bridge, an older deploy no container label.
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	delete(h.docker.networks, "lab-linux-3")
	if res, err, _ := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3", "lab_id": 7}); err != nil || !res.(DestroyResult).OK {
		t.Fatalf("%+v %v", res, err)
	}
	// A bad id is refused before anything.
	if _, err, _ := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3", "lab_id": -1}); !errors.Is(err, ErrInvalidPayload) {
		t.Fatalf("error %v", err)
	}
}

// TestDeployKeepsAnotherLab: the containers left under the name of the deploy belong to
// another NetStudio lab: the deploy fails instead of destroying them.
func TestDeployKeepsAnotherLab(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	h.labelContainers("7")
	_, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false))
	if !errors.Is(err, ErrOtherLab) || len(h.docker.containers) != 3 {
		t.Fatalf("error %v, containers %d", err, len(h.docker.containers))
	}
	// Its own leftovers are destroyed first, as before.
	h.labelContainers("12")
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
}

// TestLabsFolderPrivate: the lab folders hold startup configurations and licenses, readable by
// any host user unless their parent is closed. The daemon creates the labs folder 0700 and
// closes one an older daemon left open, on deploy and when it writes a topology back.
func TestLabsFolderPrivate(t *testing.T) {
	h := newLabHost(t)
	h.labs.Dir = filepath.Join(h.dir, "labs")
	mode := func() os.FileMode {
		t.Helper()
		info, err := os.Stat(h.labs.Dir)
		if err != nil {
			t.Fatal(err)
		}
		return info.Mode().Perm()
	}
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	if m := mode(); m != 0o700 {
		t.Errorf("new labs folder %v", m)
	}
	// An open folder of an older daemon is closed on the next deploy.
	if err := os.Chmod(h.labs.Dir, 0o755); err != nil {
		t.Fatal(err)
	}
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	if m := mode(); m != 0o700 {
		t.Errorf("labs folder after a deploy %v", m)
	}
	// And when a destroy writes the topology back.
	if err := os.Chmod(h.labs.Dir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.RemoveAll(filepath.Join(h.labs.Dir, "linux-3")); err != nil {
		t.Fatal(err)
	}
	if _, err, _ := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3", "yaml": linux3}); err != nil {
		t.Fatal(err)
	}
	if m := mode(); m != 0o700 {
		t.Errorf("labs folder after a destroy %v", m)
	}
}

func TestDeployWithoutLabFolder(t *testing.T) {
	// The daemon was reinstalled: the lab folder is gone, the containers of the lab are not.
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	if err := os.RemoveAll(filepath.Join(h.dir, "linux-3")); err != nil {
		t.Fatal(err)
	}
	topo := filepath.Join(h.dir, "linux-3", "linux-3.clab.yml")
	res, err, out := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false))
	if err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	if len(res.(DeployResult).Nodes) != 3 || !strings.Contains(out.text(), "lab folder was gone") {
		t.Errorf("%+v\n%s", res, out.text())
	}
	var calls []string
	for _, c := range h.clab.CallList() {
		if !strings.HasPrefix(c, "netns-delete ") {
			calls = append(calls, c)
		}
	}
	want := []string{"deploy " + topo, "destroy " + topo, "deploy " + topo}
	if !slices.Equal(calls, want) {
		t.Errorf("calls %v, want %v", calls, want)
	}
}

func TestLifecycle(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabStopNodes, map[string]any{"name": "linux-3"}); !errors.Is(err, ErrLabNotFound) {
		t.Fatalf("stop before deploy: %v", err)
	}
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	topo := filepath.Join(h.dir, "linux-3", "linux-3.clab.yml")
	res, err, _ := runJob(t, h.labs, LabStopNodes, map[string]any{"name": "linux-3"})
	if err != nil || res.(NodesResult).Nodes[1].State != "exited" {
		t.Fatalf("stop: %+v %v", res, err)
	}
	res, err, _ = runJob(t, h.labs, LabStartNodes, map[string]any{"name": "linux-3"})
	if err != nil || res.(NodesResult).Nodes[1].State != "running" {
		t.Fatalf("start: %+v %v", res, err)
	}
	res, err, _ = runJob(t, h.labs, NodeRestart, map[string]any{"lab": "linux-3", "node": "n2"})
	if err != nil || res.(RestartResult).Node.Name != "n2" {
		t.Fatalf("restart: %+v %v", res, err)
	}
	calls := h.clab.CallList()
	want := []string{"stop " + topo, "start " + topo, "restart " + topo + " [n2]"}
	if !slices.Equal(calls[1:], want) {
		t.Errorf("calls %v, want %v", calls[1:], want)
	}
	if _, err, _ := runJob(t, h.labs, NodeRestart, map[string]any{"lab": "linux-3", "node": "n9"}); !errors.Is(err, ErrInvalidPayload) {
		t.Errorf("restart of an unknown node: %v", err)
	}
	h.clab.Errs["stop"] = errors.New("boom")
	if _, err, _ := runJob(t, h.labs, LabStopNodes, map[string]any{"name": "linux-3"}); err == nil ||
		err.Error() != "containerlab could not stop the nodes of linux-3: boom" {
		t.Errorf("stop error %v", err)
	}
}

// TestRestartWritesStartupFiles: a node.restart with files writes them in the lab folder and
// the node folder before the restart; a path out of the node folder is
// refused before anything is written or restarted.
func TestRestartWritesStartupFiles(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	files := []map[string]any{
		{"path": "configs/n1.cfg", "content": "aG9zdG5hbWUgbjEgdjIK"},
		{"path": "clab-linux-3/n1/config/startup-config.cfg", "content": "aG9zdG5hbWUgbjEgdjIK"},
	}
	res, err, out := runJob(t, h.labs, NodeRestart, map[string]any{"lab": "linux-3", "node": "n1", "files": files})
	if err != nil || res.(RestartResult).Node.Name != "n1" {
		t.Fatalf("restart: %+v %v", res, err)
	}
	for _, name := range []string{"configs/n1.cfg", "clab-linux-3/n1/config/startup-config.cfg"} {
		data, err := os.ReadFile(filepath.Join(h.dir, "linux-3", name))
		if err != nil || string(data) != "hostname n1 v2\n" {
			t.Errorf("%s: %q %v", name, data, err)
		}
	}
	if !strings.Contains(out.text(), "new startup configuration of n1 written") {
		t.Errorf("log:\n%s", out.text())
	}
	calls := h.clab.CallList()
	if last := calls[len(calls)-1]; !strings.HasPrefix(last, "restart ") {
		t.Errorf("last call %q", last)
	}
	before := len(calls)
	for _, path := range []string{"clab-linux-3/n2/config/startup-config.cfg", "../x.cfg", "linux-3.clab.yml", "clab-linux-3x/n1/a"} {
		bad := []map[string]any{{"path": path, "content": "eA=="}}
		_, err, _ := runJob(t, h.labs, NodeRestart, map[string]any{"lab": "linux-3", "node": "n1", "files": bad})
		if !errors.Is(err, ErrInvalidPayload) {
			t.Errorf("%s: %v", path, err)
		}
	}
	bad := []map[string]any{{"path": "configs/n1.cfg", "content": "%%%"}}
	if _, err, _ := runJob(t, h.labs, NodeRestart, map[string]any{"lab": "linux-3", "node": "n1", "files": bad}); !errors.Is(err, ErrInvalidPayload) {
		t.Errorf("not base64: %v", err)
	}
	if n := len(h.clab.CallList()); n != before {
		t.Errorf("a refused restart called containerlab: %v", h.clab.CallList()[before:])
	}
}

// TestRestartFilesDoNotFollowLinks: the node folder is writable from inside the node, so a
// link planted there must not make the daemon write outside the lab folder. A link at the file
// itself is replaced by the new file; a linked folder on the way is refused.
func TestRestartFilesDoNotFollowLinks(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	outside := t.TempDir()
	victim := filepath.Join(outside, "authorized_keys")
	if err := os.WriteFile(victim, []byte("host file\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	nodeDir := filepath.Join(h.dir, "linux-3", "clab-linux-3", "n1")
	if err := os.MkdirAll(filepath.Join(nodeDir, "config"), 0o755); err != nil {
		t.Fatal(err)
	}
	leaf := filepath.Join(nodeDir, "config", "startup-config.cfg")
	if err := os.Symlink(victim, leaf); err != nil {
		t.Fatal(err)
	}
	files := []map[string]any{{"path": "clab-linux-3/n1/config/startup-config.cfg", "content": "aG9zdG5hbWUgbjEgdjIK"}}
	if _, err, _ := runJob(t, h.labs, NodeRestart, map[string]any{"lab": "linux-3", "node": "n1", "files": files}); err != nil {
		t.Fatalf("restart over a linked file: %v", err)
	}
	if data, _ := os.ReadFile(victim); string(data) != "host file\n" {
		t.Errorf("the host file was overwritten through the link: %q", data)
	}
	if info, err := os.Lstat(leaf); err != nil || !info.Mode().IsRegular() {
		t.Errorf("the link was not replaced by a regular file: %v %v", info, err)
	} else if data, _ := os.ReadFile(leaf); string(data) != "hostname n1 v2\n" {
		t.Errorf("new file %q", data)
	}

	// A linked folder on the way: the job fails and nothing lands outside.
	if err := os.RemoveAll(filepath.Join(nodeDir, "config")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(nodeDir, "config")); err != nil {
		t.Fatal(err)
	}
	files = []map[string]any{{"path": "clab-linux-3/n1/config/new.cfg", "content": "aG9zdG5hbWUgbjEgdjIK"}}
	if _, err, _ := runJob(t, h.labs, NodeRestart, map[string]any{"lab": "linux-3", "node": "n1", "files": files}); err == nil {
		t.Error("restart through a linked folder succeeded")
	}
	if _, err := os.Lstat(filepath.Join(outside, "new.cfg")); err == nil {
		t.Error("a file was written outside the lab folder")
	}
}

// TestRestartPeers: the peers of restart_peers whose link was recreated restart after the node,
// the others are logged; a vrnetlab peer rewired is logged; a peer that
// is not another node of the lab is refused before anything restarts.
func TestRestartPeers(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	topo := filepath.Join(h.dir, "linux-3", "linux-3.clab.yml")
	h.clab.Restarts = map[string]clab.Restart{
		"n2": {Exited: true, Recreated: []string{"n1:eth1 -- n2:eth1"}, Peers: []string{"n1"}, Rewired: []string{"n1: eth1 <-> tap1"}},
	}
	before := len(h.clab.CallList())
	payload := map[string]any{"lab": "linux-3", "node": "n2", "restart_peers": []string{"n1", "n3"}}
	res, err, out := runJob(t, h.labs, NodeRestart, payload)
	if err != nil || res.(RestartResult).Node.Name != "n2" {
		t.Fatalf("restart: %+v %v", res, err)
	}
	if calls := h.clab.CallList()[before:]; !slices.Equal(calls, []string{"restart " + topo + " [n2]", "restart " + topo + " [n1]"}) {
		t.Errorf("calls %v", calls)
	}
	for _, line := range []string{
		"tc wiring of a vrnetlab peer to its VM applied again: n1: eth1 <-> tap1",
		"restarting peer n1: its link to n2 was recreated",
		"peer n3 not restarted: no link to it was recreated",
	} {
		if !strings.Contains(out.text(), line) {
			t.Errorf("log has no %q:\n%s", line, out.text())
		}
	}

	h.clab.Restarts["n1"] = clab.Restart{Missing: []string{"eth1 (n1:eth1 -- n2:eth1)"}}
	payload["restart_peers"] = []string{"n1"}
	if _, err, _ := runJob(t, h.labs, NodeRestart, payload); err == nil ||
		!strings.HasPrefix(err.Error(), "n2 restarted, but its peer n1 did not: node n1 of linux-3 started without interfaces") {
		t.Errorf("peer restart failing: %v", err)
	}

	before = len(h.clab.CallList())
	for _, peer := range []string{"n2", "n9"} {
		payload["restart_peers"] = []string{peer}
		if _, err, _ := runJob(t, h.labs, NodeRestart, payload); !errors.Is(err, ErrInvalidPayload) {
			t.Errorf("restart_peers %s: %v", peer, err)
		}
	}
	if len(h.clab.CallList()) != before {
		t.Errorf("restarted with a bad peer: %v", h.clab.CallList()[before:])
	}
}

// TestRestartExitedNode: a node whose container had exited gets its links recreated, which the
// job log says; a node that still misses an interface fails the job
// with the interfaces and what to do, and a link that was skipped is logged with its reason.
func TestRestartExitedNode(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	h.clab.Restarts = map[string]clab.Restart{
		"n2": {Exited: true, Recreated: []string{"n1:eth1 -- n2:eth1", "n2:eth2 -- n3:eth1"}},
	}
	res, err, out := runJob(t, h.labs, NodeRestart, map[string]any{"lab": "linux-3", "node": "n2"})
	if err != nil || res.(RestartResult).Node.Name != "n2" {
		t.Fatalf("restart: %+v %v", res, err)
	}
	for _, line := range []string{
		"n2 had stopped: its network namespace and the veths of its links were gone, its links are recreated",
		"link n1:eth1 -- n2:eth1 recreated",
		"link n2:eth2 -- n3:eth1 recreated",
	} {
		if !strings.Contains(out.text(), line) {
			t.Errorf("log has no %q:\n%s", line, out.text())
		}
	}

	h.clab.Restarts["n2"] = clab.Restart{
		Exited:  true,
		Skipped: []string{"n2:eth2 -- n3:eth1: peer n3 is stopped: start it, then restart this node again"},
		Missing: []string{"eth2 (n2:eth2 -- n3:eth1)"},
	}
	res, err, out = runJob(t, h.labs, NodeRestart, map[string]any{"lab": "linux-3", "node": "n2"})
	want := "node n2 of linux-3 started without interfaces eth2 (n2:eth2 -- n3:eth1): " +
		"its links could not be recreated, redeploy the lab"
	if res != nil || err == nil || err.Error() != want {
		t.Errorf("restart with a missing interface: %+v %v", res, err)
	}
	if !strings.Contains(out.text(), "link n2:eth2 -- n3:eth1: peer n3 is stopped") {
		t.Errorf("log:\n%s", out.text())
	}
}

func TestInspect(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabInspect, map[string]any{"name": "linux-3"}); !errors.Is(err, ErrLabNotFound) {
		t.Fatalf("inspect of no lab: %v", err)
	}
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	// n2's container is gone (removed by hand): missing.
	h.docker.containers = slices.DeleteFunc(h.docker.containers, func(c docker.Container) bool {
		return c.Labels[labelClabNode] == "n2"
	})
	res, err, _ := runJob(t, h.labs, LabInspect, map[string]any{"name": "linux-3"})
	if err != nil {
		t.Fatal(err)
	}
	r := res.(InspectResult)
	if r.Nodes[1] != (NodeState{Name: "n2", State: StateMissing}) || len(r.Links) != 2 {
		t.Errorf("result %+v", r)
	}
	if r.Nodes[0].Health != "" {
		t.Errorf("n1 has no healthcheck: health %q", r.Nodes[0].Health)
	}
	// The Docker health of a running container goes with its state.
	h.docker.mu.Lock()
	for i := range h.docker.containers {
		h.docker.containers[i].Health = docker.HealthStarting
	}
	h.docker.mu.Unlock()
	res, err, _ = runJob(t, h.labs, LabInspect, map[string]any{"name": "linux-3"})
	if err != nil {
		t.Fatal(err)
	}
	if r := res.(InspectResult); r.Nodes[0].Health != docker.HealthStarting {
		t.Errorf("n1 health %q, want starting", r.Nodes[0].Health)
	}
	// Without the topology file, the containers are reported as they are.
	if err := os.RemoveAll(filepath.Join(h.dir, "linux-3")); err != nil {
		t.Fatal(err)
	}
	res, err, _ = runJob(t, h.labs, LabInspect, map[string]any{"name": "linux-3"})
	if err != nil || len(res.(InspectResult).Nodes) != 2 || len(res.(InspectResult).Links) != 0 {
		t.Fatalf("%+v %v", res, err)
	}
}

func TestRemoveVolumes(t *testing.T) {
	h := newLabHost(t)
	ours := map[string]string{labelLab: "12"}
	h.docker.volumes["v-free"] = ours
	h.docker.volumes["v-used"] = ours
	h.docker.inUse["v-used"] = contractIDs["n1"]
	h.docker.volumes["v-broken"] = ours
	res, err, _ := runJob(t, h.labs, VolumesRemove, map[string]any{"volumes": []map[string]string{
		{"docker_name": "v-free"}, {"docker_name": "v-used"}, {"docker_name": "v-gone"},
	}})
	if !errors.Is(err, ErrVolumeInUse) || !strings.Contains(err.Error(), "v-used is used by a container") {
		t.Fatalf("error %v", err)
	}
	var statuses []string
	for _, v := range res.(VolumesResult).Volumes {
		statuses = append(statuses, v.DockerName+"="+v.Status)
	}
	if want := []string{"v-free=removed", "v-used=in_use", "v-gone=absent"}; !slices.Equal(statuses, want) {
		t.Errorf("statuses %v", statuses)
	}
	if e := res.(VolumesResult).Volumes[1].Error; !strings.HasPrefix(e, "v-used is used by a container") {
		t.Errorf("error %q", e)
	}
	h.docker.errs["volume remove"] = errors.New("Docker does not answer")
	res, err, _ = runJob(t, h.labs, VolumesRemove, map[string]any{"volumes": []map[string]string{{"docker_name": "v-broken"}}})
	if err == nil || errors.Is(err, ErrVolumeInUse) || res.(VolumesResult).Volumes[0].Status != VolumeRemoveKO {
		t.Errorf("%+v %v", res, err)
	}
	h.docker.errs = map[string]error{}
	h.docker.volumes["v-free2"] = ours
	res, err, _ = runJob(t, h.labs, VolumesRemove, map[string]any{"volumes": []map[string]string{
		{"docker_name": "v-free2"}, {"docker_name": "v-gone"},
	}})
	if err != nil || len(res.(VolumesResult).Volumes) != 2 {
		t.Errorf("%+v %v", res, err)
	}
	if _, err, _ := runJob(t, h.labs, VolumesRemove, map[string]any{"volumes": []map[string]string{{"docker_name": "../x"}}}); !errors.Is(err, ErrInvalidPayload) {
		t.Errorf("bad name: %v", err)
	}
}

func TestOneJobPerLab(t *testing.T) {
	l := &Labs{}
	out := &testOutput{}
	unlock, err := l.lock(context.Background(), "a", out)
	if err != nil {
		t.Fatal(err)
	}
	// Another lab is not blocked.
	unlockB, err := l.lock(context.Background(), "b", out)
	if err != nil {
		t.Fatal(err)
	}
	unlockB()

	got := make(chan error, 1)
	go func() {
		u, err := l.lock(context.Background(), "a", out)
		if err == nil {
			u()
		}
		got <- err
	}()
	select {
	case <-got:
		t.Fatal("second job of lab a did not wait")
	case <-time.After(50 * time.Millisecond):
	}
	unlock()
	if err := <-got; err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out.text(), "waiting for the job running on lab a") {
		t.Errorf("log:\n%s", out.text())
	}

	// A waiting job gives up when the daemon stops.
	unlock, _ = l.lock(context.Background(), "a", out)
	defer unlock()
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := l.lock(ctx, "a", out); !errors.Is(err, context.Canceled) {
		t.Errorf("error %v", err)
	}
}

func TestRegisterLabJobs(t *testing.T) {
	d := NewDispatcher(nil, quiet())
	(&Labs{}).Register(d)
	got := d.Types()
	want := []string{ConfigSave, ContainerLogs, LabDeploy, LabDestroy, LabDestroyUnmanaged, LabInspect, LabReadTopology, LabRecreateNodes, LabStartNodes, LabStopNodes, NodeExec, NodeRestart, VolumeList, VolumeRead, VolumesRemove}
	sort.Strings(want)
	if !slices.Equal(got, want) {
		t.Errorf("types %v", got)
	}
}

// lab.stop_nodes and lab.start_nodes with a node list act on those
// nodes only; a bad list is refused before containerlab is called.
func TestStopAndStartOneNode(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	before := len(h.clab.CallList())
	if _, err, out := runJob(t, h.labs, LabStopNodes, map[string]any{"name": "linux-3", "nodes": []string{"n2"}}); err != nil {
		t.Fatal(err)
	} else if !strings.Contains(out.text(), "stopping node n2 of lab linux-3") ||
		!strings.Contains(out.text(), "node n2 of lab linux-3 stopped in") {
		t.Errorf("log:\n%s", out.text())
	}
	if _, err, out := runJob(t, h.labs, LabStartNodes, map[string]any{"name": "linux-3", "nodes": []string{"n2"}}); err != nil {
		t.Fatal(err)
	} else if !strings.Contains(out.text(), "starting node n2 of lab linux-3") {
		t.Errorf("log:\n%s", out.text())
	}
	calls := h.clab.CallList()[before:]
	if len(calls) != 2 || !strings.HasPrefix(calls[0], "stop ") || !strings.HasSuffix(calls[0], " [n2]") ||
		!strings.HasPrefix(calls[1], "start ") || !strings.HasSuffix(calls[1], " [n2]") {
		t.Errorf("calls %v", calls)
	}
	for name, nodes := range map[string][]string{"unknown": {"n9"}, "twice": {"n1", "n1"}} {
		before := len(h.clab.CallList())
		_, err, _ := runJob(t, h.labs, LabStopNodes, map[string]any{"name": "linux-3", "nodes": nodes})
		if !errors.Is(err, ErrInvalidPayload) {
			t.Errorf("%s: error %v", name, err)
		}
		if len(h.clab.CallList()) != before {
			t.Errorf("%s: containerlab called on a bad list", name)
		}
	}
}

// A node stopped from NetStudio starts through node.restart: its links come back from the
// parking netns, the log does not call it a crash.
func TestRestartParkedNode(t *testing.T) {
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	h.clab.Restarts = map[string]clab.Restart{"n2": {Parked: true}}
	_, err, out := runJob(t, h.labs, NodeRestart, map[string]any{"lab": "linux-3", "node": "n2"})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out.text(), "n2 was stopped from NetStudio: its links come back from its parking netns") ||
		strings.Contains(out.text(), "links are recreated") {
		t.Errorf("log:\n%s", out.text())
	}
}

// TestUnloadableTopologyDoesNotWedgeTheLab: containerlab cannot load the topology file left in
// the lab folder (a kind it no longer knows, a file cut short). With no container of the lab
// on the host there is nothing for containerlab to destroy: destroy and deploy remove the
// folder and the bridge themselves instead of failing for ever.
func TestUnloadableTopologyDoesNotWedgeTheLab(t *testing.T) {
	unloadable := fmt.Errorf("%w: unknown kind \"old_kind\"", clab.ErrLoad)
	wedge := func(t *testing.T) *labHost {
		t.Helper()
		h := newLabHost(t)
		h.clab.Errs["deploy"] = errors.New("node n1 failed: image not found")
		if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err == nil {
			t.Fatal("deploy did not fail")
		}
		delete(h.clab.Errs, "deploy")
		h.docker.networks["lab-linux-3"] = docker.Network{ID: strings.Repeat("a", 64), Name: "lab-linux-3"}
		h.clab.Errs["destroy"] = unloadable
		return h
	}

	t.Run("destroy", func(t *testing.T) {
		h := wedge(t)
		res, err, out := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3"})
		if err != nil {
			t.Fatalf("%v\n%s", err, out.text())
		}
		if r := res.(DestroyResult); !r.OK {
			t.Errorf("result %+v", r)
		}
		if _, ok := h.docker.networks["lab-linux-3"]; ok {
			t.Error("bridge left")
		}
		if _, err := os.Stat(filepath.Join(h.dir, "linux-3")); !os.IsNotExist(err) {
			t.Errorf("lab folder left: %v", err)
		}
		if !strings.Contains(out.text(), "containerlab destroy of linux-3: containerlab cannot load the topology: unknown kind") {
			t.Errorf("log:\n%s", out.text())
		}
	})

	t.Run("deploy", func(t *testing.T) {
		h := wedge(t)
		if _, err, out := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
			t.Fatalf("%v\n%s", err, out.text())
		}
	})

	t.Run("containers left", func(t *testing.T) {
		// Containers of the lab are still there: removing the folder would lose the only
		// way to destroy them, the error stays.
		h := newLabHost(t)
		if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
			t.Fatal(err)
		}
		h.clab.Errs["destroy"] = unloadable
		if _, err, _ := runJob(t, h.labs, LabDestroy, map[string]any{"name": "linux-3"}); !errors.Is(err, clab.ErrLoad) {
			t.Fatalf("error %v", err)
		}
		if _, err := os.Stat(filepath.Join(h.dir, "linux-3", "linux-3.clab.yml")); err != nil {
			t.Errorf("topology removed: %v", err)
		}
	})
}

// TestVolumesOfOtherOwnersAreKept: volumes.remove and the recreate of a deploy remove only
// volumes labelled as lab volumes, as volume.read reads only those: a volume of the host that
// happens to have a lab volume name is not NetStudio's to delete.
func TestVolumesOfOtherOwnersAreKept(t *testing.T) {
	h := newLabHost(t)
	h.docker.volumes["netstudio-12-31"] = map[string]string{"owner": "someone"}
	res, err, _ := runJob(t, h.labs, VolumesRemove, map[string]any{"volumes": []map[string]string{{"docker_name": "netstudio-12-31"}}})
	if err == nil || !strings.Contains(err.Error(), "not a volume of a lab") {
		t.Errorf("error %v", err)
	}
	if v := res.(VolumesResult).Volumes[0]; v.Status != VolumeRemoveKO {
		t.Errorf("result %+v", v)
	}
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, true)); !errors.Is(err, ErrInvalidPayload) ||
		!strings.Contains(err.Error(), "not a volume of a lab") {
		t.Errorf("deploy: %v", err)
	}
	if _, ok := h.docker.volumes["netstudio-12-31"]; !ok {
		t.Error("the volume was removed")
	}
}

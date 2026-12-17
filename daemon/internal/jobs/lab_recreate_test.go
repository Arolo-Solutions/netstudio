package jobs

import (
	"bytes"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"netstudio/daemon/internal/clab"
	"netstudio/daemon/internal/docker"
)

// toolTopology is linux-3 plus a node of a stack instance, "tool": a management address, a
// data volume, no data link.
const toolTopology = `name: linux-3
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
    tool: {kind: linux, mgmt-ipv4: 172.20.3.20, volumes: ["netstudio-12-40:/app/storage"]}
  links:
    - endpoints: ["n1:eth1", "n2:eth1"]
    - endpoints: ["n2:eth2", "n3:eth1"]
`

// recreateHost is a deployed lab with the node "tool" and its volume; the fake containerlab
// removes the containers of destroy_nodes and creates the ones of apply (a missing "tool").
func recreateHost(t *testing.T) *labHost {
	t.Helper()
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	topo := filepath.Join(h.dir, "linux-3", "linux-3.clab.yml")
	if err := os.WriteFile(topo, []byte(toolTopology), 0o644); err != nil {
		t.Fatal(err)
	}
	tool := docker.Container{
		ID: "tool000000000000", Name: "clab-linux-3-tool", State: "running",
		Networks: map[string]string{h.mgmt: "172.20.3.20"},
		Labels:   map[string]string{labelClabLab: "linux-3", labelClabNode: "tool", labelClabLong: "clab-linux-3-tool"},
	}
	h.docker.containers = append(h.docker.containers, tool)
	h.docker.volumes["netstudio-12-40"] = map[string]string{labelLab: "12", labelVolume: "40"}
	h.docker.inUse["netstudio-12-40"] = tool.ID
	base := h.clab.OnCall
	h.clab.Plans = clab.Plan{Added: []string{"tool"}}
	h.clab.OnCall = func(call string) {
		h.docker.mu.Lock()
		defer h.docker.mu.Unlock()
		switch call {
		case "destroy_nodes":
			h.docker.containers = slices.DeleteFunc(h.docker.containers, func(c docker.Container) bool {
				return c.Labels[labelClabNode] == "tool"
			})
			delete(h.docker.inUse, "netstudio-12-40")
		case "apply":
			h.docker.containers = append(h.docker.containers, tool)
		default:
			h.docker.mu.Unlock()
			base(call)
			h.docker.mu.Lock()
		}
	}
	return h
}

func recreatePayloadFor(nodes ...string) map[string]any {
	return map[string]any{
		"name": "linux-3", "lab_id": 12, "nodes": nodes,
		"volumes": []map[string]any{{"id": 40, "docker_name": "netstudio-12-40"}},
	}
}

func clabCalls(h *labHost, from int) []string {
	var out []string
	for _, c := range h.clab.CallList()[from:] {
		out = append(out, strings.Fields(c)[0])
	}
	return out
}

func TestRecreateNodesOnlyTheseNodes(t *testing.T) {
	h := recreateHost(t)
	before := len(h.clab.CallList())
	res, err, out := runJob(t, h.labs, LabRecreateNodes, recreatePayloadFor("tool"))
	if err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	if got := clabCalls(h, before); !slices.Equal(got, []string{"destroy_nodes", "plan", "apply"}) {
		t.Errorf("containerlab calls %v: only the nodes are destroyed and created, never the lab", got)
	}
	if last := h.clab.CallList()[before]; !strings.HasSuffix(last, " [tool]") {
		t.Errorf("destroy call %q", last)
	}
	r := res.(RecreateResult)
	if len(r.Volumes) != 1 || r.Volumes[0].Status != VolumeCreated || r.Volumes[0].DockerName != "netstudio-12-40" {
		t.Errorf("volumes %+v: removed, then made again empty", r.Volumes)
	}
	labels := h.docker.volumes["netstudio-12-40"]
	if labels[labelLab] != "12" || labels[labelVolume] != "40" {
		t.Errorf("volume labels %v", labels)
	}
	wantCalls := []string{"volume remove netstudio-12-40", "volume inspect netstudio-12-40", "volume create netstudio-12-40"}
	var volumeCalls []string
	for _, c := range h.docker.calls {
		if strings.HasPrefix(c, "volume") && strings.HasSuffix(c, "netstudio-12-40") {
			volumeCalls = append(volumeCalls, c)
		}
	}
	if !strings.Contains(strings.Join(volumeCalls, "|"), strings.Join(wantCalls, "|")) {
		t.Errorf("docker volume calls %v", volumeCalls)
	}
	states := map[string]string{}
	for _, n := range r.Nodes {
		states[n.Name] = n.State
	}
	if states["tool"] != "running" || states["n1"] != "running" || states["n2"] != "running" {
		t.Errorf("states %v: the other nodes are not touched", states)
	}
	for _, line := range []string{"destroying the containers of tool", "the other nodes keep running", "recreated in"} {
		if !strings.Contains(out.text(), line) {
			t.Errorf("log lacks %q:\n%s", line, out.text())
		}
	}
}

func TestRecreateNodesRefusesAPlanThatTouchesOthers(t *testing.T) {
	cases := map[string]clab.Plan{
		"started":   {Added: []string{"tool"}, Started: []string{"n2"}},
		"recreated": {Added: []string{"tool"}, Recreated: []string{"n1"}},
		"deleted":   {Added: []string{"tool"}, Deleted: []string{"old"}},
		"restarted": {Added: []string{"tool"}, Restarted: []string{"n1"}},
		"other add": {Added: []string{"tool", "n9"}},
		"nothing":   {},
	}
	for name, plan := range cases {
		t.Run(name, func(t *testing.T) {
			h := recreateHost(t)
			h.clab.Plans = plan
			before := len(h.clab.CallList())
			_, err, _ := runJob(t, h.labs, LabRecreateNodes, recreatePayloadFor("tool"))
			if err == nil || !strings.Contains(err.Error(), "nothing was created, redeploy the lab") {
				t.Fatalf("err = %v", err)
			}
			if slices.Contains(clabCalls(h, before), "apply") {
				t.Error("containerlab created nodes although the plan touches others")
			}
		})
	}
}

func TestRecreateNodesRefusesBadPayloads(t *testing.T) {
	for name, payload := range map[string]map[string]any{
		"no node":       recreatePayloadFor(),
		"unknown":       recreatePayloadFor("n9"),
		"twice":         recreatePayloadFor("tool", "tool"),
		"data link":     recreatePayloadFor("tool", "n1"),
		"bad volume":    {"name": "linux-3", "lab_id": 12, "nodes": []string{"tool"}, "volumes": []map[string]any{{"id": 1, "docker_name": "../etc"}}},
		"missing name":  {"nodes": []string{"tool"}},
		"no lab folder": {"name": "other-lab", "nodes": []string{"tool"}},
	} {
		t.Run(name, func(t *testing.T) {
			h := recreateHost(t)
			before := len(h.clab.CallList())
			_, err, _ := runJob(t, h.labs, LabRecreateNodes, payload)
			if !errors.Is(err, ErrInvalidPayload) && !errors.Is(err, ErrLabNotFound) {
				t.Fatalf("err = %v", err)
			}
			if got := clabCalls(h, before); len(got) != 0 {
				t.Errorf("containerlab called on a bad job: %v", got)
			}
		})
	}
}

func TestRecreateNodesStopsWhenTheDestroyFails(t *testing.T) {
	h := recreateHost(t)
	h.clab.Errs["destroy_nodes"] = errors.New("boom")
	_, err, _ := runJob(t, h.labs, LabRecreateNodes, recreatePayloadFor("tool"))
	if err == nil || !strings.Contains(err.Error(), "could not destroy tool of linux-3: boom") {
		t.Fatalf("err = %v", err)
	}
	for _, c := range h.docker.calls {
		if strings.Contains(c, "netstudio-12-40") && strings.HasPrefix(c, "volume remove") {
			t.Error("a volume was removed although the destroy failed")
		}
	}
}

func TestRecreateNodesVolumeStillInUse(t *testing.T) {
	h := recreateHost(t)
	h.clab.OnCall = func(call string) {
		if call == "destroy_nodes" {
			return // the fake container stays: the volume is still used
		}
	}
	before := len(h.clab.CallList())
	_, err, _ := runJob(t, h.labs, LabRecreateNodes, recreatePayloadFor("tool"))
	if !errors.Is(err, ErrVolumeInUse) {
		t.Fatalf("err = %v", err)
	}
	if got := clabCalls(h, before); !slices.Equal(got, []string{"destroy_nodes"}) {
		t.Errorf("calls %v: nothing after a volume that cannot be emptied", got)
	}
}

func TestRecreateNodesOneJobPerLab(t *testing.T) {
	// The job takes the lab lock like the other lab jobs: a second one waits.
	h := recreateHost(t)
	if _, err, _ := runJob(t, h.labs, LabRecreateNodes, recreatePayloadFor("tool")); err != nil {
		t.Fatal(err)
	}
	if _, err, _ := runJob(t, h.labs, LabRecreateNodes, recreatePayloadFor("tool")); err != nil {
		t.Fatalf("a second run after the first: %v", err)
	}
}

// TestContractRecreatePayloadDecodes: the payload of tests/contract/recreate.json (the shape
// NetStudio builds) decodes strictly into recreatePayload.
func TestContractRecreatePayloadDecodes(t *testing.T) {
	data, err := os.ReadFile("../../../tests/contract/recreate.json")
	if err != nil {
		t.Fatal(err)
	}
	var scenario struct {
		Steps []struct {
			Type    string          `json:"type"`
			Payload json.RawMessage `json:"payload"`
		} `json:"steps"`
	}
	if err := json.Unmarshal(data, &scenario); err != nil {
		t.Fatal(err)
	}
	found := false
	for _, step := range scenario.Steps {
		if step.Type != LabRecreateNodes {
			continue
		}
		found = true
		decoder := json.NewDecoder(bytes.NewReader(step.Payload))
		decoder.DisallowUnknownFields()
		var p recreatePayload
		if err := decoder.Decode(&p); err != nil {
			t.Fatalf("the fixture payload does not decode strictly: %v", err)
		}
		if p.Name == "" || len(p.Nodes) == 0 || len(p.Volumes) == 0 || p.LabID == 0 {
			t.Fatalf("payload %+v", p)
		}
	}
	if !found {
		t.Fatal("no lab.recreate_nodes step in the fixture")
	}
}

// onlyToolTopology is a lab whose only node is "tool": recreating it is recreating the lab.
const onlyToolTopology = `name: linux-3
prefix: clab
mgmt:
  network: lab-linux-3
  ipv4-subnet: 172.20.3.0/24
  ipv4-gw: 172.20.3.1
  external-access: false
topology:
  nodes:
    tool: {kind: linux, mgmt-ipv4: 172.20.3.20, volumes: ["netstudio-12-40:/app/storage"]}
`

func TestRecreateNodesAllTheNodesDeploysTheLab(t *testing.T) {
	h := recreateHost(t)
	topo := filepath.Join(h.dir, "linux-3", "linux-3.clab.yml")
	if err := os.WriteFile(topo, []byte(onlyToolTopology), 0o644); err != nil {
		t.Fatal(err)
	}
	// Only the tool is left in the lab: its destroy leaves no container.
	h.docker.containers = slices.DeleteFunc(h.docker.containers, func(c docker.Container) bool {
		return c.Labels[labelClabNode] != "tool"
	})
	tool := h.docker.containers[0]
	base := h.clab.OnCall
	h.clab.OnCall = func(call string) {
		if call == "deploy" {
			h.docker.mu.Lock()
			h.docker.containers = append(h.docker.containers, tool)
			h.docker.mu.Unlock()
			return
		}
		base(call)
	}
	before := len(h.clab.CallList())
	res, err, out := runJob(t, h.labs, LabRecreateNodes, recreatePayloadFor("tool"))
	if err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	if got := clabCalls(h, before); !slices.Equal(got, []string{"destroy_nodes", "deploy"}) {
		t.Errorf("containerlab calls %v: destroy the nodes, then a normal deployment, no plan", got)
	}
	if !strings.Contains(out.text(), "these are all the nodes of the lab") {
		t.Errorf("log lacks the reason:\n%s", out.text())
	}
	states := map[string]string{}
	for _, n := range res.(RecreateResult).Nodes {
		states[n.Name] = n.State
	}
	if states["tool"] != "running" {
		t.Errorf("states %v", states)
	}
}

func TestRecreateNodesNoContainerLeftDeploysTheLab(t *testing.T) {
	// The topology holds other nodes but none has a container (the lab is not up): the plan of
	// containerlab means nothing, a deployment creates the nodes.
	h := recreateHost(t)
	tool := h.docker.containers[len(h.docker.containers)-1]
	h.docker.containers = slices.DeleteFunc(h.docker.containers, func(c docker.Container) bool {
		return c.Labels[labelClabNode] != "tool"
	})
	base := h.clab.OnCall
	h.clab.OnCall = func(call string) {
		if call == "deploy" {
			h.docker.mu.Lock()
			h.docker.containers = append(h.docker.containers, tool)
			h.docker.mu.Unlock()
			return
		}
		base(call)
	}
	before := len(h.clab.CallList())
	if _, err, out := runJob(t, h.labs, LabRecreateNodes, recreatePayloadFor("tool")); err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	if got := clabCalls(h, before); !slices.Equal(got, []string{"destroy_nodes", "deploy"}) {
		t.Errorf("containerlab calls %v", got)
	}
}

func TestRecreateNodesTheGuardSaysWhatTheServerPlanned(t *testing.T) {
	for name, tc := range map[string]struct {
		plan clab.Plan
		want []string
	}{
		"other add":  {clab.Plan{Added: []string{"tool", "n9"}}, []string{"it would create n9, tool instead of tool"}},
		"no add":     {clab.Plan{}, []string{"it would create no node instead of tool"}},
		"wrong node": {clab.Plan{Added: []string{"n9"}}, []string{"it would create n9 instead of tool"}},
		"started":    {clab.Plan{Added: []string{"tool"}, Started: []string{"n2"}}, []string{"start n2"}},
		"both":       {clab.Plan{Added: []string{"n9"}, Deleted: []string{"old"}}, []string{"it would create n9 instead of tool", "delete old"}},
	} {
		t.Run(name, func(t *testing.T) {
			h := recreateHost(t)
			h.clab.Plans = tc.plan
			_, err, _ := runJob(t, h.labs, LabRecreateNodes, recreatePayloadFor("tool"))
			if err == nil {
				t.Fatal("no error")
			}
			for _, w := range tc.want {
				if !strings.Contains(err.Error(), w) {
					t.Errorf("err = %v, lacks %q", err, w)
				}
			}
			if strings.Contains(err.Error(), "it would create other nodes") {
				t.Errorf("the old vague message is back: %v", err)
			}
		})
	}
}

func TestRecreateNodesApplyFailsThenFullDeploy(t *testing.T) {
	h := recreateHost(t)
	h.clab.Errs["apply"] = errors.New("boom")
	tool := h.docker.containers[len(h.docker.containers)-1]
	base := h.clab.OnCall
	h.clab.OnCall = func(call string) {
		if call == "deploy" {
			h.docker.mu.Lock()
			h.docker.containers = append(h.docker.containers, tool)
			h.docker.mu.Unlock()
			return
		}
		base(call)
	}
	before := len(h.clab.CallList())
	_, err, out := runJob(t, h.labs, LabRecreateNodes, recreatePayloadFor("tool"))
	if err != nil {
		t.Fatalf("%v\n%s", err, out.text())
	}
	if got := clabCalls(h, before); !slices.Equal(got, []string{"destroy_nodes", "plan", "apply", "deploy"}) {
		t.Errorf("containerlab calls %v", got)
	}
	for _, line := range []string{"failed (boom): trying a full deployment", "the full deployment of lab linux-3 worked"} {
		if !strings.Contains(out.text(), line) {
			t.Errorf("log lacks %q:\n%s", line, out.text())
		}
	}
}

func TestRecreateNodesApplyAndFullDeployBothFail(t *testing.T) {
	h := recreateHost(t)
	h.clab.Errs["apply"] = errors.New("boom")
	h.clab.Errs["deploy"] = errors.New("bang")
	_, err, _ := runJob(t, h.labs, LabRecreateNodes, recreatePayloadFor("tool"))
	if err == nil || !strings.Contains(err.Error(), "boom") || !strings.Contains(err.Error(), "full deployment tried next failed too: bang") {
		t.Fatalf("err = %v: both errors are told", err)
	}
}

func TestRecreateNodesFullDeployFailureIsTold(t *testing.T) {
	h := recreateHost(t)
	h.docker.containers = slices.DeleteFunc(h.docker.containers, func(c docker.Container) bool {
		return c.Labels[labelClabNode] != "tool"
	})
	h.clab.Errs["deploy"] = errors.New("bang")
	_, err, _ := runJob(t, h.labs, LabRecreateNodes, recreatePayloadFor("tool"))
	if err == nil || !strings.Contains(err.Error(), "could not deploy the lab again: bang") {
		t.Fatalf("err = %v", err)
	}
}

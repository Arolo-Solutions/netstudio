package jobs

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/clab"
	"netstudio/daemon/internal/docker"
)

// srl2 is srl-2 (tests/topologies/srl-2.json) as NetStudio renders it, plus a cRPD and an XRd
// node for the kinds that save without reporting a file or keep the configuration inside.
const srl2 = `name: srl-2
prefix: clab
mgmt:
  network: lab-srl-2
  ipv4-subnet: 172.20.4.0/24
  external-access: false
topology:
  defaults:
    kind: juniper_crpd
  nodes:
    srl1: {kind: nokia_srlinux}
    l1: {kind: linux}
    c1: {}
    x1: {kind: cisco_xrd}
  links:
    - endpoints: ["srl1:e1-1", "l1:eth1"]
`

// srlConfig is the saved configuration of srl1 in tests/contract/configs.json.
const srlConfig = "{\n  \"srl_nokia-system:system\": {\n    \"information\": {\n      \"location\": \"contract test\"\n    }\n  }\n}\n"

// xrdOutput is what xrcmd "show running-config" prints on XRd 25.4.2 (lab host, 2026-11-06),
// shortened; xrdConfig is the configuration kept.
const (
	xrdOutput = "!! Building configuration...\n!! IOS XR Configuration 25.4.2\n" +
		"!! Last configuration change at Fri Nov  6 22:35:22 2026 by ZTP\n!\nhostname x1\ngrpc\n port 57400\n!\nend\n"
	xrdConfig = "!\nhostname x1\ngrpc\n port 57400\n!\nend\n"
)

// c1Config is what "cli show conf" prints on the cRPD node c1.
const c1Config = "## Last commit: 2026-11-10 21:04:11 UTC by root\nsystem { host-name c1; }\n"

// configHost puts srl-2 on a fake host: topology file, running containers, the saved file
// that containerlab's save writes for srl1 (reported config/config.json), and what the
// commands the daemon runs in c1 (cRPD) and x1 (XRd) print. c1 has the file of an earlier save.
func configHost(t *testing.T) *labHost {
	t.Helper()
	h := newLabHost(t)
	h.clab.OnCall = nil
	dir := filepath.Join(h.dir, "srl-2")
	writeFile(t, filepath.Join(dir, "srl-2.clab.yml"), srl2)
	labDir := filepath.Join(dir, "clab-srl-2")
	writeFile(t, filepath.Join(labDir, "srl1", "config", "config.json"), srlConfig)
	writeFile(t, filepath.Join(labDir, "c1", "config", "juniper.conf"), "system { host-name old; }\n")
	h.clab.Saves = map[string]clab.Saved{
		"srl1": {LabDir: filepath.Join(labDir, "srl1"), Path: filepath.Join(labDir, "srl1", "config", "config.json")},
	}
	// XRd prints its running configuration (xrcmd), after a banner the daemon drops.
	h.docker.execs = map[string]docker.ExecResult{"x1-id": {Stdout: xrdOutput}, "c1-id": {Stdout: c1Config}}
	for _, n := range []string{"srl1", "l1", "c1", "x1"} {
		h.docker.containers = append(h.docker.containers, docker.Container{
			ID: n + "-id", Name: "clab-srl-2-" + n, State: "running",
			Labels: map[string]string{labelClabLab: "srl-2", labelClabNode: n},
		})
	}
	return h
}

func writeFile(t *testing.T, path, content string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func saveResult(t *testing.T, res any, err error) map[string]SavedConfig {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
	got := map[string]SavedConfig{}
	for _, n := range res.(ConfigsResult).Nodes {
		got[n.Name] = n
	}
	return got
}

func decoded(t *testing.T, c SavedConfig) string {
	t.Helper()
	data, err := base64.StdEncoding.DecodeString(c.Content)
	if err != nil || c.Error != "" {
		t.Fatalf("%s: %q %v", c.Name, c.Error, err)
	}
	return string(data)
}

func TestSaveConfigs(t *testing.T) {
	h := configHost(t)
	res, err, out := runJob(t, h.labs, ConfigSave, map[string]any{"lab": "srl-2", "nodes": []string{"x1", "srl1", "c1", "l1", "r9"}})
	got := saveResult(t, res, err)
	order := []string{}
	for _, n := range res.(ConfigsResult).Nodes {
		order = append(order, n.Name)
	}
	if strings.Join(order, " ") != "x1 srl1 c1 l1 r9" {
		t.Errorf("order %v", order)
	}
	if decoded(t, got["srl1"]) != srlConfig {
		t.Errorf("srl1 %q", decoded(t, got["srl1"]))
	}
	if decoded(t, got["c1"]) != c1Config {
		t.Errorf("c1 %q", decoded(t, got["c1"]))
	}
	// As containerlab's save did, the output of cRPD is also its config/juniper.conf.
	crpd := filepath.Join(h.dir, "srl-2", "clab-srl-2", "c1", "config", "juniper.conf")
	if data, err := os.ReadFile(crpd); err != nil || string(data) != c1Config {
		t.Errorf("juniper.conf %q %v", data, err)
	}
	if decoded(t, got["x1"]) != xrdConfig {
		t.Errorf("x1 %q", decoded(t, got["x1"]))
	}
	for name, want := range map[string]string{
		"l1": "Linux nodes have no configuration to extract",
		"r9": "lab srl-2 has no node r9",
	} {
		if got[name].Content != "" || !strings.Contains(got[name].Error, want) {
			t.Errorf("%s: %+v", name, got[name])
		}
	}
	// Only the nodes that extract and run go through containerlab's save; cRPD and XRd are
	// read with a command in the node.
	topo := filepath.Join(h.dir, "srl-2", "srl-2.clab.yml")
	if calls := h.clab.CallList(); len(calls) != 1 || calls[0] != "save "+topo+" [srl1]" {
		t.Errorf("calls %v", calls)
	}
	for _, call := range []string{"exec run x1-id bash -c . /pkg/bin/ztp_helper.sh && xrcmd 'show running-config'", "exec run as 0 c1-id cli show conf"} {
		if !slicesContains(h.docker.calls, call) {
			t.Errorf("no %q in docker calls %v", call, h.docker.calls)
		}
	}
	if !strings.Contains(out.text(), "3 saved, 2 failed") {
		t.Errorf("log:\n%s", out.text())
	}
}

func TestSaveConfigsLogins(t *testing.T) {
	// The login of the payload replaces the file's credentials, only for the nodes saved and
	// only when it has a username (login changed while the lab runs).
	h := configHost(t)
	_, err, _ := runJob(t, h.labs, ConfigSave, map[string]any{
		"lab":   "srl-2",
		"nodes": []string{"srl1", "c1", "l1"},
		"credentials": map[string]any{
			"srl1": map[string]any{"username": "admin", "password": "N3w!"},
			"c1":   map[string]any{"username": ""},
			"l1":   map[string]any{"username": "root", "password": "x"},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]clab.Login{"srl1": {Username: "admin", Password: "N3w!"}}
	if !reflect.DeepEqual(h.clab.Logins, want) {
		t.Errorf("logins %+v", h.clab.Logins)
	}

	// Without credentials the file's stay.
	h = configHost(t)
	if _, err, _ := runJob(t, h.labs, ConfigSave, map[string]any{"lab": "srl-2", "nodes": []string{"srl1"}}); err != nil {
		t.Fatal(err)
	}
	if h.clab.Logins != nil {
		t.Errorf("logins %+v", h.clab.Logins)
	}
}

func TestSaveConfigsNodeErrors(t *testing.T) {
	h := configHost(t)
	// srl1 paused, the command of c1 fails, x1 (no extraction) without a container.
	h.docker.containers[0].State = "exited"
	h.docker.execs["c1-id"] = docker.ExecResult{ExitCode: 1, Stderr: "error: the management daemon is not running"}
	h.docker.containers = h.docker.containers[:3] // x1 has no container
	got := saveResult(runJobResult(t, h, []string{"srl1", "c1", "x1"}))
	if !strings.Contains(got["srl1"].Error, "the node is exited") {
		t.Errorf("srl1 %+v", got["srl1"])
	}
	if !strings.Contains(got["c1"].Error, "exited with 1: error: the management daemon") {
		t.Errorf("c1 %+v", got["c1"])
	}
	// A failed read leaves the file of the earlier save.
	crpd := filepath.Join(h.dir, "srl-2", "clab-srl-2", "c1", "config", "juniper.conf")
	if data, _ := os.ReadFile(crpd); string(data) != "system { host-name old; }\n" {
		t.Errorf("juniper.conf %q", data)
	}
	if !strings.Contains(got["x1"].Error, "the node is missing") {
		t.Errorf("x1 %+v", got["x1"])
	}

	// XRd: the command fails, or prints only its banner.
	h = configHost(t)
	h.docker.execs["x1-id"] = docker.ExecResult{ExitCode: 1, Stderr: "xrcmd: not ready"}
	got = saveResult(runJobResult(t, h, []string{"x1"}))
	if !strings.Contains(got["x1"].Error, "exited with 1: xrcmd: not ready") {
		t.Errorf("x1 %+v", got["x1"])
	}
	h.docker.execs["x1-id"] = docker.ExecResult{Stdout: "!! Building configuration...\n"}
	got = saveResult(runJobResult(t, h, []string{"x1"}))
	if !strings.Contains(got["x1"].Error, "printed no configuration") {
		t.Errorf("x1 %+v", got["x1"])
	}

	// A save error of one node does not fail the others.
	h = configHost(t)
	h.clab.Saves["srl1"] = clab.Saved{Err: errors.New("exec failed: container not running")}
	got = saveResult(runJobResult(t, h, []string{"srl1", "c1"}))
	if decoded(t, got["c1"]) != c1Config || !strings.Contains(got["srl1"].Error, "containerlab could not save the configuration: exec failed") {
		t.Errorf("result %+v", got)
	}

	// A kind that is not in the table and reports no file.
	h = configHost(t)
	writeFile(t, filepath.Join(h.dir, "srl-2", "srl-2.clab.yml"), strings.Replace(srl2, "srl1: {kind: nokia_srlinux}", "srl1: {kind: sonic-vs}", 1))
	h.clab.Saves = nil
	got = saveResult(runJobResult(t, h, []string{"srl1"}))
	if !strings.Contains(got["srl1"].Error, "containerlab saved no configuration file for kind sonic-vs") {
		t.Errorf("srl1 %+v", got["srl1"])
	}
}

func runJobResult(t *testing.T, h *labHost, nodes []string) (*testing.T, any, error) {
	t.Helper()
	res, err, _ := runJob(t, h.labs, ConfigSave, map[string]any{"lab": "srl-2", "nodes": nodes})
	return t, res, err
}

// TestSaveConfigsPlantedFiles: the saved file is in the node folder, writable from inside the
// node. A link to a host file must not return that file as the configuration, and a FIFO must
// not hang the job (it holds the lab lock).
func TestSaveConfigsPlantedFiles(t *testing.T) {
	h := configHost(t)
	secret := filepath.Join(t.TempDir(), "shadow")
	writeFile(t, secret, "root:secret\n")
	labDir := filepath.Join(h.dir, "srl-2", "clab-srl-2")
	srl := filepath.Join(labDir, "srl1", "config", "config.json")
	if err := os.Remove(srl); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(secret, srl); err != nil {
		t.Fatal(err)
	}
	crpd := filepath.Join(labDir, "c1", "config", "juniper.conf")
	if err := os.Remove(crpd); err != nil {
		t.Fatal(err)
	}
	if err := syscall.Mkfifo(crpd, 0o644); err != nil {
		t.Skipf("no FIFO here: %v", err)
	}
	type outcome struct {
		res any
		err error
	}
	done := make(chan outcome, 1)
	go func() {
		res, err, _ := runJob(t, h.labs, ConfigSave, map[string]any{"lab": "srl-2", "nodes": []string{"srl1", "c1"}})
		done <- outcome{res, err}
	}()
	var o outcome
	select {
	case o = <-done:
	case <-time.After(5 * time.Second):
		if f, err := os.OpenFile(crpd, os.O_WRONLY, 0); err == nil {
			f.Close()
		}
		t.Fatal("config.save blocked on a FIFO")
	}
	got := saveResult(t, o.res, o.err)
	if got["srl1"].Content != "" || got["srl1"].Error == "" {
		t.Errorf("srl1: %+v", got["srl1"])
	}
	// cRPD is read with its command: the FIFO is replaced by the saved file.
	if decoded(t, got["c1"]) != c1Config {
		t.Errorf("c1: %+v", got["c1"])
	}
	if info, err := os.Lstat(crpd); err != nil || !info.Mode().IsRegular() {
		t.Errorf("juniper.conf %v %v", info, err)
	}
}

// TestSaveConfigsCRPDLinks: containerlab's save of cRPD wrote config/juniper.conf as root with
// os.WriteFile, through a link planted from the node. The daemon writes it itself: a link at
// the file is replaced, a link on the folder refuses the write; no host file changes.
func TestSaveConfigsCRPDLinks(t *testing.T) {
	h := configHost(t)
	hostDir := t.TempDir()
	keys := filepath.Join(hostDir, "authorized_keys")
	writeFile(t, keys, "ssh-ed25519 AAAA admin\n")
	nodeDir := filepath.Join(h.dir, "srl-2", "clab-srl-2", "c1")
	crpd := filepath.Join(nodeDir, "config", "juniper.conf")
	if err := os.Remove(crpd); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(keys, crpd); err != nil {
		t.Fatal(err)
	}
	got := saveResult(runJobResult(t, h, []string{"c1"}))
	if decoded(t, got["c1"]) != c1Config {
		t.Errorf("c1: %+v", got["c1"])
	}
	if info, err := os.Lstat(crpd); err != nil || !info.Mode().IsRegular() {
		t.Errorf("juniper.conf %v %v", info, err)
	}
	if data, _ := os.ReadFile(keys); string(data) != "ssh-ed25519 AAAA admin\n" {
		t.Errorf("host file written through the link: %q", data)
	}

	// The config folder itself replaced by a link to a host folder.
	if err := os.RemoveAll(filepath.Join(nodeDir, "config")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(hostDir, filepath.Join(nodeDir, "config")); err != nil {
		t.Fatal(err)
	}
	got = saveResult(runJobResult(t, h, []string{"c1"}))
	if got["c1"].Content != "" || !strings.Contains(got["c1"].Error, "config is a symbolic link") {
		t.Errorf("c1: %+v", got["c1"])
	}
	if _, err := os.Stat(filepath.Join(hostDir, "juniper.conf")); !os.IsNotExist(err) {
		t.Errorf("a file was written in the host folder: %v", err)
	}
}

func TestSaveConfigsJobErrors(t *testing.T) {
	h := configHost(t)
	for _, p := range []map[string]any{
		{"lab": "../srl-2", "nodes": []string{"srl1"}},
		{"lab": "srl-2", "nodes": []string{"srl1", "srl1"}},
		{"lab": "srl-2", "nodes": []string{""}},
		{"lab": "srl-2", "nodes": []string{"srl1"}, "extra": 1},
	} {
		if _, err, _ := runJob(t, h.labs, ConfigSave, p); !errors.Is(err, ErrInvalidPayload) {
			t.Errorf("%v: %v", p, err)
		}
	}
	if _, err, _ := runJob(t, h.labs, ConfigSave, map[string]any{"lab": "gone", "nodes": []string{"srl1"}}); !errors.Is(err, ErrLabNotFound) {
		t.Errorf("gone: %v", err)
	}
	h.clab.Errs["save"] = errors.New("topology cannot be loaded")
	_, err, _ := runJob(t, h.labs, ConfigSave, map[string]any{"lab": "srl-2", "nodes": []string{"srl1"}})
	if err == nil || !strings.Contains(err.Error(), "containerlab could not load lab srl-2") {
		t.Errorf("load: %v", err)
	}
	// Nothing to save: containerlab is not called, the job succeeds.
	h.clab.Errs = map[string]error{}
	res, err, _ := runJob(t, h.labs, ConfigSave, map[string]any{"lab": "srl-2", "nodes": []string{}})
	if err != nil || len(res.(ConfigsResult).Nodes) != 0 {
		t.Errorf("empty: %+v %v", res, err)
	}
	data, _ := json.Marshal(res)
	if string(data) != `{"nodes":[]}` {
		t.Errorf("empty result %s", data)
	}
}

// TestConfigsContract runs the config.save payload of tests/contract/configs.json on srl-2 and
// checks the recorded result.
func TestConfigsContract(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "contract", "configs.json"))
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
					Status string          `json:"status"`
					Result json.RawMessage `json:"result"`
				} `json:"body"`
			} `json:"request"`
		} `json:"steps"`
	}
	if err := json.Unmarshal(data, &s); err != nil {
		t.Fatal(err)
	}
	var payload, want json.RawMessage
	for _, step := range s.Steps {
		switch {
		case step.Server == "queue_job" && step.Type == ConfigSave:
			payload = step.Payload
		case step.Request != nil && strings.HasSuffix(step.Request.Path, "/result"):
			if step.Request.Body.Status != api.JobSucceeded {
				t.Fatalf("status %s", step.Request.Body.Status)
			}
			want = step.Request.Body.Result
		}
	}
	if payload == nil || want == nil {
		t.Fatal("no config.save job in configs.json")
	}
	h := configHost(t)
	d := NewDispatcher(nil, quiet())
	h.labs.Register(d)
	got, err := d.handlers[ConfigSave](context.Background(), api.Job{ID: 1, Type: ConfigSave, Payload: payload}, &testOutput{})
	if err != nil {
		t.Fatal(err)
	}
	gotJSON, _ := json.Marshal(got)
	if !jsonEqual(t, gotJSON, want) {
		t.Errorf("result\n  %s\nwant\n  %s", gotJSON, want)
	}
}

func slicesContains(list []string, want string) bool {
	for _, item := range list {
		if item == want {
			return true
		}
	}
	return false
}

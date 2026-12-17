package jobs

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

// logsHost is a deployed lab whose containers have a log.
func logsHost(t *testing.T) *labHost {
	t.Helper()
	h := newLabHost(t)
	if _, err, _ := runJob(t, h.labs, LabDeploy, deployPayloadFor(false, false)); err != nil {
		t.Fatal(err)
	}
	h.docker.logs = map[string]string{
		contractIDs["n1"]: "line 1\nlogin with token T0K3N-abcdef\nline 3\npassword=hunter2hunter2 ok\n",
	}
	return h
}

func TestContainerLogsTailMaskedAndBounded(t *testing.T) {
	h := logsHost(t)
	res, err, _ := runJob(t, h.labs, ContainerLogs, map[string]any{
		"lab": "linux-3", "node": "n1", "lines": 3, "mask": []string{"T0K3N-abcdef", "hunter2hunter2", "ab"},
	})
	if err != nil {
		t.Fatal(err)
	}
	r := res.(LogsResult)
	if strings.Contains(r.Text, "T0K3N") || strings.Contains(r.Text, "hunter2") {
		t.Fatalf("a secret is in the text:\n%s", r.Text)
	}
	if !strings.Contains(r.Text, "login with token ***") || !strings.Contains(r.Text, "password=*** ok") {
		t.Errorf("text %q", r.Text)
	}
	if strings.Contains(r.Text, "line 1") || r.Lines != 3 {
		t.Errorf("only the last 3 lines: %q (%d)", r.Text, r.Lines)
	}
	if !strings.Contains(r.Text, "ab") && strings.Contains(r.Text, "***b") {
		t.Errorf("a value shorter than %d characters is not masked: %q", minMaskLen, r.Text)
	}
}

func TestContainerLogsSizeLimit(t *testing.T) {
	h := logsHost(t)
	big := strings.Repeat(strings.Repeat("x", 99)+"\n", 990) // 99 KB in 990 lines
	h.docker.logs[contractIDs["n1"]] = big + "THE END\n"
	res, err, _ := runJob(t, h.labs, ContainerLogs, map[string]any{"lab": "linux-3", "node": "n1", "lines": 1000})
	if err != nil {
		t.Fatal(err)
	}
	r := res.(LogsResult)
	if !r.Truncated || len(r.Text) > maxLogBytes || !strings.HasSuffix(r.Text, "THE END\n") {
		t.Errorf("truncated=%v len=%d tail=%q: the end of the log is kept, at most %d bytes", r.Truncated, len(r.Text), r.Text[max(0, len(r.Text)-10):], maxLogBytes)
	}
}

func TestContainerLogsRefusals(t *testing.T) {
	h := logsHost(t)
	for name, payload := range map[string]map[string]any{
		"no node":  {"lab": "linux-3", "lines": 10},
		"no lines": {"lab": "linux-3", "node": "n1"},
		"too many": {"lab": "linux-3", "node": "n1", "lines": maxLogLines + 1},
		"no name":  {"node": "n1", "lines": 10},
		"no lab":   {"lab": "ghost", "node": "n1", "lines": 10},
	} {
		if _, err, _ := runJob(t, h.labs, ContainerLogs, payload); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	if _, err, _ := runJob(t, h.labs, ContainerLogs, map[string]any{"lab": "linux-3", "node": "n9", "lines": 5}); err == nil ||
		!strings.Contains(err.Error(), "no container") {
		t.Errorf("unknown node: %v", err)
	}
}

// volumeHost has a lab volume whose host folder is a temporary folder with a few files.
func volumeHost(t *testing.T) (*labHost, string) {
	t.Helper()
	h := newLabHost(t)
	folder := t.TempDir()
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	must(os.MkdirAll(filepath.Join(folder, "conf", "sub"), 0o755))
	must(os.WriteFile(filepath.Join(folder, "conf", "app.yml"), []byte("a: 1\n"), 0o644))
	must(os.WriteFile(filepath.Join(folder, "data.bin"), []byte{0, 1, 2, 255}, 0o644))
	secret := filepath.Join(t.TempDir(), "outside.txt")
	must(os.WriteFile(secret, []byte("OUTSIDE"), 0o644))
	must(os.Symlink(secret, filepath.Join(folder, "escape")))
	must(os.Symlink("/etc", filepath.Join(folder, "etc")))
	must(os.Symlink("conf/app.yml", filepath.Join(folder, "inside")))
	h.docker.volumes["netstudio-12-40"] = map[string]string{labelLab: "12", labelVolume: "40"}
	h.docker.mountpoints = map[string]string{"netstudio-12-40": folder}
	h.docker.volumes["other-volume"] = map[string]string{}
	h.docker.mountpoints["other-volume"] = folder
	return h, folder
}

func TestVolumeListFoldersFirst(t *testing.T) {
	h, _ := volumeHost(t)
	res, err, _ := runJob(t, h.labs, VolumeList, map[string]any{"volume": "netstudio-12-40", "path": "/"})
	if err != nil {
		t.Fatal(err)
	}
	l := res.(VolumeListing)
	var names []string
	for _, e := range l.Entries {
		names = append(names, e.Type+":"+e.Name)
	}
	if l.Path != "/" || names[0] != "dir:conf" {
		t.Errorf("listing %v", names)
	}
	if !strings.Contains(strings.Join(names, " "), "file:data.bin") {
		t.Errorf("listing %v", names)
	}
	res, err, _ = runJob(t, h.labs, VolumeList, map[string]any{"volume": "netstudio-12-40", "path": "/conf/"})
	if err != nil {
		t.Fatal(err)
	}
	if l := res.(VolumeListing); l.Path != "/conf" || len(l.Entries) != 2 || l.Entries[0].Name != "sub" {
		t.Errorf("conf: %+v", l)
	}
}

func TestVolumeReadFile(t *testing.T) {
	h, _ := volumeHost(t)
	res, err, _ := runJob(t, h.labs, VolumeRead, map[string]any{"volume": "netstudio-12-40", "path": "/data.bin"})
	if err != nil {
		t.Fatal(err)
	}
	f := res.(VolumeFile)
	data, _ := base64.StdEncoding.DecodeString(f.Content)
	if f.Size != 4 || len(data) != 4 || data[3] != 255 {
		t.Errorf("file %+v", f)
	}
	// A link that stays inside the volume is read.
	if res, err, _ = runJob(t, h.labs, VolumeRead, map[string]any{"volume": "netstudio-12-40", "path": "/inside"}); err != nil {
		t.Errorf("inside link: %v", err)
	} else if d, _ := base64.StdEncoding.DecodeString(res.(VolumeFile).Content); string(d) != "a: 1\n" {
		t.Errorf("inside link content %q", d)
	}
}

func TestVolumePathsStayInTheVolume(t *testing.T) {
	h, _ := volumeHost(t)
	for name, p := range map[string]string{
		"dot dot":        "/../etc/passwd",
		"dot dot inside": "/conf/../../x",
		"relative":       "conf/app.yml",
		"empty":          "",
		"nul":            "/conf/a\x00b",
		"link outside":   "/escape",
		"link to /etc":   "/etc/passwd",
		"link folder":    "/etc/",
	} {
		for _, job := range []string{VolumeRead, VolumeList} {
			res, err, _ := runJob(t, h.labs, job, map[string]any{"volume": "netstudio-12-40", "path": p})
			if err == nil {
				t.Errorf("%s (%s): accepted, result %+v", name, job, res)
			}
			if f, ok := res.(VolumeFile); ok && strings.Contains(f.Content, base64.StdEncoding.EncodeToString([]byte("OUTSIDE"))) {
				t.Errorf("%s: read a file outside the volume", name)
			}
		}
	}
}

func TestVolumeReadRefusals(t *testing.T) {
	h, folder := volumeHost(t)
	big := filepath.Join(folder, "big.bin")
	if err := os.WriteFile(big, make([]byte, maxReadBytes+1), 0o644); err != nil {
		t.Fatal(err)
	}
	for name, payload := range map[string]map[string]any{
		"too big":          {"volume": "netstudio-12-40", "path": "/big.bin"},
		"a folder":         {"volume": "netstudio-12-40", "path": "/conf"},
		"the root":         {"volume": "netstudio-12-40", "path": "/"},
		"missing":          {"volume": "netstudio-12-40", "path": "/nope"},
		"not a lab volume": {"volume": "other-volume", "path": "/data.bin"},
		"unknown volume":   {"volume": "netstudio-1-1", "path": "/data.bin"},
		"bad name":         {"volume": "../x", "path": "/data.bin"},
	} {
		if _, err, _ := runJob(t, h.labs, VolumeRead, payload); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	// A smaller limit than the default is honoured.
	if _, err, _ := runJob(t, h.labs, VolumeRead, map[string]any{"volume": "netstudio-12-40", "path": "/data.bin", "max_bytes": 2}); err == nil ||
		!strings.Contains(err.Error(), "is not read") {
		t.Errorf("max_bytes: %v", err)
	}
	if _, err, _ := runJob(t, h.labs, VolumeList, map[string]any{"volume": "netstudio-12-40", "path": "/data.bin"}); err == nil {
		t.Error("listing a file was accepted")
	}
	if _, err, _ := runJob(t, h.labs, VolumeRead, map[string]any{"volume": "netstudio-12-40", "path": "/../x"}); !errors.Is(err, ErrInvalidPayload) {
		t.Errorf("dot dot: %v", err)
	}
}

func TestVolumeListIsBounded(t *testing.T) {
	h, folder := volumeHost(t)
	dir := filepath.Join(folder, "many")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < maxEntries+20; i++ {
		if err := os.WriteFile(filepath.Join(dir, strings.Repeat("a", 3)+string(rune('a'+i%26))+strings.Repeat("b", i/26)), nil, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	res, err, _ := runJob(t, h.labs, VolumeList, map[string]any{"volume": "netstudio-12-40", "path": "/many"})
	if err != nil {
		t.Fatal(err)
	}
	if l := res.(VolumeListing); !l.Truncated || len(l.Entries) != maxEntries {
		t.Errorf("entries %d truncated %v", len(l.Entries), l.Truncated)
	}
}

// TestContractReadPayloadsDecode: the payloads of the read-only fixtures decode strictly.
func TestContractReadPayloadsDecode(t *testing.T) {
	for file, target := range map[string]func() any{
		"reads-logs.json":        func() any { return &logsPayload{} },
		"reads-volume-list.json": func() any { return &volumePayload{} },
		"reads-volume-read.json": func() any { return &volumePayload{} },
	} {
		data, err := os.ReadFile("../../../tests/contract/" + file)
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
			if step.Type != ContainerLogs && step.Type != VolumeList && step.Type != VolumeRead {
				continue
			}
			found = true
			decoder := json.NewDecoder(bytes.NewReader(step.Payload))
			decoder.DisallowUnknownFields()
			if err := decoder.Decode(target()); err != nil {
				t.Errorf("%s: %v", file, err)
			}
		}
		if !found {
			t.Errorf("%s: no step of a read job", file)
		}
	}
}

// withinSeconds runs read, which must not block on fifo: when it does, a writer opens the FIFO
// so the read ends, and the test fails.
func withinSeconds(t *testing.T, fifo string, read func() error) error {
	t.Helper()
	done := make(chan error, 1)
	go func() { done <- read() }()
	select {
	case err := <-done:
		return err
	case <-time.After(5 * time.Second):
		if f, err := os.OpenFile(fifo, os.O_WRONLY, 0); err == nil {
			f.Close()
		}
		t.Fatalf("reading %s blocked", fifo)
		return nil
	}
}

// TestVolumeReadFIFO: a volume is writable from inside the node; a FIFO planted there must be
// refused by volume.read and volume.list, not waited on for ever.
func TestVolumeReadFIFO(t *testing.T) {
	h, folder := volumeHost(t)
	fifo := filepath.Join(folder, "fifo")
	if err := syscall.Mkfifo(fifo, 0o644); err != nil {
		t.Skipf("no FIFO here: %v", err)
	}
	err := withinSeconds(t, fifo, func() error {
		_, err, _ := runJob(t, h.labs, VolumeRead, map[string]any{"volume": "netstudio-12-40", "path": "/fifo"})
		return err
	})
	if err == nil || !strings.Contains(err.Error(), "not a regular file") {
		t.Errorf("fifo: %v", err)
	}
	err = withinSeconds(t, fifo, func() error {
		_, err, _ := runJob(t, h.labs, VolumeList, map[string]any{"volume": "netstudio-12-40", "path": "/fifo"})
		return err
	})
	if err == nil {
		t.Error("listing a FIFO was accepted")
	}
}

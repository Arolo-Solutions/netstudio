package jobs

import (
	"archive/tar"
	"archive/zip"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
)

// fakeBuildFiles serves the recipe and vendor file of a build and receives its archive in
// chunks of chunkSize bytes. putErrs fail the first PUT calls.
type fakeBuildFiles struct {
	mu        sync.Mutex
	recipe    []byte
	vendor    []byte
	chunkSize int64
	received  []byte
	size      int64
	starts    int
	putErrs   []error
	puts      int
}

func (f *fakeBuildFiles) DownloadBuildFile(_ context.Context, _ int64, name string, offset int64, w io.Writer) (api.Download, error) {
	data := f.vendor
	if name == api.BuildRecipe {
		data = f.recipe
	}
	n, err := w.Write(data[offset:])
	return api.Download{Status: 200, Written: int64(n), Size: int64(len(data))}, err
}

func (f *fakeBuildFiles) state() api.UploadState {
	status := uploadReceiving
	if int64(len(f.received)) == f.size {
		status = uploadVerifying
	}
	return api.UploadState{ID: 1, SizeBytes: f.size, ReceivedBytes: int64(len(f.received)), ChunkSize: f.chunkSize, Status: status}
}

func (f *fakeBuildFiles) StartBuildUpload(_ context.Context, _ int64, size int64) (api.UploadState, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.starts++
	if f.size != size {
		f.size, f.received = size, nil
	}
	return f.state(), nil
}

func (f *fakeBuildFiles) PutBuildChunk(_ context.Context, _ int64, offset int64, chunk io.Reader, length int64) (api.UploadState, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.puts++
	if len(f.putErrs) > 0 {
		err := f.putErrs[0]
		f.putErrs = f.putErrs[1:]
		return api.UploadState{}, err
	}
	if offset != int64(len(f.received)) || length > f.chunkSize {
		return api.UploadState{}, &api.Error{Status: 409, Code: "offset_conflict", Message: "offset"}
	}
	data, _ := io.ReadAll(chunk)
	f.received = append(f.received, data...)
	return f.state(), nil
}

// recipeTar is a git archive of a vrnetlab repository with one recipe.
func recipeTar(t *testing.T, recipe string, extra ...tar.Header) []byte {
	t.Helper()
	var buf bytes.Buffer
	tw := tar.NewWriter(&buf)
	files := map[string]string{
		"makefile.include":            "docker-image:\n",
		recipe + "/Makefile":          "include ../../makefile.include\n",
		recipe + "/docker/Dockerfile": "FROM scratch\n",
		recipe + "/docker/launch.py":  "print('hi')\n",
		"common/vrnetlab.py":          "# common\n",
		"vrnetlab-base.dockerfile":    "FROM debian\n",
		"build-base-image.sh":         "#!/bin/sh\n",
		"README.md":                   "vrnetlab\n",
	}
	_ = tw.WriteHeader(&tar.Header{Typeflag: tar.TypeXGlobalHeader, Name: "pax_global_header", PAXRecords: map[string]string{"comment": "abc"}})
	for name, content := range files {
		if err := tw.WriteHeader(&tar.Header{Name: name, Mode: 0o644, Size: int64(len(content)), Typeflag: tar.TypeReg}); err != nil {
			t.Fatal(err)
		}
		_, _ = tw.Write([]byte(content))
	}
	for _, h := range extra {
		h := h
		if err := tw.WriteHeader(&h); err != nil {
			t.Fatal(err)
		}
	}
	_ = tw.Close()
	return buf.Bytes()
}

func vendorZip(t *testing.T, members map[string]string) []byte {
	t.Helper()
	var buf bytes.Buffer
	zw := zip.NewWriter(&buf)
	for name, content := range members {
		w, _ := zw.Create(name)
		_, _ = w.Write([]byte(content))
	}
	_ = zw.Close()
	return buf.Bytes()
}

func sum(data []byte) string {
	s := sha256.Sum256(data)
	return hex.EncodeToString(s[:])
}

type buildEnv struct {
	builds *Builds
	docker *docker.Fake
	files  *fakeBuildFiles
	out    *testOutput
	made   []string // files the fake make saw in the recipe folder
	makeFn func(dir string, line func(string)) error
}

func newBuildEnv(t *testing.T, recipe []byte, vendor []byte) *buildEnv {
	t.Helper()
	env := &buildEnv{
		docker: &docker.Fake{},
		files:  &fakeBuildFiles{recipe: recipe, vendor: vendor, chunkSize: 100},
		out:    &testOutput{},
	}
	b := NewBuilds(env.docker, env.files, filepath.Join(t.TempDir(), "builds"))
	b.Space = func(string) (Space, error) { return Space{Free: 1 << 40}, nil }
	b.LookPath = func(file string) (string, error) { return "/usr/bin/" + file, nil }
	b.KVMPath = filepath.Join(t.TempDir(), "kvm-missing")
	b.Sleep = func(context.Context, time.Duration) error { return nil }
	b.Run = func(_ context.Context, dir string, _ []string, name string, args []string, line func(string)) error {
		entries, _ := os.ReadDir(dir)
		for _, e := range entries {
			env.made = append(env.made, e.Name())
		}
		if env.makeFn != nil {
			return env.makeFn(dir, line)
		}
		line("docker build -t vrnetlab/fortinet_fortigate:7.6.7 .")
		env.docker.Add(docker.Image{ID: "sha256:" + strings.Repeat("ab", 32), RepoTags: []string{"vrnetlab/fortinet_fortigate:7.6.7"}, Layers: []string{"sha256:" + strings.Repeat("01", 32)}})
		return nil
	}
	env.builds = b
	return env
}

func fortigatePayload(vendor []byte) BuildPayload {
	return BuildPayload{
		BuildID: 12,
		Recipe:  BuildRecipe{URL: "http://ns/daemon/v1/builds/12/recipe", Commit: strings.Repeat("c", 40), Path: "fortinet/fortigate"},
		VendorFile: BuildVendorFile{
			URL: "http://ns/daemon/v1/builds/12/vendor-file", Name: "FGT_VM64_KVM-v7.6.7.zip",
			SizeBytes: int64(len(vendor)), SHA256: sum(vendor), DiskPattern: "*.qcow2", DiskName: "fortios-v7.6.7.qcow2",
		},
		MakeTarget:      "docker-image",
		ImageGlob:       "vrnetlab/*:*",
		Version:         "7.6.7",
		BuiltReference:  "vrnetlab/fortinet_fortigate:7.6.7",
		TargetReference: "vrnetlab/fortinet_fortigate:7.6.7",
		TimeoutSeconds:  60,
		MinFreeBytes:    int64(len(vendor)) * 3,
	}
}

func runBuild(t *testing.T, env *buildEnv, p BuildPayload) (*BuildResult, error) {
	t.Helper()
	payload, _ := json.Marshal(p)
	result, err := env.builds.Build(context.Background(), api.Job{ID: 5, Type: ImageBuild, Payload: payload}, env.out)
	if result == nil {
		return nil, err
	}
	return result.(*BuildResult), err
}

func TestBuildFortigateZip(t *testing.T) {
	vendor := vendorZip(t, map[string]string{"fortios.qcow2": strings.Repeat("q", 50), "readme.txt": "x"})
	env := newBuildEnv(t, recipeTar(t, "fortinet/fortigate"), vendor)
	result, err := runBuild(t, env, fortigatePayload(vendor))
	if err != nil {
		t.Fatalf("build: %v\n%s", err, env.out.text())
	}
	if !strings.Contains(strings.Join(env.made, " "), "fortios-v7.6.7.qcow2") {
		t.Errorf("make saw %v, want fortios-v7.6.7.qcow2 in the recipe folder", env.made)
	}
	if result.Reference != "vrnetlab/fortinet_fortigate:7.6.7" || !strings.HasPrefix(result.ImageID, "sha256:") || result.KeptOnHost {
		t.Errorf("result %+v", result)
	}
	if int64(len(env.files.received)) != result.ArchiveBytes || env.files.puts < 2 {
		t.Errorf("received %d bytes in %d chunks, archive %d", len(env.files.received), env.files.puts, result.ArchiveBytes)
	}
	images, err := docker.ReadArchive(bytes.NewReader(env.files.received))
	if err != nil || len(images) != 1 || images[0].RepoTags[0] != "vrnetlab/fortinet_fortigate:7.6.7" || images[0].ID != result.ImageID {
		t.Errorf("archive sent: %+v %v", images, err)
	}
	if _, err := env.docker.InspectImage(context.Background(), "vrnetlab/fortinet_fortigate:7.6.7"); !docker.IsNotFound(err) {
		t.Errorf("the image stayed on the host: %v", err)
	}
	if _, err := os.Stat(filepath.Join(env.builds.Dir, "12")); !os.IsNotExist(err) {
		t.Errorf("the build folder stayed: %v", err)
	}
	if !strings.Contains(env.out.text(), "vendor: fortios.qcow2 extracted from FGT_VM64_KVM-v7.6.7.zip as fortios-v7.6.7.qcow2") {
		t.Errorf("log:\n%s", env.out.text())
	}
}

func TestBuildKeepOnHostAndRetag(t *testing.T) {
	vendor := []byte(strings.Repeat("p", 120))
	env := newBuildEnv(t, recipeTar(t, "paloalto/pan"), vendor)
	env.makeFn = func(_ string, line func(string)) error {
		// The fork names the image otherwise than NetStudio expects.
		env.docker.Add(docker.Image{ID: "sha256:" + strings.Repeat("cd", 32), RepoTags: []string{"vrnetlab/vr-pan:11.1.4-001", "vrnetlab-base:latest"}})
		return nil
	}
	p := fortigatePayload(vendor)
	p.Recipe.Path = "paloalto/pan"
	p.VendorFile.Name = "PA-VM-KVM-11.1.4.qcow2"
	p.VendorFile.DiskName = "PA-VM-KVM-11.1.4-001.qcow2"
	p.Version = "11.1.4-001"
	p.BuiltReference = "vrnetlab/paloalto_pa-vm:11.1.4-001"
	p.TargetReference = "registry.example.com/netos/paloalto_pa-vm:11.1.4-001"
	p.KeepOnHost = true
	result, err := runBuild(t, env, p)
	if err != nil {
		t.Fatalf("build: %v\n%s", err, env.out.text())
	}
	if result.BuiltReference != "vrnetlab/vr-pan:11.1.4-001" || !result.KeptOnHost {
		t.Errorf("result %+v", result)
	}
	if !strings.Contains(strings.Join(env.made, " "), "PA-VM-KVM-11.1.4-001.qcow2") {
		t.Errorf("make saw %v", env.made)
	}
	if _, err := env.docker.InspectImage(context.Background(), p.TargetReference); err != nil {
		t.Errorf("the image is not kept on the host: %v", err)
	}
}

func TestBuildRefusals(t *testing.T) {
	vendor := []byte(strings.Repeat("v", 30))
	cases := []struct {
		name   string
		change func(*buildEnv, *BuildPayload)
		want   string
	}{
		{"no make", func(e *buildEnv, _ *BuildPayload) {
			e.builds.LookPath = func(f string) (string, error) {
				if f == "make" {
					return "", errors.New("not found")
				}
				return f, nil
			}
		}, "make is not installed on the build host"},
		{"no kvm", func(_ *buildEnv, p *BuildPayload) { p.KVMRequired = true }, "boots the VM during make"},
		{"disk", func(e *buildEnv, _ *BuildPayload) {
			e.builds.Space = func(string) (Space, error) { return Space{Free: 10}, nil }
		}, "not enough free disk on the host"},
		{"hash", func(_ *buildEnv, p *BuildPayload) { p.VendorFile.SHA256 = strings.Repeat("0", 64) }, "has the SHA-256"},
		{"make fails", func(e *buildEnv, _ *BuildPayload) {
			e.makeFn = func(_ string, line func(string)) error {
				line("ERROR: no qcow2 found")
				return errors.New("exit status 2")
			}
		}, "make docker-image failed (exit status 2): ERROR: no qcow2 found"},
		{"no image", func(e *buildEnv, _ *BuildPayload) {
			e.makeFn = func(string, func(string)) error {
				// A tag another job adds meanwhile is not the image of the build.
				e.docker.Add(docker.Image{ID: "sha256:" + strings.Repeat("ee", 32), RepoTags: []string{"nginx:7.6.7"}})
				return nil
			}
		}, "no image matching vrnetlab/*:* for version 7.6.7"},
		{"unsafe disk name", func(_ *buildEnv, p *BuildPayload) {
			p.VendorFile.Name = "n9kv$(id>x).qcow2"
		}, "not a file name"},
		{"docker root full", func(e *buildEnv, _ *BuildPayload) {
			e.docker.DataRoot = "/var/lib/docker"
			e.builds.Space = func(folder string) (Space, error) {
				if folder == "/var/lib/docker" {
					return Space{Free: 10}, nil
				}
				return Space{Free: 1 << 40}, nil
			}
		}, "in /var/lib/docker"},
		{"bad payload", func(_ *buildEnv, p *BuildPayload) { p.Recipe.Path = "../etc" }, "not a <vendor>/<platform> folder"},
		{"upload refused", func(e *buildEnv, _ *BuildPayload) {
			e.files.putErrs = []error{&api.Error{Status: 400, Code: "bad_request", Message: "too large"}}
		}, "NetStudio refused the archive"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			env := newBuildEnv(t, recipeTar(t, "fortinet/fortigate"), vendor)
			p := fortigatePayload(vendor)
			p.VendorFile.Name = "fortios.qcow2"
			c.change(env, &p)
			_, err := runBuild(t, env, p)
			if err == nil || !strings.Contains(err.Error(), c.want) {
				t.Fatalf("error %v, want %q", err, c.want)
			}
		})
	}
}

// A recipe folder is <vendor>/<platform> or a folder at the top (ubuntu); nothing that leaves
// the repository or reaches the shell of the Makefile.
func TestSafeRecipePath(t *testing.T) {
	for _, path := range []string{"fortinet/fortigate", "ubuntu"} {
		if !safeRecipePath(path) {
			t.Errorf("%q refused", path)
		}
	}
	for _, path := range []string{"", ".", "..", "../etc", "a/b/c", "/ubuntu", "ubuntu/", "x y", "-x", "a/$(id)"} {
		if safeRecipePath(path) {
			t.Errorf("%q accepted", path)
		}
	}
}

func TestBuildUploadResumes(t *testing.T) {
	vendor := []byte(strings.Repeat("v", 30))
	env := newBuildEnv(t, recipeTar(t, "fortinet/fortigate"), vendor)
	env.files.putErrs = []error{errors.New("connection reset"), &api.Error{Status: 409, Code: "offset_conflict"}}
	p := fortigatePayload(vendor)
	p.VendorFile.Name = "fortios.qcow2"
	result, err := runBuild(t, env, p)
	if err != nil {
		t.Fatalf("build: %v\n%s", err, env.out.text())
	}
	if int64(len(env.files.received)) != result.ArchiveBytes || env.files.starts < 3 {
		t.Errorf("received %d of %d, %d starts", len(env.files.received), result.ArchiveBytes, env.files.starts)
	}
}

func TestExtractTarRefusesEscapes(t *testing.T) {
	for _, h := range []tar.Header{
		{Name: "../evil", Typeflag: tar.TypeReg},
		{Name: "a/link", Typeflag: tar.TypeSymlink, Linkname: "../../etc/passwd"},
		{Name: "a/abs", Typeflag: tar.TypeSymlink, Linkname: "/etc/passwd"},
		{Name: "dev", Typeflag: tar.TypeChar},
	} {
		archive := filepath.Join(t.TempDir(), "r.tar")
		_ = os.WriteFile(archive, recipeTar(t, "a/b", h), 0o600)
		if err := extractTar(archive, filepath.Join(t.TempDir(), "src")); err == nil {
			t.Errorf("%s extracted", h.Name)
		}
	}
	// A chain of links that each look inside: refused at the first link.
	archive := filepath.Join(t.TempDir(), "r.tar")
	chain := []tar.Header{
		{Name: "a/l1", Typeflag: tar.TypeSymlink, Linkname: "."},
		{Name: "a/l1/l2", Typeflag: tar.TypeSymlink, Linkname: ".."},
		{Name: "a/l1/l2/evil", Typeflag: tar.TypeReg},
	}
	_ = os.WriteFile(archive, recipeTar(t, "cisco/n9kv", chain...), 0o600)
	root := filepath.Join(t.TempDir(), "src")
	if err := extractTar(archive, root); err == nil || !strings.Contains(err.Error(), "links are refused") {
		t.Errorf("chained links: %v", err)
	}
	if _, err := os.Lstat(filepath.Join(filepath.Dir(root), "evil")); err == nil {
		t.Errorf("a file was written out of the recipe")
	}
}

func TestExtractDiskLimits(t *testing.T) {
	dir := t.TempDir()
	zipPath := filepath.Join(dir, "v.zip")
	_ = os.WriteFile(zipPath, vendorZip(t, map[string]string{"fortios.qcow2": strings.Repeat("q", 5000)}), 0o600)
	keep := func(base string) string { return base }
	if _, err := extractDisk(zipPath, "*.qcow2", keep, t.TempDir(), 1000); err == nil || !strings.Contains(err.Error(), "limit") {
		t.Errorf("zip bomb: %v", err)
	}
	if _, err := extractDisk(zipPath, "*.qcow2", func(string) string { return "a$(id).qcow2" }, t.TempDir(), 0); err == nil {
		t.Errorf("unsafe name extracted")
	}
	target := t.TempDir()
	_ = os.Symlink("/etc/passwd", filepath.Join(target, "fortios.qcow2"))
	if _, err := extractDisk(zipPath, "*.qcow2", keep, target, 0); err == nil {
		t.Errorf("wrote through a link")
	}
}

func TestBuildIdenticalRebuildAndCleanup(t *testing.T) {
	vendor := []byte(strings.Repeat("v", 30))
	env := newBuildEnv(t, recipeTar(t, "fortinet/fortigate"), vendor)
	same := docker.Image{ID: "sha256:" + strings.Repeat("ab", 32), RepoTags: []string{"vrnetlab/fortinet_fortigate:7.6.7"}}
	env.docker.Add(same)
	env.docker.Add(docker.Image{ID: "sha256:" + strings.Repeat("0a", 32), RepoTags: []string{"alpine:3"}})
	env.docker.AddContainer(docker.Container{ID: "lab-node", ImageID: "sha256:" + strings.Repeat("0a", 32)})
	env.makeFn = func(string, func(string)) error {
		env.docker.Add(docker.Image{ID: "sha256:" + strings.Repeat("c0", 32), RepoTags: []string{"vrnetlab/fortinet_fortigate:install"}})
		env.docker.AddContainer(docker.Container{ID: "install", Name: "install", ImageID: "sha256:" + strings.Repeat("c0", 32)})
		env.docker.AddContainer(docker.Container{ID: "lab-new", ImageID: "sha256:" + strings.Repeat("c0", 32), Labels: map[string]string{"containerlab": "x"}})
		return nil
	}
	p := fortigatePayload(vendor)
	p.VendorFile.Name = "fortios.qcow2"
	if _, err := runBuild(t, env, p); err != nil {
		t.Fatalf("identical rebuild: %v\n%s", err, env.out.text())
	}
	ctx := context.Background()
	if _, err := env.docker.InspectImage(ctx, "vrnetlab/fortinet_fortigate:7.6.7"); err != nil {
		t.Errorf("the image the host had before was removed: %v", err)
	}
	if _, err := env.docker.InspectImage(ctx, "vrnetlab/fortinet_fortigate:install"); !docker.IsNotFound(err) {
		t.Errorf("the tag the build added stayed: %v", err)
	}
	list, _ := env.docker.ContainerList(ctx, nil)
	var ids []string
	for _, c := range list {
		ids = append(ids, c.ID)
	}
	if !reflect.DeepEqual(ids, []string{"lab-node", "lab-new"}) {
		t.Errorf("containers left %v, want the lab ones only", ids)
	}
}

func TestBuildOneAtATime(t *testing.T) {
	vendor := []byte(strings.Repeat("v", 30))
	env := newBuildEnv(t, recipeTar(t, "fortinet/fortigate"), vendor)
	env.builds.mu.Lock()
	defer env.builds.mu.Unlock()
	p := fortigatePayload(vendor)
	p.VendorFile.Name = "fortios.qcow2"
	if _, err := runBuild(t, env, p); err == nil || !strings.Contains(err.Error(), "already running on this host") {
		t.Errorf("second build: %v", err)
	}
}

// lostAnswerFiles loses the answer to the last chunk: NetStudio has the whole archive.
type lostAnswerFiles struct{ *fakeBuildFiles }

func (f lostAnswerFiles) PutBuildChunk(ctx context.Context, id int64, offset int64, chunk io.Reader, length int64) (api.UploadState, error) {
	state, err := f.fakeBuildFiles.PutBuildChunk(ctx, id, offset, chunk, length)
	if err == nil && state.Status == uploadVerifying {
		return api.UploadState{}, errors.New("connection reset by peer")
	}
	return state, err
}

func TestBuildLostAnswerToTheLastChunk(t *testing.T) {
	vendor := []byte(strings.Repeat("v", 30))
	env := newBuildEnv(t, recipeTar(t, "fortinet/fortigate"), vendor)
	env.builds.Files = lostAnswerFiles{env.files}
	p := fortigatePayload(vendor)
	p.VendorFile.Name = "fortios.qcow2"
	result, err := runBuild(t, env, p)
	if err != nil {
		t.Fatalf("build: %v\n%s", err, env.out.text())
	}
	if int64(len(env.files.received)) != result.ArchiveBytes {
		t.Errorf("received %d of %d: the archive was sent again", len(env.files.received), result.ArchiveBytes)
	}
}

func TestRunCommandLines(t *testing.T) {
	var lines []string
	err := RunCommand(context.Background(), t.TempDir(), os.Environ(), "sh", []string{"-c", "echo one; printf 'two\\rthree\\n' >&2; exit 3"}, func(l string) {
		lines = append(lines, l)
	})
	if err == nil || !reflect.DeepEqual(lines, []string{"one", "two", "three"}) {
		t.Errorf("lines %q, error %v", lines, err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	start := time.Now()
	_ = RunCommand(ctx, t.TempDir(), os.Environ(), "sh", []string{"-c", "sleep 30 & sleep 30"}, func(string) {})
	if time.Since(start) > 15*time.Second {
		t.Errorf("the process group was not killed")
	}
}

// TestRunCommandLongLine: a line over the limit (a progress bar without a newline, a dump) is
// cut and the lines after it still come; the scanner used to stop there and silence the rest
// of the build log.
func TestRunCommandLongLine(t *testing.T) {
	var lines []string
	script := "echo before; head -c 2097152 /dev/zero | tr '\\0' x; echo; echo after"
	err := RunCommand(context.Background(), t.TempDir(), os.Environ(), "sh", []string{"-c", script}, func(l string) {
		lines = append(lines, l)
	})
	if err != nil || len(lines) != 3 || lines[0] != "before" || lines[2] != "after" {
		t.Fatalf("%d lines, error %v", len(lines), err)
	}
	if want := strings.Repeat("x", maxCommandLine) + lineCut; lines[1] != want {
		t.Errorf("long line of %d bytes, ends %q", len(lines[1]), lines[1][max(len(lines[1])-30, 0):])
	}
}

// TestBuildContract decodes the image.build payload and result of tests/contract/build.json
// into the daemon types, unknown keys refused, and encodes them back the same.
func TestBuildContract(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "contract", "build.json"))
	if err != nil {
		t.Fatal(err)
	}
	var scenario struct {
		Steps []struct {
			Request *struct {
				Path string          `json:"path"`
				Body json.RawMessage `json:"body"`
			} `json:"request"`
			Response *struct {
				Body struct {
					Type    string          `json:"type"`
					Payload json.RawMessage `json:"payload"`
				} `json:"body"`
			} `json:"response"`
		} `json:"steps"`
	}
	if err := json.Unmarshal(data, &scenario); err != nil {
		t.Fatal(err)
	}
	strict := func(raw json.RawMessage, into any) {
		t.Helper()
		dec := json.NewDecoder(bytes.NewReader(raw))
		dec.DisallowUnknownFields()
		if err := dec.Decode(into); err != nil {
			t.Fatalf("%s into %T: %v", raw, into, err)
		}
		again, _ := json.Marshal(into)
		var a, b any
		_ = json.Unmarshal(raw, &a)
		_ = json.Unmarshal(again, &b)
		if !reflect.DeepEqual(a, b) {
			t.Errorf("%T encodes\n  %s\nthe contract has\n  %s", into, again, raw)
		}
	}
	payloads, results := 0, 0
	for _, step := range scenario.Steps {
		if step.Response != nil && step.Response.Body.Type == ImageBuild && len(step.Response.Body.Payload) > 0 {
			var p BuildPayload
			strict(step.Response.Body.Payload, &p)
			if _, err := readBuild(step.Response.Body.Payload); err != nil {
				t.Errorf("payload refused: %v", err)
			}
			payloads++
		}
		if step.Request != nil && strings.HasSuffix(step.Request.Path, "/result") {
			var body struct {
				Result json.RawMessage `json:"result"`
			}
			if err := json.Unmarshal(step.Request.Body, &body); err != nil {
				t.Fatal(err)
			}
			var r BuildResult
			strict(body.Result, &r)
			results++
		}
	}
	if payloads == 0 || results == 0 {
		t.Fatalf("%d payloads and %d results in build.json", payloads, results)
	}
}

package jobs

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
)

// fakeDisk is a host like clab-multivendor: one router image under two
// names (two ids, the same layers) used by a running node, an unused image, a library image,
// a stopped container of no lab, a stopped node of an unmanaged lab, and build cache.
type fakeDisk struct {
	df       docker.DiskUsage
	layers   map[string][]string
	removed  []string
	gone     map[string]bool
	inUse    map[string]bool
	rmErr    map[string]error
	ctrGone  []string
	prunedBC bool
	dfErr    error
}

func newFakeDisk() *fakeDisk {
	return &fakeDisk{
		df: docker.DiskUsage{
			Images: []docker.DiskImage{
				{ID: "sha256:ceos-a", RepoTags: []string{"vrnetlab/ceos:4.35"}, Size: 2000},
				{ID: "sha256:ceos-b", RepoTags: []string{"registry.arolo-solutions.com/netos/ceos:4.35"}, Size: 2000},
				{ID: "sha256:alpine", RepoTags: []string{"alpine:latest"}, Size: 13},
				{ID: "sha256:lib", RepoTags: []string{"ghcr.io/nokia/srlinux:25.7.1"}, Size: 900},
				{ID: "sha256:dangling", RepoTags: []string{"<none>:<none>"}, Size: 5},
				{ID: "sha256:old", RepoTags: []string{"busybox:1"}, Size: 4},
			},
			Containers: []docker.DiskContainer{
				{ID: "c1", Names: []string{"/clab-mv-r1"}, Image: "registry.arolo-solutions.com/netos/ceos:4.35",
					ImageID: "sha256:ceos-b", State: "running", Labels: map[string]string{"containerlab": "mv"}, SizeRw: 100},
				{ID: "c2", Names: []string{"/scratch"}, Image: "busybox:1", ImageID: "sha256:old", State: "exited", SizeRw: 7},
				{ID: "c3", Names: []string{"/clab-fw-r2"}, Image: "alpine:3", ImageID: "sha256:other", State: "exited",
					Labels: map[string]string{"containerlab": "fw"}, SizeRw: 9},
				{ID: "c4", Names: []string{"/ns-tool"}, Image: "x", State: "exited", Labels: map[string]string{"netstudio.probe": "x"}},
			},
			BuildCache: []docker.BuildCacheEntry{{ID: "b1", Size: 600}, {ID: "b2", Size: 400, InUse: true}},
		},
		layers: map[string][]string{
			"sha256:ceos-a": {"l1", "l2"}, "sha256:ceos-b": {"l1", "l2"}, "sha256:alpine": {"l3"},
			"sha256:lib": {"l4"}, "sha256:old": {"l5"},
		},
		gone: map[string]bool{}, inUse: map[string]bool{}, rmErr: map[string]error{},
	}
}

func (f *fakeDisk) DiskUsage(context.Context) (docker.DiskUsage, error) { return f.df, f.dfErr }

func (f *fakeDisk) InspectImage(_ context.Context, name string) (docker.Image, error) {
	if f.gone[name] {
		return docker.Image{}, &docker.Error{Status: http.StatusNotFound}
	}
	return docker.Image{ID: name, Layers: f.layers[name]}, nil
}

func (f *fakeDisk) RemoveImage(_ context.Context, ref string) error {
	if err := f.rmErr[ref]; err != nil {
		return err
	}
	if f.inUse[ref] {
		return &docker.Error{Status: http.StatusConflict, Message: "image is being used by a container"}
	}
	f.removed = append(f.removed, ref)
	for _, image := range f.df.Images {
		if slices.Contains(image.RepoTags, ref) || image.ID == ref {
			f.gone[image.ID] = true
		}
	}
	return nil
}

func (f *fakeDisk) ContainerRemove(_ context.Context, id string) error {
	f.ctrGone = append(f.ctrGone, id)
	return nil
}

func (f *fakeDisk) BuildCachePrune(context.Context) (int64, error) {
	f.prunedBC = true
	return 600, nil
}

func TestDiskUsageGroupsImagesAndCountsUsers(t *testing.T) {
	disk := newFakeDisk()
	got, err := NewPrune(disk).Usage(context.Background(), api.Job{}, &testOutput{})
	if err != nil {
		t.Fatal(err)
	}
	result := got.(DiskUsageResult)
	if len(result.Images) != 5 {
		t.Fatalf("%d image groups, want 5 (two names of cEOS are one image): %+v", len(result.Images), result.Images)
	}
	ceos := result.Images[0]
	if len(ceos.IDs) != 2 || len(ceos.References) != 2 || ceos.SizeBytes != 2000 || !ceos.Running ||
		!slices.Equal(ceos.Containers, []string{"clab-mv-r1"}) {
		t.Errorf("cEOS %+v: one image, counted once, used by the running node", ceos)
	}
	for _, group := range result.Images {
		if slices.Contains(group.IDs, "sha256:alpine") && len(group.Containers) != 0 {
			t.Errorf("alpine used by %v", group.Containers)
		}
		if slices.Contains(group.IDs, "sha256:dangling") && len(group.References) != 0 {
			t.Errorf("dangling references %v", group.References)
		}
	}
	prunable := map[string]bool{}
	for _, c := range result.Containers {
		prunable[c.Name] = c.Prunable
	}
	if !prunable["scratch"] || prunable["clab-fw-r2"] || prunable["clab-mv-r1"] || prunable["ns-tool"] {
		t.Errorf("prunable %v: only the stopped container of no lab, without NetStudio label", prunable)
	}
	if result.BuildCache != (BuildCacheSize{Entries: 2, SizeBytes: 1000, ReclaimableBytes: 600}) {
		t.Errorf("build cache %+v", result.BuildCache)
	}
}

func prune(t *testing.T, disk *fakeDisk, payload PrunePayload) PruneResult {
	t.Helper()
	data, _ := json.Marshal(payload)
	got, err := NewPrune(disk).Prune(context.Background(), api.Job{Type: HostPrune, Payload: data}, &testOutput{})
	if err != nil {
		t.Fatal(err)
	}
	return got.(PruneResult)
}

func TestPruneUnusedImagesKeepsUsedAndLibrary(t *testing.T) {
	disk := newFakeDisk()
	result := prune(t, disk, PrunePayload{UnusedImages: true, KeepImageIDs: []string{"sha256:lib"}})
	slices.Sort(disk.removed)
	if !slices.Equal(disk.removed, []string{"alpine:latest", "sha256:dangling"}) {
		t.Errorf("removed %v: only the images no container uses and NetStudio does not keep", disk.removed)
	}
	if result.ReclaimedBytes != 18 || len(result.Images) != 2 || disk.prunedBC || len(disk.ctrGone) != 0 {
		t.Errorf("result %+v, build cache %v, containers %v", result, disk.prunedBC, disk.ctrGone)
	}
}

func TestPruneEverythingChosen(t *testing.T) {
	disk := newFakeDisk()
	result := prune(t, disk, PrunePayload{
		BuildCache: true, StoppedContainers: true, RemoveImageIDs: []string{"sha256:lib"},
	})
	if !slices.Equal(disk.ctrGone, []string{"c2"}) {
		t.Errorf("containers removed %v: the stopped one of no lab only", disk.ctrGone)
	}
	// busybox was used by the stopped container when the prune started: it stays.
	if !slices.Equal(disk.removed, []string{"ghcr.io/nokia/srlinux:25.7.1"}) {
		t.Errorf("removed %v: the library image chosen, not the unused ones (not chosen)", disk.removed)
	}
	if !disk.prunedBC || result.BuildCacheReclaimed != 600 || result.ReclaimedBytes != 600+7+900 {
		t.Errorf("result %+v", result)
	}
}

func TestPruneImageInUseOrFailing(t *testing.T) {
	disk := newFakeDisk()
	disk.inUse["alpine:latest"] = true
	disk.rmErr["sha256:dangling"] = errors.New("Docker does not answer")
	result := prune(t, disk, PrunePayload{UnusedImages: true})
	status := map[string]string{}
	for _, item := range result.Images {
		status[item.IDs[0]] = item.Status
	}
	if status["sha256:alpine"] != "in_use" || status["sha256:dangling"] != "error" || status["sha256:lib"] != "removed" {
		t.Errorf("statuses %v", status)
	}
}

func TestPruneDockerDown(t *testing.T) {
	disk := newFakeDisk()
	disk.dfErr = errors.New("Docker does not answer")
	data, _ := json.Marshal(PrunePayload{BuildCache: true})
	if _, err := NewPrune(disk).Prune(context.Background(), api.Job{Payload: data}, &testOutput{}); err == nil {
		t.Fatal("no error when Docker does not answer")
	}
	if disk.prunedBC {
		t.Error("nothing is pruned without the disk usage")
	}
}

// TestPruneContract checks that the results recorded in tests/contract/prune.json are what
// the handlers send: each decodes into the result type with no unknown key and encodes back
// the same, and the payload of host.prune into PrunePayload.
func TestPruneContract(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "contract", "prune.json"))
	if err != nil {
		t.Fatal(err)
	}
	var scenario struct {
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
	jobType, results := "", 0
	for _, step := range scenario.Steps {
		if step.Server == "queue_job" {
			jobType = step.Type
			if jobType == HostPrune {
				strict(step.Payload, &PrunePayload{})
			}
			continue
		}
		if step.Request == nil || !strings.HasSuffix(step.Request.Path, "/result") {
			continue
		}
		switch jobType {
		case HostDiskUsage:
			strict(step.Request.Body.Result, &DiskUsageResult{})
		case HostPrune:
			strict(step.Request.Body.Result, &PruneResult{})
		}
		results++
	}
	if results != 2 {
		t.Errorf("%d results checked, want the two jobs", results)
	}
}

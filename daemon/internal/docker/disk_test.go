package docker

import (
	"context"
	"testing"
)

func TestDiskUsageAndPrunes(t *testing.T) {
	rec, s := newRecorder(t, map[string]answer{
		"GET /system/df": {200, `{"Images": [{"Id": "sha256:a", "RepoTags": ["alpine:latest"], "Size": 13, "Containers": 0}],
			"Containers": [{"Id": "c1", "Names": ["/r1"], "Image": "alpine:latest", "ImageID": "sha256:a", "State": "exited", "SizeRw": 5, "Labels": {"x": "y"}}],
			"BuildCache": [{"ID": "b1", "Size": 600, "InUse": false}], "Volumes": []}`},
		"POST /build/prune":      {200, `{"CachesDeleted": ["b1"], "SpaceReclaimed": 600}`},
		"DELETE /containers/c1":  {204, ``},
		"DELETE /containers/run": {409, `{"message": "cannot remove a running container"}`},
	})
	ctx := context.Background()
	df, err := s.DiskUsage(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if len(df.Images) != 1 || df.Containers[0].Name() != "r1" || df.Containers[0].ImageID != "sha256:a" ||
		df.Containers[0].SizeRw != 5 || df.BuildCache[0].Size != 600 {
		t.Errorf("disk usage %+v", df)
	}
	freed, err := s.BuildCachePrune(ctx)
	if err != nil || freed != 600 {
		t.Errorf("build prune %d, %v", freed, err)
	}
	if q := rec.queries["POST /build/prune"]; q != "all=true" {
		t.Errorf("build prune query %q: all the unused cache (docker builder prune -a)", q)
	}
	if err := s.ContainerRemove(ctx, "c1"); err != nil {
		t.Error(err)
	}
	if q := rec.queries["DELETE /containers/c1"]; q != "" {
		t.Errorf("container remove query %q: no force, no volumes", q)
	}
	if err := s.ContainerRemove(ctx, "run"); err == nil {
		t.Error("a running container is refused")
	}
}

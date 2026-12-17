//go:build linux

package jobs

import (
	"path/filepath"
	"testing"
)

func TestDiskSpace(t *testing.T) {
	dir := t.TempDir()
	space, err := DiskSpace(dir)
	if err != nil || space.Free == 0 {
		t.Fatalf("space %+v, %v", space, err)
	}
	// A folder not created yet is read from its parent, on the same device.
	missing, err := DiskSpace(filepath.Join(dir, "images", "later"))
	if err != nil || missing.Device != space.Device {
		t.Fatalf("missing folder %+v, %v (parent %+v)", missing, err, space)
	}
}

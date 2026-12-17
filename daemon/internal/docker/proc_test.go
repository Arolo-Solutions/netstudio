package docker

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

func TestDescendants(t *testing.T) {
	root := t.TempDir()
	write := func(pid, tid, children string) {
		dir := filepath.Join(root, pid, "task", tid)
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "children"), []byte(children), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	// 10 (sh) started 11 (sleep) and 12 (a subshell) which started 13; 12 has two threads.
	write("10", "10", "11 12 ")
	write("11", "11", "")
	write("12", "12", "13")
	write("12", "14", "13 ")
	write("13", "13", "")
	old := procRoot
	procRoot = root
	defer func() { procRoot = old }()
	if got := descendants(10); !reflect.DeepEqual(got, []int{11, 12, 13}) {
		t.Fatalf("descendants(10) = %v", got)
	}
	if got := descendants(99); got != nil {
		t.Fatalf("descendants of a gone process = %v", got)
	}
}

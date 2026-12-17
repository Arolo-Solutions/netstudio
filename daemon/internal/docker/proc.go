package docker

import (
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

// procRoot is where the process tree is read (a fake tree in the tests).
var procRoot = "/proc"

// descendants returns the processes started by pid, children first then theirs, read from
// /proc/<pid>/task/<tid>/children (the daemon runs as root on the host, where the Pid of an
// exec is). A process that ended meanwhile is skipped; nothing is returned off Linux.
func descendants(pid int) []int {
	var out []int
	seen := map[int]bool{pid: true}
	queue := []int{pid}
	for len(queue) > 0 {
		parent := queue[0]
		queue = queue[1:]
		tasks, _ := filepath.Glob(filepath.Join(procRoot, strconv.Itoa(parent), "task", "*", "children"))
		for _, file := range tasks {
			data, err := os.ReadFile(file)
			if err != nil {
				continue
			}
			for _, field := range strings.Fields(string(data)) {
				child, err := strconv.Atoi(field)
				if err != nil || seen[child] {
					continue
				}
				seen[child] = true
				out = append(out, child)
				queue = append(queue, child)
			}
		}
	}
	return out
}

//go:build linux

package facts

import "syscall"

// diskUsage returns the size and the space available to unprivileged users of the
// filesystem holding path.
func diskUsage(path string) (total, free uint64, err error) {
	var st syscall.Statfs_t
	if err = syscall.Statfs(path, &st); err != nil {
		return 0, 0, err
	}
	size := uint64(st.Bsize)
	return st.Blocks * size, st.Bavail * size, nil
}

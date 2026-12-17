//go:build linux

package jobs

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"
)

// DiskSpace returns the space available to unprivileged users on the filesystem holding
// path (or its nearest existing parent), and that filesystem's device.
func DiskSpace(path string) (Space, error) {
	for {
		var st syscall.Statfs_t
		err := syscall.Statfs(path, &st)
		if errors.Is(err, os.ErrNotExist) && filepath.Dir(path) != path {
			path = filepath.Dir(path)
			continue
		}
		if err != nil {
			return Space{}, err
		}
		var stat syscall.Stat_t
		if err := syscall.Stat(path, &stat); err != nil {
			return Space{}, err
		}
		return Space{Free: st.Bavail * uint64(st.Bsize), Device: uint64(stat.Dev)}, nil
	}
}

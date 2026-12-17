//go:build !linux

package jobs

import "errors"

// DiskSpace is only implemented on Linux, the platform of lab hosts: elsewhere the free
// space is not checked.
func DiskSpace(string) (Space, error) {
	return Space{}, errors.New("free space: unsupported platform")
}

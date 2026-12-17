//go:build !linux

package facts

import "errors"

// diskUsage is only implemented on Linux, the platform of lab hosts.
func diskUsage(string) (total, free uint64, err error) {
	return 0, 0, errors.New("disk usage: unsupported platform")
}

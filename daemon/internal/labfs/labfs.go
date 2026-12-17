// Package labfs reads and writes files in a lab folder as root without trusting its content.
// The node folders of a lab are bind-mounted read-write into the nodes, so a user with a root
// shell in a node can plant a symbolic link, a FIFO or a device there. Every access goes
// through an os.Root on the lab folder, so no path component can lead out of it.
package labfs

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"syscall"
)

// ErrNotRegular is returned by OpenRegular for an entry that is not a regular file.
var ErrNotRegular = errors.New("not a regular file")

// OpenRegular opens name (relative to root) for reading and returns it only when it is a
// regular file. The open does not block: a FIFO planted at name would otherwise hang the
// caller (and the lab lock it holds) until something writes to it.
func OpenRegular(root *os.Root, name string) (*os.File, fs.FileInfo, error) {
	f, err := root.OpenFile(name, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, nil, err
	}
	info, err := f.Stat()
	if err != nil {
		f.Close()
		return nil, nil, err
	}
	if !info.Mode().IsRegular() {
		f.Close()
		return nil, nil, fmt.Errorf("%s: %w", name, ErrNotRegular)
	}
	return f, info, nil
}

// WriteFile writes data to name (relative to root) with mode perm, creating the missing
// folders. It never follows a symbolic link: a folder on the way that is a link is refused,
// and a link (or any other entry) at name itself is replaced, not written through. The data
// goes to a new file first, renamed over name, so a FIFO or a device at name is replaced too.
func WriteFile(root *os.Root, name string, data []byte, perm fs.FileMode) error {
	name = filepath.Clean(name)
	if !filepath.IsLocal(name) {
		return fmt.Errorf("%s is not inside the folder", name)
	}
	if err := mkdirs(root, filepath.Dir(name)); err != nil {
		return err
	}
	tmp, err := tempName(name)
	if err != nil {
		return err
	}
	// O_EXCL never opens an existing entry, a link included.
	f, err := root.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_EXCL, perm)
	if err != nil {
		return err
	}
	_, werr := f.Write(data)
	// The open applied the umask: set the mode asked for, on the open file.
	merr := f.Chmod(perm)
	cerr := f.Close()
	if err := errors.Join(werr, merr, cerr); err != nil {
		_ = root.Remove(tmp)
		return err
	}
	if err := root.Rename(tmp, name); err != nil {
		_ = root.Remove(tmp)
		return err
	}
	return nil
}

// mkdirs creates dir (relative to root) and its parents, refusing a component that is a
// symbolic link or not a folder. os.Root already keeps a link inside the root; refusing it
// also keeps one node from redirecting a write into the folder of another node.
func mkdirs(root *os.Root, dir string) error {
	if dir == "." {
		return nil
	}
	if err := mkdirs(root, filepath.Dir(dir)); err != nil {
		return err
	}
	info, err := root.Lstat(dir)
	switch {
	case errors.Is(err, fs.ErrNotExist):
		if err := root.Mkdir(dir, 0o755); err != nil && !errors.Is(err, fs.ErrExist) {
			return err
		}
		return nil
	case err != nil:
		return err
	case info.Mode()&fs.ModeSymlink != 0:
		return fmt.Errorf("%s is a symbolic link, not a folder", dir)
	case !info.IsDir():
		return fmt.Errorf("%s is not a folder", dir)
	}
	return nil
}

// tempName returns a random name next to name.
func tempName(name string) (string, error) {
	var b [8]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	return filepath.Join(filepath.Dir(name), "."+filepath.Base(name)+".tmp-"+hex.EncodeToString(b[:])), nil
}

// ClearForWrite prepares name (relative to root) for a write that the daemon does not make
// itself (containerlab's save of some kinds writes with os.WriteFile, as root, following
// links). The folders on the way must be real folders, not links; an entry at name that is not
// a regular file (a link, a FIFO, a device) is removed, so that the write creates a new file.
// This narrows the window without closing it: the node can plant the entry again between
// this check and the write.
func ClearForWrite(root *os.Root, name string) error {
	name = filepath.Clean(name)
	if !filepath.IsLocal(name) {
		return fmt.Errorf("%s is not inside the folder", name)
	}
	if err := checkDirs(root, filepath.Dir(name)); err != nil {
		return err
	}
	info, err := root.Lstat(name)
	switch {
	case errors.Is(err, fs.ErrNotExist):
		return nil
	case err != nil:
		return err
	case info.Mode().IsRegular():
		return nil
	case info.IsDir():
		return fmt.Errorf("%s is a folder, not a file", name)
	}
	if err := root.Remove(name); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return fmt.Errorf("remove %s: %w", name, err)
	}
	return nil
}

// checkDirs refuses a component of dir (relative to root) that is a link or not a folder. A
// missing component is left to the writer.
func checkDirs(root *os.Root, dir string) error {
	if dir == "." {
		return nil
	}
	if err := checkDirs(root, filepath.Dir(dir)); err != nil {
		return err
	}
	info, err := root.Lstat(dir)
	switch {
	case errors.Is(err, fs.ErrNotExist):
		return nil
	case err != nil:
		return err
	case info.Mode()&fs.ModeSymlink != 0:
		return fmt.Errorf("%s is a symbolic link, not a folder", dir)
	case !info.IsDir():
		return fmt.Errorf("%s is not a folder", dir)
	}
	return nil
}

package clab

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"

	"netstudio/daemon/internal/labfs"
)

// vrSaveFile returns the file that the save action of a vrnetlab node writes on the host,
// relative to its lab directory, or "" for a node of another kind. containerlab's VRNode
// (and MikroTik RouterOS, which reuses its fields) writes the configuration it reads over SSH
// to <ConfigDirName>/<StartupCfgFName> with os.WriteFile, as root, following links; that
// folder is mounted read-write in the node. The library has no getter for these fields: they
// are read by name, so that the path is the one the kind really uses.
func vrSaveFile(node any) string {
	v := reflect.ValueOf(node)
	for v.Kind() == reflect.Pointer || v.Kind() == reflect.Interface {
		if v.IsNil() {
			return ""
		}
		v = v.Elem()
	}
	if v.Kind() != reflect.Struct {
		return ""
	}
	field := func(name string) string {
		f, ok := v.Type().FieldByName(name)
		if !ok || f.Type.Kind() != reflect.String {
			return ""
		}
		value, err := v.FieldByIndexErr(f.Index)
		if err != nil {
			return ""
		}
		return value.String()
	}
	dir, file := field("ConfigDirName"), field("StartupCfgFName")
	if dir == "" || file == "" {
		return ""
	}
	return filepath.Join(dir, file)
}

// prepareSave clears the way for the save action of node, whose lab directory is labDir:
// for a kind that writes its file on the host (vrSaveFile), a link or a FIFO planted at that
// file from inside the node is removed, and a link on the folders is refused (labfs). This
// narrows the window without closing it: containerlab writes the file itself, a moment later.
func prepareSave(labDir string, node any) error {
	rel := vrSaveFile(node)
	if rel == "" {
		return nil
	}
	root, err := os.OpenRoot(labDir)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	defer root.Close()
	if err := labfs.ClearForWrite(root, rel); err != nil {
		return fmt.Errorf("the configuration file cannot be written safely: %w", err)
	}
	return nil
}

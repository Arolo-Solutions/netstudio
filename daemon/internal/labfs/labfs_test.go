package labfs

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
)

// lab returns a lab folder opened as a root, and a folder outside it holding a host file.
func lab(t *testing.T) (*os.Root, string, string) {
	t.Helper()
	dir := t.TempDir()
	root, err := os.OpenRoot(dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { root.Close() })
	outside := t.TempDir()
	if err := os.WriteFile(filepath.Join(outside, "host"), []byte("host file\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	return root, dir, outside
}

func TestWriteFileCreatesFoldersAndMode(t *testing.T) {
	root, dir, _ := lab(t)
	old := syscall.Umask(0o077)
	defer syscall.Umask(old)
	if err := WriteFile(root, "a/b/c.cfg", []byte("x"), 0o640); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(filepath.Join(dir, "a", "b", "c.cfg"))
	if err != nil || info.Mode().Perm() != 0o640 {
		t.Fatalf("mode %v %v", info, err)
	}
	// An existing file is replaced, and no temporary file is left.
	if err := WriteFile(root, "a/b/c.cfg", []byte("y"), 0o640); err != nil {
		t.Fatal(err)
	}
	if data, _ := os.ReadFile(filepath.Join(dir, "a", "b", "c.cfg")); string(data) != "y" {
		t.Errorf("content %q", data)
	}
	entries, _ := os.ReadDir(filepath.Join(dir, "a", "b"))
	if len(entries) != 1 {
		t.Errorf("entries %v", entries)
	}
}

func TestWriteFileReplacesLinkAtTarget(t *testing.T) {
	root, dir, outside := lab(t)
	for _, target := range []string{filepath.Join(outside, "host"), "../" + filepath.Base(outside) + "/host"} {
		link := filepath.Join(dir, "f.cfg")
		_ = os.Remove(link)
		if err := os.Symlink(target, link); err != nil {
			t.Fatal(err)
		}
		if err := WriteFile(root, "f.cfg", []byte("new"), 0o644); err != nil {
			t.Fatalf("%s: %v", target, err)
		}
		if data, _ := os.ReadFile(filepath.Join(outside, "host")); string(data) != "host file\n" {
			t.Fatalf("host file overwritten through %s: %q", target, data)
		}
		if info, err := os.Lstat(link); err != nil || !info.Mode().IsRegular() {
			t.Errorf("%s: not replaced: %v %v", target, info, err)
		}
	}
}

func TestWriteFileReplacesFIFO(t *testing.T) {
	root, dir, _ := lab(t)
	if err := syscall.Mkfifo(filepath.Join(dir, "f.cfg"), 0o644); err != nil {
		t.Skipf("no FIFO here: %v", err)
	}
	if err := WriteFile(root, "f.cfg", []byte("new"), 0o644); err != nil {
		t.Fatal(err)
	}
	if data, _ := os.ReadFile(filepath.Join(dir, "f.cfg")); string(data) != "new" {
		t.Errorf("content %q", data)
	}
}

func TestWriteFileRefusesLinkedFolder(t *testing.T) {
	root, dir, outside := lab(t)
	// A link to a folder outside, and one to a folder of the lab itself.
	if err := os.Symlink(outside, filepath.Join(dir, "out")); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(dir, "other"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("other", filepath.Join(dir, "in")); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"out/new.cfg", "out/sub/new.cfg", "in/new.cfg"} {
		if err := WriteFile(root, name, []byte("x"), 0o644); err == nil || !strings.Contains(err.Error(), "symbolic link") {
			t.Errorf("%s: %v", name, err)
		}
	}
	for _, path := range []string{filepath.Join(outside, "new.cfg"), filepath.Join(outside, "sub"), filepath.Join(dir, "other", "new.cfg")} {
		if _, err := os.Lstat(path); err == nil {
			t.Errorf("%s written", path)
		}
	}
	if err := WriteFile(root, "../escape.cfg", []byte("x"), 0o644); err == nil {
		t.Error("../escape.cfg written")
	}
}

func TestOpenRegular(t *testing.T) {
	root, dir, outside := lab(t)
	if err := os.WriteFile(filepath.Join(dir, "ok.cfg"), []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	f, info, err := OpenRegular(root, "ok.cfg")
	if err != nil || info.Size() != 1 {
		t.Fatalf("ok: %v %v", info, err)
	}
	f.Close()
	if err := os.Symlink(filepath.Join(outside, "host"), filepath.Join(dir, "link.cfg")); err != nil {
		t.Fatal(err)
	}
	if _, _, err := OpenRegular(root, "link.cfg"); err == nil {
		t.Error("a link out of the root was opened")
	}
	if _, _, err := OpenRegular(root, "."); !errors.Is(err, ErrNotRegular) {
		t.Errorf("folder: %v", err)
	}
	if err := syscall.Mkfifo(filepath.Join(dir, "fifo"), 0o644); err != nil {
		t.Skipf("no FIFO here: %v", err)
	}
	// Without O_NONBLOCK this open waits for a writer for ever.
	if _, _, err := OpenRegular(root, "fifo"); !errors.Is(err, ErrNotRegular) {
		t.Errorf("fifo: %v", err)
	}
}

func TestClearForWrite(t *testing.T) {
	root, dir, outside := lab(t)
	host := filepath.Join(outside, "host")
	cfg := filepath.Join(dir, "config")
	if err := os.MkdirAll(cfg, 0o755); err != nil {
		t.Fatal(err)
	}

	// Nothing there, or a regular file: left as is.
	if err := ClearForWrite(root, "config/startup-config.cfg"); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(cfg, "startup-config.cfg"), []byte("hostname r1\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := ClearForWrite(root, "config/startup-config.cfg"); err != nil {
		t.Fatal(err)
	}
	if data, _ := os.ReadFile(filepath.Join(cfg, "startup-config.cfg")); string(data) != "hostname r1\n" {
		t.Fatalf("regular file changed: %q", data)
	}

	// A link to a host file, a FIFO: removed, the host file untouched.
	link := filepath.Join(cfg, "link.cfg")
	if err := os.Symlink(host, link); err != nil {
		t.Fatal(err)
	}
	if err := ClearForWrite(root, "config/link.cfg"); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Lstat(link); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("link left: %v", err)
	}
	if data, _ := os.ReadFile(host); string(data) != "host file\n" {
		t.Errorf("host file %q", data)
	}
	fifo := filepath.Join(cfg, "fifo.cfg")
	if err := syscall.Mkfifo(fifo, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := ClearForWrite(root, "config/fifo.cfg"); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Lstat(fifo); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("FIFO left: %v", err)
	}

	// A folder on the way that is a link, a folder at the name, a name outside: refused.
	if err := os.Symlink(outside, filepath.Join(dir, "ftpboot")); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(cfg, "dir.cfg"), 0o755); err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]string{
		"ftpboot/host":     "ftpboot is a symbolic link",
		"config/dir.cfg":   "is a folder",
		"../outside.cfg":   "not inside the folder",
		"config/x/y/z.cfg": "",
	} {
		err := ClearForWrite(root, name)
		if (want == "" && err != nil) || (want != "" && (err == nil || !strings.Contains(err.Error(), want))) {
			t.Errorf("%s: %v, want %q", name, err, want)
		}
	}
	if _, err := os.Stat(host); err != nil {
		t.Errorf("host file: %v", err)
	}
}

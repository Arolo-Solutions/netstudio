package docker

import (
	"bytes"
	"compress/gzip"
	"context"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// serveUnix runs handler on a Unix socket in a short temporary folder.
func serveUnix(t *testing.T, handler http.Handler) string {
	t.Helper()
	dir, err := os.MkdirTemp("", "dk")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	path := filepath.Join(dir, "d.sock")
	listener, err := net.Listen("unix", path)
	if err != nil {
		t.Fatal(err)
	}
	server := &http.Server{Handler: handler}
	go server.Serve(listener)
	t.Cleanup(func() { server.Close() })
	return path
}

func TestVersion(t *testing.T) {
	path := serveUnix(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/version" {
			http.NotFound(w, r)
			return
		}
		_, _ = w.Write([]byte(`{"Version": "29.0.2", "ApiVersion": "1.52"}`))
	}))
	got, err := NewSocket(path).Version(context.Background())
	if err != nil || got != "29.0.2" {
		t.Fatalf("version %q, %v", got, err)
	}
}

func TestVersionWithoutDocker(t *testing.T) {
	_, err := NewSocket(filepath.Join(t.TempDir(), "none.sock")).Version(context.Background())
	if err == nil || !strings.Contains(err.Error(), "Docker does not answer") {
		t.Fatalf("error %v", err)
	}
}

func TestVersionError(t *testing.T) {
	path := serveUnix(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "boom", http.StatusInternalServerError)
	}))
	if _, err := NewSocket(path).Version(context.Background()); err == nil {
		t.Fatal("no error on a 500")
	}
}

// engine is a small Docker Engine fake: two images, load and remove.
func engine(t *testing.T, loadAnswer string) (string, *[]string) {
	var calls []string
	path := serveUnix(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls = append(calls, r.Method+" "+r.URL.Path)
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/images/json":
			_, _ = w.Write([]byte(`[{"Id": "sha256:aa", "RepoTags": ["nginx:1.29-alpine"]}, {"Id": "sha256:gone"}]`))
		case r.Method == http.MethodGet && (r.URL.Path == "/images/sha256:aa/json" || r.URL.Path == "/images/nginx:1.29-alpine/json"):
			_, _ = w.Write([]byte(`{"Id": "sha256:aa", "RepoTags": ["nginx:1.29-alpine"], "Size": 52428800,
				"RootFS": {"Type": "layers", "Layers": ["sha256:l1", "sha256:l2"]}}`))
		case r.Method == http.MethodGet && r.URL.Path == "/images/ghcr.io/nokia/srlinux:24.10/json":
			_, _ = w.Write([]byte(`{"Id": "sha256:bb", "RepoTags": ["ghcr.io/nokia/srlinux:24.10"], "RootFS": {"Layers": []}}`))
		case r.Method == http.MethodPost && r.URL.Path == "/images/load":
			body, _ := io.ReadAll(r.Body)
			if string(body) != "tar bytes" || r.Header.Get("Content-Type") != "application/x-tar" {
				t.Errorf("load body %q, type %q", body, r.Header.Get("Content-Type"))
			}
			_, _ = w.Write([]byte(loadAnswer))
		case r.Method == http.MethodDelete && r.URL.Path == "/images/nginx:1.29-alpine":
			w.WriteHeader(http.StatusConflict)
			_, _ = w.Write([]byte(`{"message": "conflict: unable to remove repository reference \"nginx:1.29-alpine\" (must force) - container 1f2 is using its referenced image aa"}`))
		case r.Method == http.MethodDelete && r.URL.Path == "/images/ghcr.io/nokia/srlinux:24.10":
			_, _ = w.Write([]byte(`[{"Untagged": "ghcr.io/nokia/srlinux:24.10"}]`))
		default:
			w.WriteHeader(http.StatusNotFound)
			_, _ = w.Write([]byte(`{"message": "No such image: ` + r.URL.Path + `"}`))
		}
	}))
	return path, &calls
}

func TestImages(t *testing.T) {
	path, _ := engine(t, `{"stream":"Loaded image: nginx:1.29-alpine\n"}`)
	s := NewSocket(path)
	ctx := context.Background()

	images, err := s.ListImages(ctx)
	if err != nil || len(images) != 1 {
		t.Fatalf("images %+v, %v (an image gone since the list is skipped)", images, err)
	}
	if got := images[0]; got.ID != "sha256:aa" || got.Size != 52428800 || len(got.Layers) != 2 || got.RepoTags[0] != "nginx:1.29-alpine" {
		t.Errorf("image %+v", got)
	}
	image, err := s.InspectImage(ctx, "ghcr.io/nokia/srlinux:24.10")
	if err != nil || image.ID != "sha256:bb" {
		t.Errorf("inspect with slashes %+v, %v", image, err)
	}
	if _, err := s.InspectImage(ctx, "alpine:3"); !IsNotFound(err) || !strings.Contains(err.Error(), "No such image") {
		t.Errorf("missing image: %v", err)
	}
	if err := s.LoadImage(ctx, strings.NewReader("tar bytes")); err != nil {
		t.Errorf("load: %v", err)
	}
	err = s.RemoveImage(ctx, "nginx:1.29-alpine")
	if !IsConflict(err) || !strings.Contains(err.Error(), "container 1f2 is using") {
		t.Errorf("remove in use: %v", err)
	}
	if err := s.RemoveImage(ctx, "ghcr.io/nokia/srlinux:24.10"); err != nil {
		t.Errorf("remove: %v", err)
	}
	if err := s.RemoveImage(ctx, "alpine:3"); !IsNotFound(err) {
		t.Errorf("remove missing: %v", err)
	}
}

func TestLoadErrorInTheStream(t *testing.T) {
	path, _ := engine(t, `{"stream":"Loading layer"}`+"\n"+`{"errorDetail":{"message":"write /var/lib/docker/x: no space left on device"},"error":"write /var/lib/docker/x: no space left on device"}`)
	err := NewSocket(path).LoadImage(context.Background(), strings.NewReader("tar bytes"))
	if err == nil || !strings.Contains(err.Error(), "no space left on device") {
		t.Fatalf("load error %v", err)
	}
}

func TestFakeLoadsARealArchive(t *testing.T) {
	archive, id := BuildArchive([]string{"nginx:1.29-alpine"}, []string{"sha256:l1"})
	f := &Fake{}
	if err := f.LoadImage(context.Background(), bytes.NewReader(archive)); err != nil {
		t.Fatal(err)
	}
	image, err := f.InspectImage(context.Background(), "nginx:1.29-alpine")
	if err != nil || image.ID != id || image.Layers[0] != "sha256:l1" {
		t.Fatalf("image %+v, %v", image, err)
	}
	// gzip archives load too (uploads may be .tar.gz).
	var gz bytes.Buffer
	zw := gzip.NewWriter(&gz)
	other, _ := BuildArchive([]string{"nginx:1.29-alpine"}, []string{"sha256:l2"})
	_, _ = zw.Write(other)
	_ = zw.Close()
	if err := f.LoadImage(context.Background(), &gz); err != nil {
		t.Fatal(err)
	}
	image, _ = f.InspectImage(context.Background(), "nginx:1.29-alpine")
	if image.Layers[0] != "sha256:l2" {
		t.Errorf("the tag did not move to the new image: %+v", image)
	}
	if images, _ := f.ListImages(context.Background()); len(images) != 2 {
		t.Errorf("images %+v, want the old one untagged and the new one", images)
	}
	if err := f.LoadImage(context.Background(), strings.NewReader("not a tar")); err == nil {
		t.Error("garbage loaded")
	}
}

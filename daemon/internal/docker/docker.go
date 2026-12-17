// Package docker talks to the Docker Engine of the host. Every use goes through the
// Client interface so that the daemon tests run without Docker; Fake is the test double.
package docker

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// DefaultSocket is the Docker Engine socket on a Linux host.
const DefaultSocket = "/var/run/docker.sock"

// Client is what the daemon needs from Docker. Container and volume calls join it with the
// jobs that use them.
type Client interface {
	// Version returns the Docker Engine version, or an error when Docker does not answer.
	Version(ctx context.Context) (string, error)
	// ListImages returns every image with its tags and layers.
	ListImages(ctx context.Context) ([]Image, error)
	// InspectImage returns the image a reference (repository:tag) or an id names; an error
	// for which IsNotFound is true when there is none.
	InspectImage(ctx context.Context, name string) (Image, error)
	// LoadImage loads a docker-archive (tar, possibly gzip-compressed), as docker load.
	LoadImage(ctx context.Context, archive io.Reader) error
	// RemoveImage removes a reference, as docker rmi without force: the image itself goes
	// when it was its last tag. IsConflict is true when a container uses the image.
	RemoveImage(ctx context.Context, reference string) error
}

// Image is a Docker image as the daemon needs it.
type Image struct {
	// ID is the image Id: the config digest with the classic image store, another digest
	// with the containerd image store.
	ID string
	// RepoTags are its references (repository:tag), Docker Hub ones short ("nginx:1.29").
	RepoTags []string
	// Size is the size Docker reports, in bytes.
	Size int64
	// Layers is RootFS.Layers: the config rootfs.diff_ids, equal in both image stores.
	Layers []string
}

// Error is an answer of Docker other than a success.
type Error struct {
	Status  int
	Message string
}

func (e *Error) Error() string {
	return fmt.Sprintf("Docker answered %d: %s", e.Status, e.Message)
}

// IsNotFound reports whether Docker answered that the object does not exist.
func IsNotFound(err error) bool {
	var e *Error
	return errors.As(err, &e) && e.Status == http.StatusNotFound
}

// IsConflict reports whether Docker refused because the object is in use.
func IsConflict(err error) bool {
	var e *Error
	return errors.As(err, &e) && e.Status == http.StatusConflict
}

// Socket is the Docker Engine API over its Unix socket, with the standard library only.
type Socket struct {
	Path string
	// http bounds short calls; stream has no timeout of its own (image load), the context
	// of the caller bounds it.
	http   *http.Client
	stream *http.Client
}

// NewSocket returns a client of the Docker Engine at the Unix socket path.
func NewSocket(path string) *Socket {
	dialer := &net.Dialer{Timeout: 5 * time.Second}
	transport := &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return dialer.DialContext(ctx, "unix", path)
		},
	}
	return &Socket{
		Path:   path,
		http:   &http.Client{Transport: transport, Timeout: 30 * time.Second},
		stream: &http.Client{Transport: transport},
	}
}

// do sends a request to the Engine and returns the body of a 2xx answer (at most 64 MiB),
// or an *Error with Docker's message.
func (s *Socket) do(ctx context.Context, client *http.Client, method, path string, body io.Reader, contentType string) ([]byte, error) {
	req, err := http.NewRequestWithContext(ctx, method, "http://docker"+path, body)
	if err != nil {
		return nil, err
	}
	if contentType != "" {
		req.Header.Set("Content-Type", contentType)
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, fmt.Errorf("Docker does not answer on %s: %w", s.Path, err)
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, 64<<20))
	if err != nil {
		return nil, fmt.Errorf("Docker %s %s: %w", method, path, err)
	}
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		return nil, &Error{Status: resp.StatusCode, Message: dockerMessage(data)}
	}
	return data, nil
}

// dockerMessage returns the "message" of a Docker error body, or the body cut.
func dockerMessage(data []byte) string {
	var body struct {
		Message string `json:"message"`
	}
	if json.Unmarshal(data, &body) == nil && body.Message != "" {
		return body.Message
	}
	text := strings.TrimSpace(string(data))
	if len(text) > 200 {
		text = text[:200] + "..."
	}
	return text
}

// Version calls GET /version.
func (s *Socket) Version(ctx context.Context) (string, error) {
	data, err := s.do(ctx, s.http, http.MethodGet, "/version", nil, "")
	if err != nil {
		return "", err
	}
	var body struct {
		Version string `json:"Version"`
	}
	if err := json.Unmarshal(data, &body); err != nil || body.Version == "" {
		return "", fmt.Errorf("Docker /version gave no version: %.200s", data)
	}
	return body.Version, nil
}

// imagePath is /images/<name><suffix>; the name keeps its slashes, as Docker routes them.
func imagePath(name, suffix string) string {
	return "/images/" + (&url.URL{Path: name}).EscapedPath() + suffix
}

// ListImages calls GET /images/json, then inspects each image for its layers.
func (s *Socket) ListImages(ctx context.Context) ([]Image, error) {
	data, err := s.do(ctx, s.http, http.MethodGet, "/images/json", nil, "")
	if err != nil {
		return nil, err
	}
	var items []struct {
		ID string `json:"Id"`
	}
	if err := json.Unmarshal(data, &items); err != nil {
		return nil, fmt.Errorf("Docker /images/json: %w", err)
	}
	images := make([]Image, 0, len(items))
	for _, item := range items {
		image, err := s.InspectImage(ctx, item.ID)
		if IsNotFound(err) {
			continue // removed since the list
		}
		if err != nil {
			return nil, err
		}
		images = append(images, image)
	}
	return images, nil
}

// InspectImage calls GET /images/<name>/json.
func (s *Socket) InspectImage(ctx context.Context, name string) (Image, error) {
	data, err := s.do(ctx, s.http, http.MethodGet, imagePath(name, "/json"), nil, "")
	if err != nil {
		return Image{}, err
	}
	var body struct {
		ID       string   `json:"Id"`
		RepoTags []string `json:"RepoTags"`
		Size     int64    `json:"Size"`
		RootFS   struct {
			Layers []string `json:"Layers"`
		} `json:"RootFS"`
	}
	if err := json.Unmarshal(data, &body); err != nil {
		return Image{}, fmt.Errorf("Docker image inspect %s: %w", name, err)
	}
	return Image{ID: body.ID, RepoTags: body.RepoTags, Size: body.Size, Layers: body.RootFS.Layers}, nil
}

// LoadImage calls POST /images/load. Docker answers 200 and streams JSON messages; a failed
// load is a message with "error".
func (s *Socket) LoadImage(ctx context.Context, archive io.Reader) error {
	data, err := s.do(ctx, s.stream, http.MethodPost, "/images/load?quiet=1", archive, "application/x-tar")
	if err != nil {
		return err
	}
	return loadError(data)
}

// loadError returns the first error message of a docker load answer, or nil.
func loadError(data []byte) error {
	dec := json.NewDecoder(bytes.NewReader(data))
	for {
		var msg struct {
			Error       string `json:"error"`
			ErrorDetail struct {
				Message string `json:"message"`
			} `json:"errorDetail"`
		}
		if err := dec.Decode(&msg); err != nil {
			return nil // end of the stream, or text Docker did not send as JSON
		}
		if msg.Error != "" {
			return fmt.Errorf("docker load: %s", msg.Error)
		}
		if msg.ErrorDetail.Message != "" {
			return fmt.Errorf("docker load: %s", msg.ErrorDetail.Message)
		}
	}
}

// RemoveImage calls DELETE /images/<reference>.
func (s *Socket) RemoveImage(ctx context.Context, reference string) error {
	_, err := s.do(ctx, s.http, http.MethodDelete, imagePath(reference, ""), nil, "")
	return err
}

// splitReference cuts repository:tag at the last colon after the last slash (a registry
// port is not a tag); a reference without tag gets "latest".
func splitReference(reference string) (string, string) {
	slash := strings.LastIndex(reference, "/")
	if colon := strings.LastIndex(reference, ":"); colon > slash {
		return reference[:colon], reference[colon+1:]
	}
	return reference, "latest"
}

// TagImage calls POST /images/<source>/tag: reference (repository:tag) then names the
// image source names, as docker tag.
func (s *Socket) TagImage(ctx context.Context, source, reference string) error {
	repo, tag := splitReference(reference)
	query := url.Values{"repo": {repo}, "tag": {tag}}
	_, err := s.do(ctx, s.http, http.MethodPost, imagePath(source, "/tag?"+query.Encode()), nil, "")
	return err
}

// SaveImage calls GET /images/<reference>/get and writes the docker-archive to w, as
// docker save <reference>: the archive carries the reference in its manifest.
func (s *Socket) SaveImage(ctx context.Context, reference string, w io.Writer) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://docker"+imagePath(reference, "/get"), nil)
	if err != nil {
		return err
	}
	resp, err := s.stream.Do(req)
	if err != nil {
		return fmt.Errorf("Docker does not answer on %s: %w", s.Path, err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		data, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
		return &Error{Status: resp.StatusCode, Message: dockerMessage(data)}
	}
	if _, err := io.Copy(w, resp.Body); err != nil {
		return fmt.Errorf("docker save %s: %w", reference, err)
	}
	return nil
}

// ContainerForceRemove removes a container, running or not, and its anonymous volumes
// (docker rm -f -v): the containers a build left behind.
func (s *Socket) ContainerForceRemove(ctx context.Context, id string) error {
	_, err := s.do(ctx, s.http, http.MethodDelete, "/containers/"+url.PathEscape(id)+"?force=1&v=1", nil, "")
	if IsNotFound(err) {
		return nil
	}
	return err
}

// RootDir calls GET /info and returns DockerRootDir, where images take their space.
func (s *Socket) RootDir(ctx context.Context) (string, error) {
	data, err := s.do(ctx, s.http, http.MethodGet, "/info", nil, "")
	if err != nil {
		return "", err
	}
	var body struct {
		DockerRootDir string `json:"DockerRootDir"`
	}
	if err := json.Unmarshal(data, &body); err != nil {
		return "", fmt.Errorf("Docker /info: %w", err)
	}
	return body.DockerRootDir, nil
}

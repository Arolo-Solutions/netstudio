package jobs

import (
	"archive/tar"
	"archive/zip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
)

// ImageBuild is the job type of an image build from a vrnetlab recipe.
const ImageBuild = "image.build"

// TerminalSession is the job type of a web terminal (daemon/internal/terminal): the
// handler runs while the terminal is open.
const TerminalSession = "terminal.session"

// Defaults of the builds.
const (
	// DefaultKVMPath is the device a recipe that boots the VM in make needs.
	DefaultKVMPath = "/dev/kvm"
	// buildTailLines is how many make lines the result keeps.
	buildTailLines = 20
	// namePlaceholder in disk_name is replaced by the name of the disk image (the vendor file,
	// or the member of a vendor zip).
	namePlaceholder = "{name}"
	// Upload statuses of NetStudio (api.UploadState).
	uploadReceiving = "receiving"
	uploadVerifying = "verifying"
	uploadDone      = "done"
)

// BuildRecipe is the recipe part of an image.build payload: the recipe repository archive
// NetStudio exported at the commit (git archive), and the recipe folder in it.
type BuildRecipe struct {
	URL       string `json:"url"`
	Commit    string `json:"commit"`
	Path      string `json:"path"`
	SizeBytes int64  `json:"size_bytes"`
}

// BuildVendorFile is the vendor disk image (or zip) of an image.build payload.
type BuildVendorFile struct {
	URL       string `json:"url"`
	Name      string `json:"name"`
	SizeBytes int64  `json:"size_bytes"`
	SHA256    string `json:"sha256"`
	// DiskPattern is the glob of the disk image inside a zip (empty: the largest member).
	DiskPattern string `json:"disk_pattern"`
	// DiskName is the name the Makefile expects; {name} keeps the disk image name.
	DiskName string `json:"disk_name"`
	// MaxDiskBytes caps the disk image extracted from a vendor zip (zip bombs); 0: no cap.
	MaxDiskBytes int64 `json:"max_disk_bytes,omitempty"`
}

// BuildPayload is the payload of image.build (tests/contract/build.json).
type BuildPayload struct {
	BuildID    int64           `json:"build_id"`
	Recipe     BuildRecipe     `json:"recipe"`
	VendorFile BuildVendorFile `json:"vendor_file"`
	MakeTarget string          `json:"make_target"`
	Version    string          `json:"version"`
	// BuiltReference is the image make produces, when NetStudio knows it; empty: the daemon
	// takes the tag make added.
	BuiltReference string `json:"built_reference"`
	// ImageGlob limits the tags the daemon takes as the image make produced
	// (vrnetlab/fortinet_fortigate:*); empty: any tag.
	ImageGlob       string `json:"image_glob,omitempty"`
	TargetReference string `json:"target_reference"`
	KVMRequired     bool   `json:"kvm_required"`
	UploadURL       string `json:"upload_url"`
	TimeoutSeconds  int64  `json:"timeout_seconds"`
	MinFreeBytes    int64  `json:"min_free_bytes"`
	KeepOnHost      bool   `json:"keep_on_host"`
}

// BuildResult is the result of image.build.
type BuildResult struct {
	Reference      string   `json:"reference"`
	BuiltReference string   `json:"built_reference"`
	ImageID        string   `json:"image_id"`
	ArchiveBytes   int64    `json:"archive_bytes"`
	KeptOnHost     bool     `json:"kept_on_host"`
	LogTail        []string `json:"log_tail,omitempty"`
}

// BuildFiles is the part of the daemon API a build uses (api.Client implements it).
type BuildFiles interface {
	DownloadBuildFile(ctx context.Context, id int64, name string, offset int64, w io.Writer) (api.Download, error)
	StartBuildUpload(ctx context.Context, id int64, size int64) (api.UploadState, error)
	PutBuildChunk(ctx context.Context, id int64, offset int64, chunk io.Reader, length int64) (api.UploadState, error)
}

// BuildDocker is what a build needs from Docker (docker.Socket and docker.Fake implement it).
type BuildDocker interface {
	ListImages(ctx context.Context) ([]docker.Image, error)
	InspectImage(ctx context.Context, name string) (docker.Image, error)
	RemoveImage(ctx context.Context, reference string) error
	TagImage(ctx context.Context, source, reference string) error
	SaveImage(ctx context.Context, reference string, w io.Writer) error
	// ContainerList lists every container (labels filter as docker.Socket.ContainerList).
	ContainerList(ctx context.Context, labels map[string]string) ([]docker.Container, error)
	// ContainerForceRemove removes a container, running or not (docker rm -f).
	ContainerForceRemove(ctx context.Context, id string) error
	// RootDir is Docker's data root (docker info DockerRootDir).
	RootDir(ctx context.Context) (string, error)
}

// Runner runs a command in dir and calls line for each line of its output (stdout and
// stderr); ctx bounds it (the whole process group is killed).
type Runner func(ctx context.Context, dir string, env []string, name string, args []string, line func(string)) error

// Builds handles image.build: it fetches the recipe archive and the vendor file from
// NetStudio (the host never talks to the Git server), places the disk image under the name
// the Makefile expects, runs make, docker save, sends the archive back in chunks and cleans
// up. One build at a time; the build folder is always removed.
type Builds struct {
	Docker BuildDocker
	Files  BuildFiles
	// Dir holds one folder per build (default <data_dir>/builds).
	Dir string
	// Space reads the free space of a folder (default DiskSpace).
	Space func(path string) (Space, error)
	// KVMPath is checked when the recipe boots the VM in make.
	KVMPath string
	// LookPath finds the tools of a build (default exec.LookPath).
	LookPath func(file string) (string, error)
	// Run runs make (default RunCommand).
	Run Runner
	// Budget, Backoff, Sleep and Now drive the resumes of a cut transfer, as for images.
	Budget  time.Duration
	Backoff api.Backoff
	Sleep   func(ctx context.Context, d time.Duration) error
	Now     func() time.Time

	mu sync.Mutex
}

// NewBuilds returns the build handler, working in dir.
func NewBuilds(d BuildDocker, files BuildFiles, dir string) *Builds {
	return &Builds{
		Docker:   d,
		Files:    files,
		Dir:      dir,
		Space:    DiskSpace,
		KVMPath:  DefaultKVMPath,
		LookPath: lookPath,
		Run:      RunCommand,
		Budget:   ResumeBudget,
		Backoff:  api.Backoff{Base: time.Second, Max: resumeMaxDelay},
		Sleep:    api.Sleep,
		Now:      time.Now,
	}
}

func readBuild(payload json.RawMessage) (BuildPayload, error) {
	var p BuildPayload
	if err := json.Unmarshal(payload, &p); err != nil {
		return p, fmt.Errorf("The job payload is not readable by this daemon (%v): update the daemon.", err)
	}
	switch {
	case p.BuildID <= 0:
		return p, errors.New("The job payload has no build id.")
	case !safeRecipePath(p.Recipe.Path):
		return p, fmt.Errorf("The job payload names the recipe %q, not a <vendor>/<platform> folder or a folder at the top.", p.Recipe.Path)
	case !safeFileName(p.VendorFile.Name):
		return p, fmt.Errorf("The job payload names the vendor file %q, not a file name.", p.VendorFile.Name)
	case !safeFileName(strings.ReplaceAll(p.VendorFile.DiskName, namePlaceholder, "disk")):
		return p, fmt.Errorf("The job payload names the disk image %q, not a file name.", p.VendorFile.DiskName)
	case strings.TrimSpace(p.TargetReference) == "":
		return p, errors.New("The job payload has no target reference.")
	case p.MakeTarget == "" || strings.HasPrefix(p.MakeTarget, "-"):
		return p, fmt.Errorf("The job payload has the make target %q.", p.MakeTarget)
	}
	return p, nil
}

// shellSafe is the only shape of a file name the vrnetlab Makefiles get: their loops pass the
// names to the shell unquoted, so any other character would run as root on the host.
var shellSafe = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._+-]*$`)

func safeFileName(name string) bool {
	return len(name) <= 255 && shellSafe.MatchString(name)
}

// safeRecipePath accepts a <vendor>/<platform> folder or a folder at the top of the repository
// (ubuntu), each part a safe file name.
func safeRecipePath(p string) bool {
	parts := strings.Split(p, "/")
	if len(parts) > 2 {
		return false
	}
	for _, part := range parts {
		if !safeFileName(part) {
			return false
		}
	}
	return true
}

// Build is the handler of image.build.
func (b *Builds) Build(ctx context.Context, job api.Job, out Output) (any, error) {
	p, err := readBuild(job.Payload)
	if err != nil {
		return nil, err
	}
	// One build at a time; a second one is refused at once rather than waiting (with its
	// heartbeat) for an hour behind the first.
	if !b.mu.TryLock() {
		return nil, errors.New("a build is already running on this host: start this one once it ends")
	}
	defer b.mu.Unlock()
	if err := b.check(ctx, p, out); err != nil {
		return nil, err
	}
	dir := filepath.Join(b.Dir, strconv.FormatInt(p.BuildID, 10))
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, fmt.Errorf("cannot create the build folder %s: %w", dir, err)
	}
	defer func() {
		if err := os.RemoveAll(dir); err != nil {
			out.Log("cleanup: the build folder %s was not removed: %v", dir, err)
		} else {
			out.Log("cleanup: build folder removed")
		}
	}()

	recipeDir, err := b.fetchRecipe(ctx, p, dir, out)
	if err != nil {
		return nil, err
	}
	if err := b.placeDisk(ctx, p, dir, recipeDir, out); err != nil {
		return nil, err
	}
	before, err := b.snapshot(ctx)
	if err != nil {
		return nil, err
	}
	result := &BuildResult{Reference: p.TargetReference}
	// What the build created goes when it fails, and after the archive is sent unless kept:
	// containers make started (the VM install of c8000v, CSR), and the tags that were not on
	// the host before (a tag the host had, or that a lab uses, is never removed).
	succeeded := false
	defer func() {
		cleanupCtx := context.WithoutCancel(ctx)
		b.removeContainers(cleanupCtx, before, out)
		if succeeded && p.KeepOnHost {
			out.Log("cleanup: %s kept on the host", p.TargetReference)
			result.KeptOnHost = true
			return
		}
		b.removeNewTags(cleanupCtx, before, out)
	}()
	tail, err := b.make(ctx, p, recipeDir, out)
	result.LogTail = tail
	if err != nil {
		return result, err
	}
	built, err := b.builtImage(ctx, p, before.tags, out)
	if err != nil {
		return result, err
	}
	result.BuiltReference = built
	if built != p.TargetReference {
		if err := b.Docker.TagImage(ctx, built, p.TargetReference); err != nil {
			return result, fmt.Errorf("Docker could not tag %s as %s: %w", built, p.TargetReference, err)
		}
		out.Log("make: %s tagged %s", built, p.TargetReference)
	}

	out.Progress(70, "save: docker save "+p.TargetReference)
	archive := filepath.Join(dir, "image.tar")
	if err := b.save(ctx, p.TargetReference, archive); err != nil {
		return result, err
	}
	info, err := os.Stat(archive)
	if err != nil {
		return result, err
	}
	result.ArchiveBytes = info.Size()
	// The config digest the archive names: NetStudio compares it with what it received.
	if f, err := os.Open(archive); err == nil {
		images, rerr := docker.ReadArchive(f)
		f.Close()
		if rerr == nil && len(images) == 1 {
			result.ImageID = images[0].ID
		}
	}
	out.Log("save: archive of %s written, %s", p.TargetReference, humanBytes(uint64(info.Size())))

	out.Progress(80, "upload: sending the archive to NetStudio")
	if err := b.upload(ctx, p.BuildID, archive, out); err != nil {
		return result, err
	}
	out.Progress(98, "cleanup: removing the build files")
	succeeded = true
	return result, nil
}

// hostState is what was on the host before make: image tags, image ids and containers.
type hostState struct {
	tags       map[string]string
	ids        map[string]bool
	containers map[string]bool
}

func (b *Builds) snapshot(ctx context.Context) (hostState, error) {
	state := hostState{ids: map[string]bool{}, containers: map[string]bool{}}
	tags, err := b.tags(ctx)
	if err != nil {
		return state, err
	}
	state.tags = tags
	images, err := b.Docker.ListImages(ctx)
	if err != nil {
		return state, fmt.Errorf("Docker cannot list the images: %w", err)
	}
	for _, image := range images {
		state.ids[image.ID] = true
	}
	containers, err := b.Docker.ContainerList(ctx, nil)
	if err != nil {
		return state, fmt.Errorf("Docker cannot list the containers: %w", err)
	}
	for _, c := range containers {
		state.containers[c.ID] = true
	}
	return state, nil
}

// removeContainers removes the containers make left: created during the build, from an
// image that was not on the host before, not a containerlab node.
func (b *Builds) removeContainers(ctx context.Context, before hostState, out Output) {
	containers, err := b.Docker.ContainerList(ctx, nil)
	if err != nil {
		out.Log("cleanup: containers not checked: %v", err)
		return
	}
	for _, c := range containers {
		if before.containers[c.ID] || before.ids[c.ImageID] {
			continue
		}
		if _, lab := c.Labels["containerlab"]; lab {
			continue
		}
		if err := b.Docker.ContainerForceRemove(ctx, c.ID); err != nil {
			out.Log("cleanup: container %s left by make not removed: %v", c.Name, err)
		} else {
			out.Log("cleanup: container %s left by make removed", c.Name)
		}
	}
}

// removeNewTags removes the tags the build added (target, what make made, base images).
func (b *Builds) removeNewTags(ctx context.Context, before hostState, out Output) {
	after, err := b.tags(ctx)
	if err != nil {
		out.Log("cleanup: images not checked: %v", err)
		return
	}
	var added []string
	for tag := range after {
		if _, had := before.tags[tag]; !had {
			added = append(added, tag)
		}
	}
	sort.Strings(added)
	for _, ref := range added {
		switch err := b.Docker.RemoveImage(ctx, ref); {
		case err == nil:
			out.Log("cleanup: %s removed from the host", ref)
		case docker.IsNotFound(err):
		default:
			out.Log("cleanup: %s not removed: %v", ref, err)
		}
	}
}

// check refuses a host without the tools, without /dev/kvm when the recipe needs it, or
// without the free disk the build needs.
func (b *Builds) check(ctx context.Context, p BuildPayload, out Output) error {
	out.Progress(0, "recipe: checking the build host")
	for _, tool := range []string{"make", "docker"} {
		if _, err := b.LookPath(tool); err != nil {
			return fmt.Errorf("%s is not installed on the build host: install it, then build again", tool)
		}
	}
	if p.KVMRequired && b.KVMPath != "" {
		if _, err := os.Stat(b.KVMPath); err != nil {
			return fmt.Errorf("this recipe boots the VM during make and %s is missing on the build host", b.KVMPath)
		}
	}
	if p.MinFreeBytes <= 0 || b.Space == nil {
		return nil
	}
	// The build folder and Docker's data root (the image make builds) each need the room.
	folders := []string{b.Dir}
	if root, err := b.Docker.RootDir(ctx); err != nil {
		out.Log("recipe: Docker data root not read (%v): only %s checked", err, b.Dir)
	} else if root != "" {
		folders = append(folders, root)
	}
	for _, folder := range folders {
		space, err := b.Space(folder)
		if err != nil {
			out.Log("recipe: free space of %s not checked (%v)", folder, err)
			continue
		}
		if space.Free < uint64(p.MinFreeBytes) {
			return fmt.Errorf("%w: the build needs %s in %s, %s free", ErrDiskFull,
				humanBytes(uint64(p.MinFreeBytes)), folder, humanBytes(space.Free))
		}
	}
	return nil
}

// fetchRecipe downloads the recipe repository archive and extracts it; it returns the
// recipe folder.
func (b *Builds) fetchRecipe(ctx context.Context, p BuildPayload, dir string, out Output) (string, error) {
	out.Progress(2, "recipe: downloading "+p.Recipe.Path)
	archive := filepath.Join(dir, "recipe.tar")
	if err := b.fetch(ctx, p.BuildID, api.BuildRecipe, archive, p.Recipe.SizeBytes, "recipe", out, nil); err != nil {
		return "", err
	}
	src := filepath.Join(dir, "src")
	_ = os.RemoveAll(src)
	if err := extractTar(archive, src); err != nil {
		return "", fmt.Errorf("the recipe archive cannot be extracted: %w", err)
	}
	_ = os.Remove(archive)
	recipeDir := filepath.Join(src, filepath.FromSlash(p.Recipe.Path))
	if info, err := os.Lstat(filepath.Join(recipeDir, "Makefile")); err != nil || !info.Mode().IsRegular() {
		return "", fmt.Errorf("the repository has no %s/Makefile at commit %.10s", p.Recipe.Path, p.Recipe.Commit)
	}
	out.Log("recipe: %s at %.10s extracted", p.Recipe.Path, p.Recipe.Commit)
	return recipeDir, nil
}

// placeDisk downloads the vendor file, checks its SHA-256 and puts the disk image in the
// recipe folder under the name the Makefile expects (extracted from a vendor zip).
func (b *Builds) placeDisk(ctx context.Context, p BuildPayload, dir, recipeDir string, out Output) error {
	v := p.VendorFile
	out.Progress(5, "vendor: downloading "+v.Name)
	file := filepath.Join(dir, "vendor-"+v.Name)
	progress := func(f float64) { out.Progress(5+int(f*20), "vendor: downloading "+v.Name) }
	if err := b.fetch(ctx, p.BuildID, api.BuildVendorFile, file, v.SizeBytes, v.Name, out, progress); err != nil {
		return err
	}
	out.Progress(25, "vendor: checking "+v.Name)
	if v.SHA256 != "" {
		sum, err := fileSHA256(file)
		if err != nil {
			return fmt.Errorf("cannot read the vendor file: %w", err)
		}
		if sum != strings.ToLower(v.SHA256) {
			_ = os.Remove(file)
			return fmt.Errorf("the vendor file %s has the SHA-256 %s, NetStudio has %s: transfer it again", v.Name, sum[:12], v.SHA256[:min(12, len(v.SHA256))])
		}
	}
	if strings.HasSuffix(strings.ToLower(v.Name), ".zip") {
		member, err := extractDisk(file, v.DiskPattern, func(base string) string {
			return strings.ReplaceAll(v.DiskName, namePlaceholder, base)
		}, recipeDir, v.MaxDiskBytes)
		if err != nil {
			return fmt.Errorf("the vendor zip %s: %w", v.Name, err)
		}
		_ = os.Remove(file)
		out.Log("vendor: %s extracted from %s as %s", member.from, v.Name, member.to)
		return nil
	}
	name := strings.ReplaceAll(v.DiskName, namePlaceholder, v.Name)
	if !safeFileName(name) {
		return fmt.Errorf("the disk image would be named %q: only letters, digits, '.', '_', '+' and '-' reach the Makefile", name)
	}
	if _, err := os.Lstat(filepath.Join(recipeDir, name)); err == nil {
		return fmt.Errorf("the recipe already holds a %s: refused", name)
	}
	if err := os.Rename(file, filepath.Join(recipeDir, name)); err != nil {
		return fmt.Errorf("cannot move the vendor file into the recipe: %w", err)
	}
	out.Log("vendor: %s placed as %s/%s", v.Name, p.Recipe.Path, name)
	return nil
}

// tags returns the references of the images on the host, by reference, with their image ID.
func (b *Builds) tags(ctx context.Context) (map[string]string, error) {
	images, err := b.Docker.ListImages(ctx)
	if err != nil {
		return nil, fmt.Errorf("Docker cannot list the images: %w", err)
	}
	tags := map[string]string{}
	for _, image := range images {
		for _, tag := range image.RepoTags {
			tags[normalize(tag)] = image.ID
		}
	}
	return tags, nil
}

// make runs make <target> in the recipe folder within the time limit, each line to the log.
func (b *Builds) make(ctx context.Context, p BuildPayload, recipeDir string, out Output) ([]string, error) {
	timeout := time.Duration(p.TimeoutSeconds) * time.Second
	if timeout <= 0 {
		timeout = 2 * time.Hour
	}
	out.Progress(30, "make: make "+p.MakeTarget)
	out.Log("make: make %s in %s (time limit %s)", p.MakeTarget, p.Recipe.Path, timeout)
	runCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	var tail []string
	// A line every minute while make is silent: the job log moves, so a cancel in NetStudio
	// (its next log call answered 409) stops make within a minute.
	started := b.Now()
	ticker := time.NewTicker(time.Minute)
	defer ticker.Stop()
	go func() {
		for {
			select {
			case <-runCtx.Done():
				return
			case <-ticker.C:
				out.Log("make: running for %s", b.Now().Sub(started).Round(time.Minute))
			}
		}
	}()
	env := append(os.Environ(), "BUILDKIT_PROGRESS=plain", "TERM=dumb")
	err := b.Run(runCtx, recipeDir, env, "make", []string{p.MakeTarget}, func(line string) {
		out.Log("make: %s", line)
		tail = append(tail, line)
		if len(tail) > buildTailLines {
			tail = tail[len(tail)-buildTailLines:]
		}
	})
	switch {
	case ctx.Err() != nil:
		return tail, ctx.Err()
	case errors.Is(runCtx.Err(), context.DeadlineExceeded):
		return tail, fmt.Errorf("make %s did not end within %s: stopped", p.MakeTarget, timeout)
	case err != nil:
		last := ""
		if len(tail) > 0 {
			last = ": " + tail[len(tail)-1]
		}
		return tail, fmt.Errorf("make %s failed (%v)%s", p.MakeTarget, err, last)
	}
	out.Log("make: done")
	return tail, nil
}

// builtImage returns the reference make produced: the one NetStudio expects when it is
// there, else the only tag added or moved by make.
func (b *Builds) builtImage(ctx context.Context, p BuildPayload, before map[string]string, out Output) (string, error) {
	after, err := b.tags(ctx)
	if err != nil {
		return "", err
	}
	matches := func(tag string) bool {
		if p.ImageGlob == "" {
			return true
		}
		ok, _ := path.Match(p.ImageGlob, tag)
		return ok
	}
	var moved, kept []string
	for tag, id := range after {
		if strings.HasSuffix(tag, ":<none>") || !matches(tag) {
			continue
		}
		if before[tag] != id {
			moved = append(moved, tag)
		} else if strings.Contains(tag, p.Version) {
			kept = append(kept, tag)
		}
	}
	sort.Strings(moved)
	sort.Strings(kept)
	if want := normalize(p.BuiltReference); want != "" {
		if _, ok := after[want]; ok {
			if slices.Contains(moved, want) || len(moved) == 0 {
				if !slices.Contains(moved, want) {
					// make exited 0 and left the same image: an identical rebuild.
					out.Log("make: %s is the image the host had already (same layers)", want)
				}
				return want, nil
			}
		}
	}
	if len(moved) > 1 {
		// vrnetlab may tag more than the image: keep the tags of the version.
		withVersion := slices.DeleteFunc(slices.Clone(moved), func(t string) bool { return !strings.Contains(t, p.Version) })
		if len(withVersion) == 1 {
			moved = withVersion
		}
	}
	switch {
	case len(moved) == 1:
		if p.BuiltReference != "" {
			out.Log("make: the recipe made %s (not %s)", moved[0], p.BuiltReference)
		}
		return moved[0], nil
	case len(moved) > 1:
		return "", fmt.Errorf("make added several images (%s): set the target reference to the right one", strings.Join(moved, ", "))
	case len(kept) == 1:
		out.Log("make: %s is the image the host had already (same layers)", kept[0])
		return kept[0], nil
	}
	return "", fmt.Errorf("make ended but no image matching %s for version %s is on the host (expected %s)",
		nonEmpty(p.ImageGlob, "any name"), p.Version, nonEmpty(p.BuiltReference, "a new tag"))
}

func nonEmpty(s, fallback string) string {
	if s != "" {
		return s
	}
	return fallback
}

func (b *Builds) save(ctx context.Context, reference, archive string) error {
	f, err := os.OpenFile(archive, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o600)
	if err != nil {
		return fmt.Errorf("cannot write the archive: %w", err)
	}
	if err := b.Docker.SaveImage(ctx, reference, f); err != nil {
		f.Close()
		return fmt.Errorf("docker save %s failed: %w", reference, err)
	}
	if err := f.Close(); err != nil {
		return fmt.Errorf("cannot write the archive: %w", err)
	}
	return nil
}

// fetch downloads a build file to path, resuming a cut download while a byte arrived within
// Budget.
func (b *Builds) fetch(ctx context.Context, id int64, name, dest string, size int64, label string, out Output, progress func(float64)) error {
	get := func(ctx context.Context, offset int64, w io.Writer) (api.Download, error) {
		return b.Files.DownloadBuildFile(ctx, id, name, offset, w)
	}
	return b.transfer().fetch(ctx, get, dest, size, label, out, progress,
		fmt.Sprintf("NetStudio no longer serves the %s of build %d: the build was cancelled or ended", name, id),
		fmt.Sprintf("the %s", name))
}

// upload sends the archive in chunks from what NetStudio holds, resyncing after a cut while
// NetStudio received a byte within Budget.
func (b *Builds) upload(ctx context.Context, id int64, archive string, out Output) error {
	start := func(ctx context.Context, size int64) (api.UploadState, error) {
		return b.Files.StartBuildUpload(ctx, id, size)
	}
	put := func(ctx context.Context, offset int64, chunk io.Reader, length int64) (api.UploadState, error) {
		return b.Files.PutBuildChunk(ctx, id, offset, chunk, length)
	}
	progress := func(percent int64) {
		out.Progress(80+int(percent*18/100), fmt.Sprintf("upload: %d%% sent", percent))
	}
	return b.transfer().upload(ctx, start, put, archive, out, progress,
		"upload: archive sent, NetStudio verifies it")
}

// transfer returns the resume settings of the build transfers.
func (b *Builds) transfer() transfer {
	return transfer{Budget: b.Budget, Backoff: b.Backoff, Sleep: b.Sleep, Now: b.Now}
}

func fileSHA256(name string) (string, error) {
	f, err := os.Open(name)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

// extractTar extracts a git archive into root: folders and regular files that stay inside
// root; links, any other entry, or a path out of root are refused.
func extractTar(archive, root string) error {
	f, err := os.Open(archive)
	if err != nil {
		return err
	}
	defer f.Close()
	if err := os.MkdirAll(root, 0o755); err != nil {
		return err
	}
	tr := tar.NewReader(f)
	for {
		h, err := tr.Next()
		if errors.Is(err, io.EOF) {
			return nil
		}
		if err != nil {
			return err
		}
		if h.Typeflag == tar.TypeXGlobalHeader || h.Typeflag == tar.TypeXHeader {
			continue
		}
		name := path.Clean(h.Name)
		if name == "." {
			continue
		}
		if path.IsAbs(name) || name == ".." || strings.HasPrefix(name, "../") {
			return fmt.Errorf("the entry %q is outside the recipe", h.Name)
		}
		target := filepath.Join(root, filepath.FromSlash(name))
		switch h.Typeflag {
		case tar.TypeDir:
			if err := os.MkdirAll(target, 0o755); err != nil {
				return err
			}
		case tar.TypeReg:
			if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
				return err
			}
			mode := os.FileMode(0o644)
			if h.Mode&0o111 != 0 {
				mode = 0o755
			}
			out, err := createNoFollow(target, mode)
			if err != nil {
				return err
			}
			if _, err := io.Copy(out, tr); err != nil {
				out.Close()
				return err
			}
			if err := out.Close(); err != nil {
				return err
			}
		case tar.TypeSymlink, tar.TypeLink:
			// vrnetlab recipes need no link; a chain of links could lead a later entry out of
			// the folder, so none is extracted.
			return fmt.Errorf("the entry %q is a link: links are refused in a recipe", h.Name)
		default:
			return fmt.Errorf("the entry %q has an unexpected type", h.Name)
		}
	}
}

type extracted struct{ from, to string }

// extractDisk extracts the disk image of a vendor zip into dir: the member whose base name
// matches pattern (the largest when several do; any member when pattern is empty), under
// the name rename gives for its base name.
func extractDisk(zipPath, pattern string, rename func(string) string, dir string, maxBytes int64) (extracted, error) {
	r, err := zip.OpenReader(zipPath)
	if err != nil {
		return extracted{}, fmt.Errorf("not a readable zip: %w", err)
	}
	defer r.Close()
	var best *zip.File
	var names []string
	for _, member := range r.File {
		if member.FileInfo().IsDir() {
			continue
		}
		base := path.Base(member.Name)
		names = append(names, base)
		if pattern != "" {
			if ok, _ := path.Match(strings.ToLower(pattern), strings.ToLower(base)); !ok {
				continue
			}
		}
		if best == nil || member.UncompressedSize64 > best.UncompressedSize64 {
			best = member
		}
	}
	if best == nil {
		if len(names) > 10 {
			names = append(names[:10], "...")
		}
		return extracted{}, fmt.Errorf("no member matches %s (it holds %s)", pattern, strings.Join(names, ", "))
	}
	base := path.Base(best.Name)
	name := rename(base)
	if !safeFileName(name) {
		return extracted{}, fmt.Errorf("the disk image would be named %q: only letters, digits, '.', '_', '+' and '-' reach the Makefile", name)
	}
	if maxBytes > 0 && best.UncompressedSize64 > uint64(maxBytes) {
		return extracted{}, fmt.Errorf("%s is %s once extracted, over the %s limit", base,
			humanBytes(best.UncompressedSize64), humanBytes(uint64(maxBytes)))
	}
	in, err := best.Open()
	if err != nil {
		return extracted{}, err
	}
	defer in.Close()
	out, err := createNoFollow(filepath.Join(dir, name), 0o644)
	if err != nil {
		return extracted{}, err
	}
	var src io.Reader = in
	if maxBytes > 0 {
		// The header may lie: never write more than the limit.
		src = io.LimitReader(in, maxBytes+1)
	}
	n, err := io.Copy(out, src)
	if err == nil && maxBytes > 0 && n > maxBytes {
		err = fmt.Errorf("%s is larger than the %s limit once extracted", base, humanBytes(uint64(maxBytes)))
	}
	if err != nil {
		out.Close()
		return extracted{}, err
	}
	return extracted{from: base, to: name}, out.Close()
}

// createNoFollow creates path for writing; it refuses an existing entry (a link planted
// there is never followed).
func createNoFollow(name string, mode os.FileMode) (*os.File, error) {
	if _, err := os.Lstat(name); err == nil {
		return nil, fmt.Errorf("%s exists already: refused", filepath.Base(name))
	}
	return os.OpenFile(name, os.O_CREATE|os.O_EXCL|os.O_WRONLY|syscall.O_NOFOLLOW, mode)
}

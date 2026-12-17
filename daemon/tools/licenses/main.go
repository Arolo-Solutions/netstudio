// Command licenses writes the license texts of the modules linked into the daemon, for
// linux/amd64 and linux/arm64, plus the Go standard library. Run it from daemon/ (`make licenses`):
//
//	go run ./tools/licenses > internal/licenses/THIRD_PARTY_LICENSES.txt
//
// For each linked package it takes the license and notice files of its folder, of the folders of
// its embedded files and of their parents, up to the root of the module. Identical texts are
// written once, with the list of the files they come from.
package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
)

const header = `Third-party licenses of the NetStudio daemon

The daemon binary contains the software below. Each text applies to the files listed above it;
a path is relative to the root of the module. The source of a module, at the version given, is at
https://proxy.golang.org/<module>/@v/<version>.zip and in its own repository.
The graph page of github.com/srl-labs/containerlab bundles elkjs (EPL-2.0 OR GPL-3.0-or-later),
used here unmodified under EPL-2.0 (https://www.eclipse.org/legal/epl-2.0/). Its source is at
https://github.com/kieler/elkjs
`

var licenseName = regexp.MustCompile(`(?i)^(licen[cs]e|copying|copyright|notice|patents|unlicense)([._-].*)?$`)

type module struct {
	Path, Version, Dir string
	Main               bool
}

type listedPackage struct {
	Dir        string
	EmbedFiles []string
	Module     *module
}

func main() {
	text, err := generate(".")
	if err != nil {
		fmt.Fprintln(os.Stderr, "licenses:", err)
		os.Exit(1)
	}
	fmt.Print(text)
}

// generate returns the license file of the daemon whose module is in dir.
func generate(dir string) (string, error) {
	// folders of each module to look in, by "path version"
	folders := map[string]map[string]bool{}
	roots := map[string]string{}
	for _, arch := range []string{"amd64", "arm64"} {
		packages, err := list(dir, arch)
		if err != nil {
			return "", err
		}
		for _, p := range packages {
			if p.Module == nil || p.Module.Main {
				continue
			}
			name := p.Module.Path + " " + p.Module.Version
			roots[name] = p.Module.Dir
			if folders[name] == nil {
				folders[name] = map[string]bool{}
			}
			addParents(folders[name], p.Module.Dir, p.Dir)
			for _, file := range p.EmbedFiles {
				addParents(folders[name], p.Module.Dir, filepath.Dir(filepath.Join(p.Dir, file)))
			}
		}
	}

	sources := map[string][]string{} // text -> files it comes from
	for name, dirs := range folders {
		found, err := addTexts(sources, name, roots[name], dirs)
		if err != nil {
			return "", err
		}
		if !found {
			return "", fmt.Errorf("no license file in %s", name)
		}
	}
	goroot, err := goOutput(dir, "", "env", "GOROOT")
	if err != nil {
		return "", err
	}
	root := strings.TrimSpace(string(goroot))
	found, err := addTexts(sources, "Go standard library", root, map[string]bool{root: true})
	if err != nil {
		return "", err
	}
	if !found {
		return "", fmt.Errorf("no license file in %s", root)
	}
	return render(sources), nil
}

// list returns the packages linked into the daemon for linux/arch.
func list(dir, arch string) ([]listedPackage, error) {
	out, err := goOutput(dir, arch, "list", "-deps", "-json=Dir,EmbedFiles,Module", "./cmd/netstudio-daemon")
	if err != nil {
		return nil, err
	}
	var packages []listedPackage
	for dec := json.NewDecoder(bytes.NewReader(out)); ; {
		var p listedPackage
		if err := dec.Decode(&p); errors.Is(err, io.EOF) {
			return packages, nil
		} else if err != nil {
			return nil, err
		}
		packages = append(packages, p)
	}
}

func goOutput(dir, arch string, args ...string) ([]byte, error) {
	cmd := exec.Command("go", args...)
	cmd.Dir = dir
	cmd.Env = os.Environ()
	if arch != "" {
		cmd.Env = append(cmd.Env, "GOOS=linux", "GOARCH="+arch, "CGO_ENABLED=0")
	}
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	out, err := cmd.Output()
	if err != nil {
		return nil, fmt.Errorf("go %s: %w: %s", strings.Join(args, " "), err, stderr.String())
	}
	return out, nil
}

// addParents adds dir and its parents, up to root.
func addParents(folders map[string]bool, root, dir string) {
	for {
		folders[dir] = true
		if dir == root || len(dir) <= len(root) {
			return
		}
		dir = filepath.Dir(dir)
	}
}

// addTexts reads the license files of dirs and says whether there is one.
func addTexts(sources map[string][]string, name, root string, dirs map[string]bool) (bool, error) {
	found := false
	for dir := range dirs {
		entries, err := os.ReadDir(dir)
		if err != nil {
			return false, err
		}
		for _, entry := range entries {
			if entry.IsDir() || !licenseName.MatchString(entry.Name()) || strings.HasSuffix(entry.Name(), ".go") {
				continue
			}
			path := filepath.Join(dir, entry.Name())
			data, err := os.ReadFile(path)
			if err != nil {
				return false, err
			}
			rel, err := filepath.Rel(root, path)
			if err != nil {
				return false, err
			}
			text := clean(string(data))
			sources[text] = append(sources[text], name+": "+filepath.ToSlash(rel))
			found = true
		}
	}
	return found, nil
}

// clean drops the trailing spaces, the CRs and the empty lines around the text.
func clean(text string) string {
	lines := strings.Split(strings.TrimPrefix(text, "\ufeff"), "\n")
	for i, line := range lines {
		lines[i] = strings.TrimRight(line, " \t\r")
	}
	return strings.Trim(strings.Join(lines, "\n"), "\n")
}

func render(sources map[string][]string) string {
	texts := make([]string, 0, len(sources))
	for text, files := range sources {
		sort.Strings(files)
		texts = append(texts, text)
	}
	sort.Slice(texts, func(i, j int) bool { return sources[texts[i]][0] < sources[texts[j]][0] })
	var b strings.Builder
	b.WriteString(header)
	for _, text := range texts {
		b.WriteString("\n" + strings.Repeat("=", 80) + "\n")
		for _, file := range sources[text] {
			b.WriteString(file + "\n")
		}
		b.WriteString(strings.Repeat("-", 80) + "\n\n" + text + "\n")
	}
	return b.String()
}

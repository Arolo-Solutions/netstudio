// Package configs says where each containerlab kind keeps the configuration that
// containerlab's save action writes, and
// reads it back for the config.save job.
package configs

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"

	"netstudio/daemon/internal/labfs"
)

// MaxBytes is the largest configuration returned, the limit NetStudio stores
// (apps/labs/services/configs.py, MAX_CONFIG_BYTES).
const MaxBytes = 10 * 1024 * 1024

// ErrNoExtraction is returned for a kind whose configuration is not extracted.
var ErrNoExtraction = errors.New("no configuration extraction for this kind")

// Kind is what the daemon knows of one containerlab kind.
type Kind struct {
	// Name is the kind's long name (containerlab accepts a short alias for some).
	Name string
	// Extracts says whether the daemon saves and returns the configuration of this kind.
	Extracts bool
	// File is where the configuration is, relative to the node's lab directory
	// (clab-<lab>/<node>/), when containerlab's save writes it but reports no file. Empty when
	// the kind reports its file (SaveConfigResult.ConfigPath).
	File string
	// Reason says why a kind does not extract, for the job result.
	Reason string
	// Exec, when set, is run in the node container instead of containerlab's save: its standard
	// output is the configuration (XRd keeps its saved configuration inside the router).
	Exec []string
	// Header is the prefix of the lines Exec prints before the configuration (a build banner,
	// the time of the last change), dropped so an unchanged configuration keeps its hash.
	Header string
	// User, with Exec, is the user the command runs as ("" is the user of the image).
	User string
	// Write, with Exec, is the file of the node's lab directory that the output of Exec is
	// also written to, as containerlab's save of the kind does. The daemon writes it under
	// os.Root without following links: containerlab writes it with os.WriteFile, as root, in
	// a folder that the node mounts read-write.
	Write string
}

// kinds is the kind table, checked against containerlab 0.81.1. Only nokia_srlinux and linux were
// run on the lab host; the other rows come from the library source.
var kinds = []Kind{
	// sr_cli "tools system configuration save": config/config.json, reported (JSON).
	{Name: "nokia_srlinux", Extracts: true},
	// Cli "wr": flash/startup-config, reported (EOS CLI).
	{Name: "arista_ceos", Extracts: true},
	// containerlab's save runs "cli show conf" in the node and writes its output to
	// config/juniper.conf (not reported), following links planted there from the node: the
	// daemon runs the same command, as root as containerlab does, and writes the same file
	// itself. Same for cSRX (reported) and FRR (vtysh, config/frr.conf, reported).
	{Name: "juniper_crpd", Extracts: true, Exec: []string{"cli", "show", "conf"}, User: "0", Write: "config/juniper.conf"},
	{Name: "juniper_csrx", Extracts: true, Exec: []string{"cli", "show", "conf"}, User: "0", Write: "config/juniper.conf"},
	{Name: "frr", Extracts: true, Exec: []string{"vtysh", "-c", "show running-config no-header"}, User: "0", Write: "config/frr.conf"},
	// SSH (scrapligo GetConfig): config/startup-config.cfg, reported. containerlab writes it
	// itself; the daemon removes a link or a FIFO planted there first (clab.prepareSave).
	{Name: "fortinet_fortigate", Extracts: true},
	{Name: "paloalto_panos", Extracts: true},
	{Name: "cisco_n9kv", Extracts: true},
	{Name: "cisco_c8000v", Extracts: true},
	// containerlab saves OcNOS with scrapligocfg, which has no ipinfusion_ocnos platform.
	{Name: "ipinfusion_ocnos", Reason: "containerlab cannot save the configuration of OcNOS"},
	// containerlab's save is a NETCONF copy-config running startup that leaves no file;
	// the running configuration is read with xrcmd of ztp_helper.sh, which needs no
	// terminal (xr_cli.sh does), measured on the lab host 2026-11-06 (XRd 25.4.2).
	{Name: "cisco_xrd", Extracts: true, Header: "!! ",
		Exec: []string{"bash", "-c", ". /pkg/bin/ztp_helper.sh && xrcmd 'show running-config'"}},
	// containerlab gives a generic VM no startup configuration and saves none.
	{Name: "generic_vm", Reason: "Generic VM nodes have no configuration to extract"},
	// Apps.
	{Name: "linux", Reason: "Linux nodes have no configuration to extract"},
}

// aliases are the short kind names containerlab accepts.
var aliases = map[string]string{
	"srl":       "nokia_srlinux",
	"ceos":      "arista_ceos",
	"crpd":      "juniper_crpd",
	"xrd":       "cisco_xrd",
	"frrouting": "frr",
	"vr-pan":    "paloalto_panos",
	"vr-n9kv":   "cisco_n9kv",
}

// Lookup returns the kind table entry of kind. A kind the table does not list is tried: its
// configuration is extracted when containerlab reports a saved file.
func Lookup(kind string) Kind {
	if long, ok := aliases[kind]; ok {
		kind = long
	}
	for _, k := range kinds {
		if k.Name == kind {
			return k
		}
	}
	return Kind{Name: kind, Extracts: true}
}

// Path returns the file that holds the saved configuration of a node of kind k: reported (the
// path containerlab's save returned, may be empty), otherwise File under labDir (the node's
// lab directory). It fails for a kind that does not extract or reports no file.
func (k Kind) Path(labDir, reported string) (string, error) {
	switch {
	case !k.Extracts:
		return "", fmt.Errorf("%w: %s", ErrNoExtraction, k.Reason)
	case reported != "":
		return reported, nil
	case k.File != "" && labDir != "":
		return filepath.Join(labDir, k.File), nil
	}
	return "", fmt.Errorf("%w: containerlab saved no configuration file for kind %s", ErrNoExtraction, k.Name)
}

// Read returns the content of a saved configuration file at path, which must be in dir (the
// lab folder); an empty file or one larger than MaxBytes is an error. The node folder is
// writable from inside the node: the file is opened under an os.Root on dir, so a link cannot
// lead out of the lab folder, and it must be a regular file, so a FIFO cannot block the read.
func Read(dir, path string) ([]byte, error) {
	rel, err := inDir(dir, path)
	if err != nil {
		return nil, err
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		return nil, fmt.Errorf("the saved configuration cannot be read: %w", err)
	}
	defer root.Close()
	f, _, err := labfs.OpenRegular(root, rel)
	if err != nil {
		return nil, fmt.Errorf("the saved configuration cannot be read: %w", err)
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, MaxBytes+1))
	switch {
	case err != nil:
		return nil, fmt.Errorf("the saved configuration cannot be read: %w", err)
	case len(data) > MaxBytes:
		return nil, fmt.Errorf("the saved configuration is larger than %d MB", MaxBytes/(1024*1024))
	case len(data) == 0:
		return nil, fmt.Errorf("the saved configuration %s is empty", filepath.Base(path))
	}
	return data, nil
}

// Clean returns the configuration printed by the Exec command of k: the leading Header lines
// dropped. It fails when nothing is left or it is larger than MaxBytes.
func (k Kind) Clean(out []byte) ([]byte, error) {
	if len(out) > MaxBytes {
		return nil, fmt.Errorf("the configuration is larger than %d MB", MaxBytes/(1024*1024))
	}
	rest := out
	for k.Header != "" && bytes.HasPrefix(rest, []byte(k.Header)) {
		end := bytes.IndexByte(rest, '\n')
		if end < 0 {
			rest = nil
			break
		}
		rest = rest[end+1:]
	}
	if len(bytes.TrimSpace(rest)) == 0 {
		return nil, errors.New("the node printed no configuration")
	}
	return rest, nil
}

// inDir returns path relative to dir, or an error when it is not under dir. containerlab may
// report the path with the links of dir resolved (the data folder can be reached through a
// link): the real path of dir is tried too. Only dir is resolved, never path.
func inDir(dir, path string) (string, error) {
	path = filepath.Clean(path)
	bases := []string{filepath.Clean(dir)}
	if real, err := filepath.EvalSymlinks(dir); err == nil {
		bases = append(bases, real)
	}
	for _, base := range bases {
		if rel, err := filepath.Rel(base, path); err == nil && filepath.IsLocal(rel) {
			return rel, nil
		}
	}
	return "", fmt.Errorf("the saved configuration %s is outside the lab folder %s", path, dir)
}

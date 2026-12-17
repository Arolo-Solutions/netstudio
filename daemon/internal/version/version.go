// Package version holds the daemon version and the version of the containerlab library it
// embeds, both reported to NetStudio.
package version

// Daemon is the daemon version with its build, "<NetStudio version>+<git short sha>". Release
// builds (make daemon-dist, the image) set it with
// -ldflags "-X netstudio/daemon/internal/version.Daemon=<version>+<build>"; a plain go build
// reports the build "dev". NetStudio ignores the build in version comparisons and compares it
// with the build it serves (host page "Update available").
var Daemon = "0.1.0+dev"

// Clab is the containerlab library version the daemon embeds: the version
// of github.com/srl-labs/containerlab in go.mod (version_test.go keeps both in step),
// without the commit of a pseudo-version: NetStudio keeps 32 characters.
const Clab = "0.83.1-0.20261202093800"

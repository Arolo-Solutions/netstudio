// Package licenses holds the license texts of the third-party modules linked into the daemon.
// Most of them ask for their copyright notice and text to come with the binary: embedded, they
// follow it to the lab hosts and through the upgrades.
package licenses

import _ "embed"

// Text is THIRD_PARTY_LICENSES.txt, written by tools/licenses (`make licenses`).
//
//go:embed THIRD_PARTY_LICENSES.txt
var Text string
